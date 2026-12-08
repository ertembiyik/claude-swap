"""``cswap desktop --sync-envs``: one account's Code tab environments
replace another's.

Claude Desktop keeps an account's environments in the profile's
``localStorage`` (a LevelDB database) under the account's UUID, mirrors
them in ``ccd-session-presets.json``, keeps SSH connections in
``ssh_configs.json`` and environment variables, encrypted, in
``ccd-environment-config.json``. The profiles here are built with the
LevelDB fixtures of ``test_leveldb.py``.
"""

from __future__ import annotations

import base64
import calendar
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from claude_swap import cli, desktop_envs, desktop_windows, leveldb
from claude_swap.desktop_windows import DesktopManager
from claude_swap.desktop_envs import (
    ENV_FILE,
    MIRROR_FILE,
    SSH_FILE,
    SafeStorage,
    leveldb_dir,
    store_key,
)
from claude_swap.exceptions import ConfigError, SessionError
from claude_swap.models import Platform
from claude_swap.settings import load_desktop_settings, set_setting, settings_path
from claude_swap.switcher import ClaudeAccountSwitcher
from tests.test_leveldb import _batch, build_db

ONE, TWO = "1. account1@example.com", "2. account2@example.com"
macos_only = pytest.mark.skipif(sys.platform != "darwin", reason="CommonCrypto")


def _plain(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def _store(*names: str, extra: dict | None = None) -> bytes:
    """A store value the way the renderer writes it: Latin-1 JSON behind
    the one-byte encoding prefix."""
    state = {
        "presets": [{"id": f"id-{n}", "name": n} for n in names],
        "placeDefaults": {"local::/tmp": {"effort": "high"}},
        **(extra or {}),
    }
    return b"\x01" + json.dumps({"state": state, "version": 4}).encode("latin-1")


def _profile(data_dir: Path, stores: dict[str, bytes]) -> Path:
    """A profile the app has run in, holding ``stores`` by account UUID and
    one unrelated ``localStorage`` entry."""
    writes = [(b"_https://claude.ai\x00\x01unrelated", b"\x01kept")]
    writes += [(store_key(account), value) for account, value in stores.items()]
    build_db(leveldb_dir(data_dir), batches=[_batch(1, writes)])
    return data_dir


def _entries(data_dir: Path) -> dict[bytes, bytes | None]:
    return leveldb.read_db(leveldb_dir(data_dir)).entries


@pytest.fixture
def switcher(temp_home, sample_sequence_data):
    sw = ClaudeAccountSwitcher()
    sw._setup_directories()
    sample_sequence_data["sequence"].append(3)
    sample_sequence_data["accounts"]["3"] = {
        "email": "account3@example.com", "uuid": "uuid-3",
        "added": "2024-01-03T00:00:00Z",
    }
    sw._write_json(sw.sequence_file, sample_sequence_data)
    return sw


@pytest.fixture
def stock(tmp_path):
    """The stock profile's location, signed in as nobody until a test
    writes its ``config.json``."""
    path = tmp_path / "Application Support" / "Claude"
    with patch.object(desktop_windows, "default_user_data_dir", return_value=path):
        yield path


@pytest.fixture
def manager(switcher, stock, tmp_path):
    """A manager on macOS with every window closed unless a test says so."""
    m = DesktopManager(switcher)
    m.platform = Platform.MACOS
    with patch.object(desktop_envs, "running_pids", return_value=[]), \
         patch.object(desktop_envs, "stock_instance_running", return_value=False), \
         patch.object(desktop_windows, "stock_apps", return_value=[tmp_path / "Claude.app"]):
        yield m


def _own(manager, number: str) -> Path:
    return manager.data_dir(number, f"account{number}@example.com")


def _sign_stock_in(stock: Path, account_uuid: str) -> None:
    stock.mkdir(parents=True, exist_ok=True)
    (stock / "config.json").write_text(json.dumps({"lastKnownAccountUuid": account_uuid}))


class TestStore:
    def test_key_is_chromiums_local_storage_key(self):
        assert store_key("uuid-1") == (
            b"_https://claude.ai\x00\x01persisted.ccd-session-presets.uuid-1"
        )

    def test_the_target_gets_the_sources_value_byte_for_byte(self, manager, capsys):
        source = _store("OPS", "Leina", extra={"startedPlaces": [{"id": "p"}]})
        _profile(_own(manager, "1"), {"uuid-1": source})
        target = _profile(_own(manager, "2"), {"uuid-2": _store("old"), "uuid-9": b"\x01x"})

        assert manager.sync_envs(["2"], source="1") == 0

        assert _entries(target) == {
            b"_https://claude.ai\x00\x01unrelated": b"\x01kept",
            store_key("uuid-2"): source,
            store_key("uuid-9"): b"\x01x",
        }
        assert _entries(_own(manager, "1"))[store_key("uuid-1")] == source
        out = _plain(capsys.readouterr().out)
        assert f"copying from {ONE} (2 environment(s))" in out
        assert f"{TWO} synced" in out and "previous state kept under" in out

    def test_a_value_in_another_shape_is_still_copied(self, manager, capsys):
        _profile(_own(manager, "1"), {"uuid-1": b"\x01not json at all"})
        target = _profile(_own(manager, "2"), {})
        assert manager.sync_envs(["2"], source="1") == 0
        assert _entries(target)[store_key("uuid-2")] == b"\x01not json at all"
        assert f"copying from {ONE}\n" in _plain(capsys.readouterr().out)

    def test_the_stock_profile_is_the_source_when_signed_in_as_it(self, manager, stock):
        _sign_stock_in(stock, "uuid-1")
        _profile(stock, {"uuid-1": _store("from stock")})
        _profile(_own(manager, "1"), {"uuid-1": _store("stale copy")})
        target = _profile(_own(manager, "2"), {})
        assert manager.sync_envs(["2"], source="1") == 0
        assert _entries(target)[store_key("uuid-2")] == _store("from stock")

    def test_a_stock_profile_signed_in_as_someone_else_is_not_a_source(
        self, manager, stock
    ):
        _sign_stock_in(stock, "uuid-3")
        _profile(stock, {"uuid-1": _store("left behind by an old login")})
        _profile(_own(manager, "1"), {"uuid-1": _store("own")})
        target = _profile(_own(manager, "2"), {})
        assert manager.sync_envs(["2"], source="1") == 0
        assert _entries(target)[store_key("uuid-2")] == _store("own")

    def test_every_profile_of_the_target_is_written(self, manager, stock):
        _profile(_own(manager, "1"), {"uuid-1": _store("a")})
        _sign_stock_in(stock, "uuid-2")
        _profile(stock, {"uuid-2": _store("old")})
        _profile(_own(manager, "2"), {"uuid-2": _store("older")})
        assert manager.sync_envs(["2"], source="1") == 0
        assert _entries(stock)[store_key("uuid-2")] == _store("a")
        assert _entries(_own(manager, "2"))[store_key("uuid-2")] == _store("a")


class TestTargets:
    @pytest.fixture(autouse=True)
    def source(self, manager):
        _profile(_own(manager, "1"), {"uuid-1": _store("a")})

    def test_all_follows_the_source_and_skips_it(self, manager, capsys):
        two = _profile(_own(manager, "2"), {})
        assert manager.sync_envs([], all_accounts=True, source="1") == 0
        assert _entries(two)[store_key("uuid-2")] == _store("a")
        out = _plain(capsys.readouterr().out)
        assert f"{TWO} synced" in out
        assert "3. account3@example.com never opened, nothing to sync" in out
        assert "copied from" not in out and f"{ONE} synced" not in out

    def test_naming_the_source_as_a_target_is_an_error(self, manager, capsys):
        assert manager.sync_envs(["1"], source="1") == 1
        assert "is the account being copied from" in _plain(capsys.readouterr().err)

    def test_unknown_target_fails_without_blocking_the_rest(self, manager, capsys):
        two = _profile(_own(manager, "2"), {})
        assert manager.sync_envs(["nobody", "2"], source="1") == 1
        assert _entries(two)[store_key("uuid-2")] == _store("a")
        assert "identifier: nobody" in _plain(capsys.readouterr().err)

    def test_an_open_window_is_refused_and_left_alone(self, manager, capsys):
        two = _profile(_own(manager, "2"), {"uuid-2": _store("mine")})
        with patch.object(desktop_envs, "running_pids", return_value=[41, 42]):
            assert manager.sync_envs(["2"], source="1") == 1
        assert _entries(two)[store_key("uuid-2")] == _store("mine")
        err = _plain(capsys.readouterr().err)
        assert "Claude Desktop open (PID 41, 42)" in err
        assert "cswap desktop --quit 2" in err

    def test_an_open_stock_window_blocks_every_profile_of_the_account(
        self, manager, stock, capsys
    ):
        _sign_stock_in(stock, "uuid-2")
        _profile(stock, {"uuid-2": _store("mine")})
        own = _profile(_own(manager, "2"), {"uuid-2": _store("mine too")})
        with patch.object(desktop_envs, "stock_instance_running", return_value=True):
            assert manager.sync_envs(["2"], source="1") == 1
        assert _entries(stock)[store_key("uuid-2")] == _store("mine")
        assert _entries(own)[store_key("uuid-2")] == _store("mine too")
        assert "open on the stock profile" in _plain(capsys.readouterr().err)

    def test_the_database_lock_is_held_while_the_profile_is_written(self, manager):
        """A POSIX lock goes when the process closes any descriptor of the
        file, so nothing between taking it and the write may open ``LOCK``."""
        _profile(_own(manager, "2"), {"uuid-2": _store("mine")})
        real_put = leveldb.put
        seen = []

        def put_while_probed(directory, key, value):
            probe = subprocess.run(
                [
                    sys.executable, "-c",
                    "import sys\n"
                    "from pathlib import Path\n"
                    "from claude_swap import leveldb\n"
                    "try:\n"
                    "    with leveldb.locked(Path(sys.argv[1])):\n"
                    "        print('free')\n"
                    "except leveldb.LevelDBError:\n"
                    "    print('held')\n",
                    str(directory),
                ],
                capture_output=True, text=True,
                env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
            )
            seen.append(probe.stdout.strip())
            real_put(directory, key, value)

        with patch.object(leveldb, "put", side_effect=put_while_probed):
            assert manager.sync_envs(["2"], source="1") == 0
        assert seen == ["held"]

    def test_a_stock_profile_that_changed_hands_is_left_alone(
        self, manager, stock, capsys
    ):
        """The stock app can run as another account between the check and
        the write; its lock is free again by then."""
        _sign_stock_in(stock, "uuid-2")
        _profile(stock, {"uuid-2": _store("mine")})
        real_locked = leveldb.locked

        @contextmanager
        def locked_after_a_relogin(directory):
            _sign_stock_in(stock, "uuid-3")
            with real_locked(directory):
                yield

        with patch.object(leveldb, "locked", side_effect=locked_after_a_relogin):
            assert manager.sync_envs(["2"], source="1") == 1
        assert _entries(stock)[store_key("uuid-2")] == _store("mine")
        assert "no longer signed in as this account" in _plain(capsys.readouterr().err)

    def test_a_profile_synced_before_a_later_one_failed_is_reported(
        self, manager, stock, capsys
    ):
        _sign_stock_in(stock, "uuid-2")
        _profile(stock, {"uuid-2": _store("mine")})
        own = _profile(_own(manager, "2"), {"uuid-2": _store("mine too")})
        real_locked = leveldb.locked

        @contextmanager
        def own_profile_in_use(directory):
            if directory == leveldb_dir(own):
                raise leveldb.LevelDBError("in use by another process")
            with real_locked(directory):
                yield

        with patch.object(leveldb, "locked", side_effect=own_profile_in_use):
            assert manager.sync_envs(["2"], source="1") == 1
        assert _entries(stock)[store_key("uuid-2")] == _store("a")
        assert _entries(own)[store_key("uuid-2")] == _store("mine too")
        captured = capsys.readouterr()
        assert (
            f"profile {own.name}: in use by another process; "
            "nothing was changed"
        ) in _plain(captured.err)
        out = _plain(captured.out)
        assert "the stock profile was already synced" in out
        assert f"{TWO} synced" not in out

    def test_a_database_in_use_changes_nothing(self, manager, capsys):
        two = _profile(_own(manager, "2"), {"uuid-2": _store("mine")})
        with patch.object(
            leveldb, "locked", side_effect=leveldb.LevelDBError("in use by another process")
        ):
            assert manager.sync_envs(["2"], source="1") == 1
        assert _entries(two)[store_key("uuid-2")] == _store("mine")
        assert "in use by another process; nothing was changed" in _plain(
            capsys.readouterr().err
        )


class TestSource:
    def test_from_wins_over_the_setting(self, manager):
        set_setting(manager.switcher.backup_dir, "desktop.envSource", "3")
        _profile(_own(manager, "1"), {"uuid-1": _store("a")})
        two = _profile(_own(manager, "2"), {})
        assert manager.sync_envs(["2"], source="1") == 0
        assert _entries(two)[store_key("uuid-2")] == _store("a")

    def test_the_setting_is_the_default(self, manager):
        set_setting(manager.switcher.backup_dir, "desktop.envSource", "account1@example.com")
        _profile(_own(manager, "1"), {"uuid-1": _store("a")})
        two = _profile(_own(manager, "2"), {})
        assert manager.sync_envs(["2"]) == 0
        assert _entries(two)[store_key("uuid-2")] == _store("a")

    def test_no_source_names_both_ways_to_give_one(self, manager):
        with pytest.raises(ConfigError, match="--from <num\\|email>.*desktop.envSource"):
            manager.sync_envs(["2"])

    def test_unknown_source_says_where_it_came_from(self, manager):
        with pytest.raises(ConfigError, match="--from nobody: account not found"):
            manager.sync_envs(["2"], source="nobody")
        set_setting(manager.switcher.backup_dir, "desktop.envSource", "gone")
        with pytest.raises(ConfigError, match="desktop.envSource gone: account not found"):
            manager.sync_envs(["2"])

    def test_an_empty_from_is_not_the_setting(self, manager):
        set_setting(manager.switcher.backup_dir, "desktop.envSource", "1")
        _profile(_own(manager, "1"), {"uuid-1": _store("a")})
        two = _profile(_own(manager, "2"), {"uuid-2": _store("mine")})
        with pytest.raises(ConfigError, match="--from needs an account"):
            manager.sync_envs(["2"], source="")
        assert _entries(two)[store_key("uuid-2")] == _store("mine")

    def test_a_source_changing_under_the_read_is_read_again(self, manager):
        _profile(_own(manager, "1"), {"uuid-1": _store("a")})
        two = _profile(_own(manager, "2"), {})
        real = leveldb.read_db
        calls = []

        def first_read_races(directory):
            calls.append(directory)
            if len(calls) == 1:
                raise leveldb.LevelDBError("its files changed while they were being read")
            return real(directory)

        with patch.object(leveldb, "read_db", side_effect=first_read_races), \
             patch.object(desktop_envs.time, "sleep"):
            assert manager.sync_envs(["2"], source="1") == 0
        assert _entries(two)[store_key("uuid-2")] == _store("a")

    def test_a_source_with_nothing_to_copy_is_an_error(self, manager):
        _profile(_own(manager, "1"), {})
        _profile(_own(manager, "2"), {"uuid-2": _store("mine")})
        with pytest.raises(SessionError, match="has no environments on this machine yet"):
            manager.sync_envs(["2"], source="1")


class TestProfileFiles:
    def test_the_mirror_bucket_follows_and_other_buckets_stay(self, manager):
        one = _profile(_own(manager, "1"), {"uuid-1": _store("a")})
        two = _profile(_own(manager, "2"), {})
        (one / MIRROR_FILE).write_text(json.dumps({"byAccount": {
            "uuid-1": {"presets": [{"id": "id-a"}], "seededFromDraft": True},
        }}))
        (two / MIRROR_FILE).write_text(json.dumps({"byAccount": {
            "uuid-2": {"presets": []}, "uuid-9": {"presets": [{"id": "theirs"}]},
        }}))
        assert manager.sync_envs(["2"], source="1") == 0
        assert json.loads((two / MIRROR_FILE).read_text()) == {"byAccount": {
            "uuid-2": {"presets": [{"id": "id-a"}], "seededFromDraft": True},
            "uuid-9": {"presets": [{"id": "theirs"}]},
        }}

    def test_ssh_connections_are_added_by_id_and_the_source_wins(self, manager):
        one = _profile(_own(manager, "1"), {"uuid-1": _store("a")})
        two = _profile(_own(manager, "2"), {})
        (one / SSH_FILE).write_text(json.dumps({
            "configs": [{"id": "box", "sshHost": "new.example"}, {"id": "lab", "sshHost": "lab"}],
            "trustedHosts": ["new.example", "lab"],
        }))
        (two / SSH_FILE).write_text(json.dumps({
            "configs": [{"id": "box", "sshHost": "old.example"}, {"id": "mine", "sshHost": "m"}],
            "trustedHosts": ["m", "lab"],
        }))
        assert manager.sync_envs(["2"], source="1") == 0
        assert json.loads((two / SSH_FILE).read_text()) == {
            "configs": [
                {"id": "box", "sshHost": "new.example"},
                {"id": "lab", "sshHost": "lab"},
                {"id": "mine", "sshHost": "m"},
            ],
            "trustedHosts": ["new.example", "lab", "m"],
        }

    def test_unreadable_source_ssh_connections_stop_the_sync(self, manager):
        one = _profile(_own(manager, "1"), {"uuid-1": _store("a")})
        two = _profile(_own(manager, "2"), {"uuid-2": _store("mine")})
        (one / SSH_FILE).write_text("{ torn")
        with pytest.raises(SessionError, match="ssh_configs.json is not readable JSON"):
            manager.sync_envs(["2"], source="1")
        assert _entries(two)[store_key("uuid-2")] == _store("mine")

    def test_unreadable_target_ssh_connections_are_not_replaced(self, manager, capsys):
        one = _profile(_own(manager, "1"), {"uuid-1": _store("a")})
        two = _profile(_own(manager, "2"), {"uuid-2": _store("mine")})
        (one / SSH_FILE).write_text('{"configs": [{"id": "box"}]}')
        (two / SSH_FILE).write_text('{"configs": [{"id": "mine"},]}')
        assert manager.sync_envs(["2"], source="1") == 1
        assert (two / SSH_FILE).read_text() == '{"configs": [{"id": "mine"},]}'
        assert _entries(two)[store_key("uuid-2")] == _store("mine")
        assert not (manager.switcher.backup_dir / "history-conflicts").exists()
        err = _plain(capsys.readouterr().err)
        assert "ssh_configs.json is not readable JSON" in err and "Nothing was changed" in err

    def test_a_connection_without_a_usable_id_is_kept_not_fatal(self, manager):
        one = _profile(_own(manager, "1"), {"uuid-1": _store("a")})
        two = _profile(_own(manager, "2"), {})
        (one / SSH_FILE).write_text('{"configs": [{"id": ["odd"]}, {"id": "box", "v": 2}]}')
        (two / SSH_FILE).write_text('{"configs": [{"id": ["odd"]}, {"id": "box", "v": 1}, "x"]}')
        assert manager.sync_envs(["2"], source="1") == 0
        assert json.loads((two / SSH_FILE).read_text())["configs"] == [
            {"id": ["odd"]}, {"id": "box", "v": 2}, {"id": ["odd"]}, "x",
        ]

    def test_an_unreadable_variable_file_is_left_with_a_warning(self, manager, capsys):
        _profile(_own(manager, "1"), {"uuid-1": _store("a")})
        two = _profile(_own(manager, "2"), {})
        (two / ENV_FILE).write_text("{ torn")
        assert manager.sync_envs(["2"], source="1") == 1
        assert (two / ENV_FILE).read_text() == "{ torn"
        assert _entries(two)[store_key("uuid-2")] == _store("a")
        out = _plain(capsys.readouterr().out)
        assert "its environment variables were left as they were" in out
        assert "is not readable JSON" in out

    def test_a_source_without_ssh_connections_leaves_the_targets(self, manager):
        _profile(_own(manager, "1"), {"uuid-1": _store("a")})
        two = _profile(_own(manager, "2"), {})
        (two / SSH_FILE).write_text('{"configs": [{"id": "mine"}]}')
        assert manager.sync_envs(["2"], source="1") == 0
        assert (two / SSH_FILE).read_text() == '{"configs": [{"id": "mine"}]}'
        assert not (two / MIRROR_FILE).exists()


class TestBackup:
    @pytest.fixture(autouse=True)
    def profiles(self, manager):
        _profile(_own(manager, "1"), {"uuid-1": _store("a")})
        self.two = _profile(_own(manager, "2"), {"uuid-2": _store("mine")})
        (self.two / SSH_FILE).write_text('{"configs": []}')
        (_own(manager, "1") / SSH_FILE).write_text('{"configs": [{"id": "box"}]}')

    def _runs(self, manager) -> list[Path]:
        root = manager.switcher.backup_dir / "history-conflicts" / f"desktop-envs-{_own(manager, '2').name}"
        return sorted(root.iterdir()) if root.is_dir() else []

    def test_the_previous_state_is_kept(self, manager):
        assert manager.sync_envs(["2"], source="1") == 0
        (run,) = self._runs(manager)
        assert leveldb.read_db(run / "leveldb").get(store_key("uuid-2")) == _store("mine")
        assert not (run / "leveldb" / "LOCK").exists()
        assert (run / SSH_FILE).read_text() == '{"configs": []}'

    def test_only_the_newest_runs_are_kept(self, manager):
        for _ in range(5):
            assert manager.sync_envs(["2"], source="1") == 0
        assert len(self._runs(manager)) == desktop_envs.BACKUPS_KEPT

    def test_the_newest_runs_survive_within_one_second(self, manager, capsys):
        """Runs in one second, their directories stamped alike: only the
        nanoseconds in the name tell their order, never the random part."""
        clock = iter(1_800_000_000 * 10**9 + i * 1000 for i in range(5))
        suffixes = iter(MagicMock(hex=f"{9 - i}0000000") for i in range(5))
        taken = []
        with patch.object(desktop_envs.time, "time_ns", side_effect=lambda: next(clock)), \
             patch.object(desktop_envs.uuid, "uuid4", side_effect=lambda: next(suffixes)):
            for _ in range(5):
                capsys.readouterr()
                assert manager.sync_envs(["2"], source="1") == 0
                kept = re.search(r"kept under (\S+)", _plain(capsys.readouterr().out)).group(1)
                assert Path(kept).is_dir()
                taken.append(Path(kept))
                for run in self._runs(manager):
                    os.utime(run, ns=(10**18, 10**18))
        assert self._runs(manager) == taken[-desktop_envs.BACKUPS_KEPT:]

    @pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs a settable time zone")
    def test_the_newest_runs_survive_the_end_of_daylight_saving(self, manager, capsys, monkeypatch):
        """01:59 on the local clock, then 01:00 again an hour of names
        later: the runs after the change are still the newest."""
        monkeypatch.setenv("TZ", "EST5EDT,M3.2.0,M11.1.0")
        time.tzset()
        try:
            change = calendar.timegm((2026, 11, 1, 6, 0, 0))
            assert time.localtime(change - 1)[3:6] == (1, 59, 59)
            assert time.localtime(change)[3:6] == (1, 0, 0)
            clock = iter((change - 2 + i) * 10**9 for i in range(5))
            taken = []
            with patch.object(desktop_envs.time, "time_ns", side_effect=lambda: next(clock)):
                for _ in range(5):
                    capsys.readouterr()
                    assert manager.sync_envs(["2"], source="1") == 0
                    kept = re.search(r"kept under (\S+)", _plain(capsys.readouterr().out)).group(1)
                    taken.append(Path(kept))
        finally:
            monkeypatch.undo()
            time.tzset()
        assert self._runs(manager) == taken[-desktop_envs.BACKUPS_KEPT:]

    def test_ctrl_c_puts_the_profile_back(self, manager):
        before = {
            path.relative_to(self.two): path.read_bytes()
            for path in sorted(self.two.rglob("*")) if path.is_file()
        }
        with patch.object(desktop_envs, "_write_json", side_effect=KeyboardInterrupt):
            with pytest.raises(KeyboardInterrupt):
                manager.sync_envs(["2"], source="1")
        after = {
            path.relative_to(self.two): path.read_bytes()
            for path in sorted(self.two.rglob("*")) if path.is_file()
        }
        assert after == before
        assert self._runs(manager) == []

    def test_a_failed_step_puts_the_profile_back(self, manager, capsys):
        before = {
            path.relative_to(self.two): path.read_bytes()
            for path in sorted(self.two.rglob("*")) if path.is_file()
        }
        real_put = leveldb.put

        def put_then_fail(directory, key, value):
            real_put(directory, key, value)
            raise leveldb.LevelDBError("disk full")

        with patch.object(leveldb, "put", side_effect=put_then_fail):
            assert manager.sync_envs(["2"], source="1") == 1
        after = {
            path.relative_to(self.two): path.read_bytes()
            for path in sorted(self.two.rglob("*")) if path.is_file()
        }
        assert after == before
        assert self._runs(manager) == []
        assert "disk full; the profile was put back as it was" in _plain(
            capsys.readouterr().err
        )


def _seal(storage: SafeStorage, value: dict) -> str:
    return storage.encrypt(json.dumps(value))


@macos_only
class TestEnvironmentVariables:
    """``safeStorage`` on macOS: one Keychain password for every profile,
    so a value sealed in one profile opens in another."""

    @pytest.fixture
    def storage(self, block_real_keychain):
        block_real_keychain.set_password("Claude Safe Storage", "Claude", "test-password")
        return SafeStorage(Platform.MACOS)

    @pytest.fixture(autouse=True)
    def profiles(self, manager):
        self.one = _profile(_own(manager, "1"), {"uuid-1": _store("a")})
        self.two = _profile(_own(manager, "2"), {})

    def test_matches_chromiums_os_crypt(self, storage):
        # openssl enc -aes-128-cbc with the PBKDF2 key of "test-password"
        sealed = base64.b64encode(
            b"v10" + bytes.fromhex("4f2e9f07d07d8fbad5fc80461d26cbc4")
        ).decode()
        assert storage.decrypt(sealed) == "hello env"
        assert storage.encrypt("hello env") == sealed

    def test_variables_move_to_the_targets_account(self, manager, storage, capsys):
        global_vars = _seal(storage, {"HTTP_PROXY": "http://proxy"})
        (self.one / ENV_FILE).write_text(json.dumps({
            "envVars": global_vars,
            "tmpDirOverride": "/tmp/x",
            "scopedEnvVars": _seal(storage, {
                "uuid-1": {"id-a": {"TOKEN": "s3cret"}},
                "uuid-7": {"other": {"X": "1"}},
            }),
        }))
        (self.two / ENV_FILE).write_text(json.dumps({
            "envVars": _seal(storage, {"OLD": "1"}),
            "scopedEnvVars": _seal(storage, {
                "uuid-2": {"gone": {"OLD": "1"}},
                "uuid-9": {"theirs": {"KEEP": "1"}},
            }),
            "unrelated": True,
        }))
        assert manager.sync_envs(["2"], source="1") == 0
        written = json.loads((self.two / ENV_FILE).read_text())
        assert written["envVars"] == global_vars
        assert written["tmpDirOverride"] == "/tmp/x" and written["unrelated"] is True
        assert storage.decrypt_scopes(written["scopedEnvVars"]) == {
            "uuid-2": {"id-a": {"TOKEN": "s3cret"}},
            "uuid-9": {"theirs": {"KEEP": "1"}},
        }
        out = _plain(capsys.readouterr().out)
        assert "Safe Storage key from the Keychain" in out and "s3cret" not in out

    def test_a_source_without_variables_clears_the_targets(self, manager, storage):
        (self.two / ENV_FILE).write_text(json.dumps({
            "envVars": _seal(storage, {"OLD": "1"}),
            "tmpDirOverride": "/tmp/old",
            "scopedEnvVars": _seal(storage, {
                "uuid-2": {"gone": {"OLD": "1"}},
                "uuid-9": {"theirs": {"KEEP": "1"}},
            }),
        }))
        assert manager.sync_envs(["2"], source="1") == 0
        written = json.loads((self.two / ENV_FILE).read_text())
        assert set(written) == {"scopedEnvVars"}
        assert storage.decrypt_scopes(written["scopedEnvVars"]) == {
            "uuid-9": {"theirs": {"KEEP": "1"}},
        }

    def test_no_variables_anywhere_never_asks_the_keychain(
        self, manager, block_real_keychain, capsys
    ):
        with patch.object(block_real_keychain, "get_password") as read:
            assert manager.sync_envs(["2"], source="1") == 0
        read.assert_not_called()
        assert not (self.two / ENV_FILE).exists()
        assert "Keychain" not in capsys.readouterr().out

    def test_a_refused_key_still_syncs_the_environments(self, manager, capsys):
        (self.one / ENV_FILE).write_text(json.dumps({"scopedEnvVars": "djEwAAAA"}))
        (self.two / ENV_FILE).write_text('{"envVars": "kept"}')
        assert manager.sync_envs(["2"], source="1") == 1
        assert _entries(self.two)[store_key("uuid-2")] == _store("a")
        assert (self.two / ENV_FILE).read_text() == '{"envVars": "kept"}'
        out = _plain(capsys.readouterr().out)
        assert "environment variables are not copied" in out
        assert "no 'Claude Safe Storage' item" in out
        assert f"{TWO} synced" in out

    def test_a_target_that_does_not_decrypt_keeps_its_variables(
        self, manager, storage, capsys
    ):
        (self.one / ENV_FILE).write_text(json.dumps({
            "scopedEnvVars": _seal(storage, {"uuid-1": {"id-a": {"K": "v"}}}),
        }))
        (self.two / ENV_FILE).write_text('{"scopedEnvVars": "bm90IHNlYWxlZA=="}')
        assert manager.sync_envs(["2"], source="1") == 1
        assert (self.two / ENV_FILE).read_text() == '{"scopedEnvVars": "bm90IHNlYWxlZA=="}'
        assert _entries(self.two)[store_key("uuid-2")] == _store("a")
        assert "its environment variables were left as they were" in _plain(
            capsys.readouterr().out
        )


class TestEnvironmentVariablesElsewhere:
    def test_another_platform_says_so_and_leaves_them(self, manager, capsys):
        manager.platform = Platform.LINUX
        one = _profile(_own(manager, "1"), {"uuid-1": _store("a")})
        two = _profile(_own(manager, "2"), {})
        (one / ENV_FILE).write_text('{"envVars": "sealed"}')
        (two / ENV_FILE).write_text('{"scopedEnvVars": "theirs"}')
        assert manager.sync_envs(["2"], source="1") == 1
        assert (two / ENV_FILE).read_text() == '{"scopedEnvVars": "theirs"}'
        assert _entries(two)[store_key("uuid-2")] == _store("a")
        assert "a key this platform keeps per profile" in _plain(capsys.readouterr().out)

    def test_another_platform_without_variables_is_quiet(self, manager, capsys):
        manager.platform = Platform.LINUX
        _profile(_own(manager, "1"), {"uuid-1": _store("a")})
        two = _profile(_own(manager, "2"), {})
        (two / ENV_FILE).write_text('{"scopedEnvVars": "theirs"}')
        assert manager.sync_envs(["2"], source="1") == 0
        assert (two / ENV_FILE).read_text() == '{"scopedEnvVars": "theirs"}'
        assert "environment variables" not in capsys.readouterr().out


class TestSettings:
    def test_round_trip(self, tmp_path):
        assert load_desktop_settings(tmp_path).env_source is None
        set_setting(tmp_path, "desktop.envSource", "work")
        assert load_desktop_settings(tmp_path).env_source == "work"

    def test_a_bare_slot_number_is_read_as_one(self, tmp_path):
        settings_path(tmp_path).write_text('{"desktop": {"envSource": 2}}')
        assert load_desktop_settings(tmp_path).env_source == "2"

    def test_wrong_type_is_ignored(self, tmp_path):
        settings_path(tmp_path).write_text('{"desktop": {"envSource": ["1"]}}')
        assert load_desktop_settings(tmp_path).env_source is None


class TestCli:
    def _run(self, argv):
        with patch("claude_swap.cli.ClaudeAccountSwitcher"), \
             patch("claude_swap.cli._guard_root"), \
             patch("claude_swap.desktop.supported", return_value=True), \
             patch("claude_swap.desktop_windows.DesktopManager") as cls:
            cls.return_value.sync_envs.return_value = 0
            cli._desktop_command(argv)
        return cls.return_value

    def test_routes_to_the_manager(self, temp_home):
        manager = self._run(["--sync-envs", "2", "--from", "1"])
        manager.sync_envs.assert_called_once_with(["2"], False, "1")
        manager.open.assert_not_called()

    def test_all_without_from_uses_the_setting(self, temp_home):
        manager = self._run(["--sync-envs", "--all"])
        manager.sync_envs.assert_called_once_with([], True, None)

    def test_exit_code_follows_the_manager(self, temp_home):
        with patch("claude_swap.cli.ClaudeAccountSwitcher"), \
             patch("claude_swap.cli._guard_root"), \
             patch("claude_swap.desktop.supported", return_value=True), \
             patch("claude_swap.desktop_windows.DesktopManager") as cls:
            cls.return_value.sync_envs.return_value = 1
            with pytest.raises(SystemExit) as exc:
                cli._desktop_command(["--sync-envs", "2", "--from", "1"])
        assert exc.value.code == 1

    @pytest.mark.parametrize("argv, message", [
        (["--sync-envs"], "--sync-envs needs an account or --all"),
        (["--sync-envs", "--quit", "2"], "--quit, --restart, --delete and --sync-envs are exclusive"),
        (["2", "--from", "1"], "--from only applies to --sync-envs"),
        (["2", "--from", ""], "--from only applies to --sync-envs"),
    ])
    def test_usage_errors(self, temp_home, capsys, argv, message):
        with pytest.raises(SystemExit) as exc:
            cli._desktop_command(argv)
        assert exc.value.code == 2
        assert message in capsys.readouterr().err

    def test_listed_in_help(self, temp_home, capsys):
        with patch.object(sys, "argv", ["claude-swap", "--help"]), \
             pytest.raises(SystemExit):
            cli.main()
        assert "desktop --sync-envs <num|email> --from <num|email>" in capsys.readouterr().out
