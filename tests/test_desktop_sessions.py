"""Every account's Claude Desktop window lists the same Code tab sessions
(``desktop_windows`` with ``desktop_index``): the normal app's per-account
state is linked into each window's folder, and the session records,
worktree registries and side-session notes are copied between the
accounts' own directories."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path, PurePosixPath
from unittest.mock import MagicMock, patch

import pytest

from claude_swap import app_profiles, desktop_index
from claude_swap import desktop_windows as desktop
from claude_swap.desktop_windows import DesktopManager
from claude_swap.exceptions import SessionError
from claude_swap.fsutil import is_link
from claude_swap.models import Platform
from claude_swap.settings import set_setting
from claude_swap.switcher import ClaudeAccountSwitcher

_stock_instance_running = app_profiles.stock_instance_running


def _plain(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def _ps(text: str) -> str:
    """``ps -axo pid=,command=`` output for the given command lines."""
    return "".join(f"{i} {line}\n" for i, line in enumerate(text.splitlines(), 100))


@pytest.fixture
def switcher(temp_home, sample_sequence_data):
    sw = ClaudeAccountSwitcher()
    sw._setup_directories()
    sw._write_json(sw.sequence_file, sample_sequence_data)
    return sw


@pytest.fixture
def manager(switcher):
    """A manager on macOS with no window open unless a test says so."""
    m = DesktopManager(switcher)
    m.platform = Platform.MACOS
    return m


class TestSharedState:
    """The Code tab lists local sessions from ``claude-code-sessions/`` in
    the profile; a fresh profile shows none. The stock profile's copies are
    keyed by account UUID, so every account's profile links to them."""

    @pytest.fixture
    def stock(self, tmp_path):
        stock = tmp_path / "Application Support" / "Claude"
        with patch.object(desktop, "default_user_data_dir", return_value=stock), \
             patch.object(desktop, "running_pids", return_value=[]), \
             patch.object(desktop, "stock_instance_running", return_value=False):
            yield stock

    def test_fresh_profile_links_every_shared_item(self, manager, stock):
        data_dir = manager.data_dir("2", "account2@example.com")
        data_dir.mkdir(parents=True)
        manager.sync_shared_state(data_dir)
        for name in desktop.SHARED_STATE_ITEMS:
            link = data_dir / name
            assert is_link(link) and link.resolve() == (stock / name).resolve()
            assert (stock / name).is_dir()

    def test_nothing_is_shared_off_macos(self, manager, stock):
        manager.platform = Platform.WINDOWS
        data_dir = manager.data_dir("2", "account2@example.com")
        data_dir.mkdir(parents=True)
        manager.sync_shared_state(data_dir, "2")
        assert list(data_dir.iterdir()) == []
        assert manager.sync_session_index() == 0

    def test_profiles_own_copy_is_merged_then_linked(self, manager, stock, capsys):
        data_dir = manager.data_dir("1", "account1@example.com")
        own = data_dir / "claude-code-sessions" / "acct-uuid" / "org-uuid"
        own.mkdir(parents=True)
        (own / "local_new.json").write_text("new")
        (own / "local_same.json").write_text("same")
        (own / "local_diff.json").write_text("profile version")
        shared = stock / "claude-code-sessions" / "acct-uuid" / "org-uuid"
        shared.mkdir(parents=True)
        (shared / "local_same.json").write_text("same")
        (shared / "local_diff.json").write_text("stock version")
        manager.sync_shared_state(data_dir)
        assert is_link(data_dir / "claude-code-sessions")
        assert (shared / "local_new.json").read_text() == "new"
        assert (shared / "local_diff.json").read_text() == "stock version"
        conflicts = manager.switcher.backup_dir / "history-conflicts"
        kept = list(conflicts.rglob("local_diff.json"))
        assert len(kept) == 1 and kept[0].read_text() == "profile version"
        assert f"desktop-{data_dir.name}" in str(kept[0])
        out = _plain(capsys.readouterr().out)
        assert "merged the profile's claude-code-sessions" in out
        assert "1 file(s) in claude-code-sessions differed" in out

    def _archived(self, manager, stock, mine, theirs):
        data_dir = manager.data_dir("1", "account1@example.com")
        own = data_dir / "claude-code-sessions" / "acct-uuid" / "org-uuid"
        own.mkdir(parents=True)
        (own / "archived-sessions.idx").write_text(mine)
        shared = stock / "claude-code-sessions" / "acct-uuid" / "org-uuid"
        shared.mkdir(parents=True)
        (shared / "archived-sessions.idx").write_text(theirs)
        manager.sync_shared_state(data_dir)
        conflicts = manager.switcher.backup_dir / "history-conflicts"
        return shared / "archived-sessions.idx", list(conflicts.rglob("archived-sessions.idx"))

    def test_archived_lists_are_unioned_into_the_shared_copy(self, manager, stock):
        target, aside = self._archived(
            manager, stock, '{"v":1,"archived":["local_b"]}', '{"v":1,"archived":["local_a"]}'
        )
        assert json.loads(target.read_text()) == {"v": 1, "archived": ["local_a", "local_b"]}
        assert not aside

    @pytest.mark.parametrize("mine", [
        '{"v":1,"archived":[{}]}',
        '{"v":1,"archived":["local_b",3]}',
        '{"v":2,"archived":["local_b"]}',
        '{"archived":["local_b"]}',
    ])
    def test_an_archived_list_in_another_shape_is_set_aside(self, manager, stock, mine):
        theirs = '{"v":1,"archived":["local_a"]}'
        target, aside = self._archived(manager, stock, mine, theirs)
        assert target.read_text() == theirs
        assert [p.read_text() for p in aside] == [mine]

    def test_archived_lists_are_not_unioned_while_the_stock_app_is_open(self, manager, stock):
        """The app rewrites its list from memory; a union written under it
        could drop a session it archived in between."""
        mine, theirs = '{"v":1,"archived":["local_b"]}', '{"v":1,"archived":["local_a"]}'
        with patch.object(desktop, "stock_instance_running", return_value=True):
            target, aside = self._archived(manager, stock, mine, theirs)
        assert target.read_text() == theirs
        assert [p.read_text() for p in aside] == [mine]

    def test_link_elsewhere_is_repointed(self, manager, stock, tmp_path, capsys):
        data_dir = manager.data_dir("1", "account1@example.com")
        data_dir.mkdir(parents=True)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (data_dir / "claude-code-sessions").symlink_to(elsewhere)
        manager.sync_shared_state(data_dir)
        assert (data_dir / "claude-code-sessions").resolve() == (
            stock / "claude-code-sessions"
        ).resolve()
        assert "stays there" not in capsys.readouterr().out

    def test_what_a_repointed_link_led_to_stays_and_is_named(
        self, manager, stock, tmp_path, capsys
    ):
        """The stock profile moved, as it does on Windows once the MSIX
        package's folder is known: the old shared copy is not merged, and
        the user is told where it is."""
        data_dir = manager.data_dir("1", "account1@example.com")
        data_dir.mkdir(parents=True)
        old = tmp_path / "old stock" / "claude-code-sessions"
        (old / "uuid-1").mkdir(parents=True)
        (old / "uuid-1" / "local_a.json").write_text("a")
        (data_dir / "claude-code-sessions").symlink_to(old)
        manager.sync_shared_state(data_dir)
        assert (data_dir / "claude-code-sessions").resolve() == (
            stock / "claude-code-sessions"
        ).resolve()
        assert (old / "uuid-1" / "local_a.json").read_text() == "a"
        said = capsys.readouterr().out
        assert f"what {old.resolve()} holds stays there" in said

    def test_a_repointed_link_that_cannot_be_read_is_named_a_dangling_one_is_not(
        self, manager, stock, tmp_path, capsys
    ):
        data_dir = manager.data_dir("1", "account1@example.com")
        data_dir.mkdir(parents=True)
        link = data_dir / "claude-code-sessions"
        link.symlink_to(tmp_path / "gone")
        manager.sync_shared_state(data_dir)
        assert "stays there" not in capsys.readouterr().out
        link.unlink()
        old = tmp_path / "old stock"
        old.mkdir()
        link.symlink_to(old)
        iterdir = Path.iterdir

        def unreadable(path):
            if path == link:
                raise PermissionError(13, "denied")
            return iterdir(path)

        with patch.object(Path, "iterdir", unreadable):
            manager.sync_shared_state(data_dir)
        assert f"what {old.resolve()} holds stays there" in capsys.readouterr().out
        assert link.resolve() == (stock / "claude-code-sessions").resolve()

    def test_sharing_off_removes_the_link_and_keeps_a_real_dir(
        self, manager, stock
    ):
        set_setting(manager.switcher.backup_dir, "desktop.shareSessions", "false")
        data_dir = manager.data_dir("1", "account1@example.com")
        (stock / "claude-code-sessions").mkdir(parents=True)
        data_dir.mkdir(parents=True)
        (data_dir / "claude-code-sessions").symlink_to(stock / "claude-code-sessions")
        (data_dir / "spaces-present").mkdir()
        manager.sync_shared_state(data_dir)
        assert not (data_dir / "claude-code-sessions").exists()
        assert (data_dir / "spaces-present").is_dir()
        assert not (data_dir / "spaces-present").is_symlink()

    def test_a_volume_without_directory_links_keeps_the_profile_private(
        self, manager, stock, capsys
    ):
        data_dir = manager.data_dir("1", "account1@example.com")
        (data_dir / "claude-code-sessions").mkdir(parents=True)
        with patch.object(desktop, "can_junction", return_value=False):
            manager.sync_shared_state(data_dir, "1")
        assert (data_dir / "claude-code-sessions").is_dir()
        assert not any((data_dir / n).is_symlink() for n in desktop.SHARED_STATE_ITEMS)
        assert "not sharing sessions" in _plain(capsys.readouterr().out)

    def test_open_shares_a_used_folder_only_when_its_window_is_closed(self, manager):
        """A first start is left alone, so ``desktop.open_window`` can still
        tell whether the app took the folder."""
        from claude_swap import desktop as upstream

        data_dir = manager.data_dir("1", "account1@example.com")
        opened = patch.object(
            upstream, "open_window", return_value=upstream.OpenResult(pid=1, started=True)
        )
        with opened, patch.object(desktop, "running_pids", return_value=[]), \
             patch.object(manager, "sync_shared_state") as sync:
            manager.open(["1"])
        sync.assert_not_called()
        (data_dir / "Preferences").parent.mkdir(parents=True)
        (data_dir / "Preferences").write_text("{}")
        with opened, patch.object(desktop, "running_pids", return_value=[]), \
             patch.object(manager, "sync_shared_state") as sync:
            manager.open(["1"])
        sync.assert_called_once_with(data_dir, "1")
        with opened, patch.object(desktop, "running_pids", return_value=[4]), \
             patch.object(manager, "sync_shared_state") as sync:
            manager.open(["1"])
        sync.assert_not_called()

    @pytest.fixture
    def index(self, manager, stock):
        """Accounts 1 and 2 in their own orgs, the stock app signed in as 1."""
        data = manager.switcher._get_sequence_data()
        data["accounts"]["1"]["organizationUuid"] = "org-1"
        data["accounts"]["2"]["organizationUuid"] = "org-2"
        stock.mkdir(parents=True)
        (stock / "config.json").write_text(json.dumps({"lastKnownAccountUuid": "uuid-1"}))
        root = stock / "claude-code-sessions"
        (root / "uuid-1" / "org-1").mkdir(parents=True)
        (root / "uuid-1" / "org-1" / "local_a.json").write_text("a")
        with patch.object(manager.switcher, "_get_sequence_data", return_value=data):
            yield root

    def _open(self, manager, number):
        email = f"account{number}@example.com"
        data_dir = manager.data_dir(number, email)
        data_dir.mkdir(parents=True, exist_ok=True)
        manager.sync_shared_state(data_dir, number)
        return data_dir

    def test_every_account_keeps_a_real_index_listing_the_same_sessions(
        self, manager, index
    ):
        self._open(manager, "2")
        own = index / "uuid-2" / "org-2"
        assert own.is_dir() and not is_link(own)
        assert (own / "local_a.json").read_text() == "a"
        (own / "local_b.json").write_text("b")
        self._open(manager, "1")
        assert (index / "uuid-1" / "org-1" / "local_b.json").read_text() == "b"

    def test_a_linked_index_from_an_earlier_release_becomes_real(self, manager, index):
        own = index / "uuid-2" / "org-2"
        own.parent.mkdir(parents=True)
        own.symlink_to(index / "uuid-1" / "org-1")
        self._open(manager, "2")
        assert not is_link(own)
        assert (own / "local_a.json").read_text() == "a"
        assert (index / "uuid-1" / "org-1" / "local_a.json").read_text() == "a"

    def test_the_newest_copy_wins_and_drops_the_archived_hint(self, manager, index):
        self._open(manager, "2")
        one = index / "uuid-1" / "org-1"
        two = index / "uuid-2" / "org-2"
        (one / "local_a.json").write_text("old")
        (two / "local_a.json").write_text("new")
        (one / "archived-sessions.idx").write_text('{"v":1,"archived":[]}')
        os.utime(one / "local_a.json", ns=(1, 1_000_000_000))
        os.utime(two / "local_a.json", ns=(1, 2_000_000_000))
        assert manager.sync_session_index() == 1
        assert (one / "local_a.json").read_text() == "new"
        assert not (one / "archived-sessions.idx").exists()
        assert manager.sync_session_index() == 0

    def test_a_session_deleted_in_one_window_goes_from_every_index(
        self, manager, index
    ):
        self._open(manager, "2")
        one = index / "uuid-1" / "org-1"
        two = index / "uuid-2" / "org-2"
        (two / "local_a.json").unlink()
        manager.sync_session_index()
        assert not (one / "local_a.json").exists()
        (one / "local_c.json").write_text("c")
        manager.sync_session_index()
        (two / "local_c.json").unlink()
        (one / "local_c.json").write_text("c, saved again")
        manager.sync_session_index()
        assert (two / "local_c.json").read_text() == "c, saved again"

    def test_an_unreadable_index_stops_the_sync_instead_of_deleting(
        self, manager, index
    ):
        self._open(manager, "2")
        one = index / "uuid-1" / "org-1"
        listdir = os.listdir

        def refuse(path):
            if Path(path) == index / "uuid-2" / "org-2":
                raise PermissionError(13, "denied", str(path))
            return listdir(path)

        with patch.object(desktop_index.os, "listdir", side_effect=refuse):
            assert manager.sync_session_index() == 0
        assert (one / "local_a.json").read_text() == "a"

    def test_a_copy_that_failed_is_retried_on_the_next_sync(self, manager, index):
        self._open(manager, "2")
        one = index / "uuid-1" / "org-1"
        two = index / "uuid-2" / "org-2"
        (one / "local_a.json").write_text("new")
        os.utime(one / "local_a.json", ns=(1, 9_000_000_000_000_000_000))
        with patch.object(desktop_index, "replace_with_retry", side_effect=OSError("busy")):
            assert manager.sync_session_index() == 0
        assert (two / "local_a.json").read_text() == "a"
        assert manager.sync_session_index() == 1
        assert (two / "local_a.json").read_text() == "new"

    def test_a_save_made_during_the_sync_is_not_overwritten(self, manager, index):
        self._open(manager, "2")
        one = index / "uuid-1" / "org-1"
        two = index / "uuid-2" / "org-2"
        (one / "local_a.json").write_text("older")
        os.utime(one / "local_a.json", ns=(1, 9_000_000_000_000_000_000))
        read_as = desktop_index._read_as

        def save_meanwhile(path, fingerprint):
            text = read_as(path, fingerprint)
            (two / "local_a.json").write_text("saved by the app")
            return text

        with patch.object(desktop_index, "_read_as", side_effect=save_meanwhile):
            manager.sync_session_index()
        assert (two / "local_a.json").read_text() == "saved by the app"

    def test_a_copy_keeps_the_time_of_the_version_it_copies(self, manager, index):
        """A copy dated when it was made would outrank a save the app made
        after the sync read the source, and replace it on the next sync."""
        self._open(manager, "2")
        one = index / "uuid-1" / "org-1"
        two = index / "uuid-2" / "org-2"
        saved = 9_000_000_000_000_000_000
        (one / "local_a.json").write_text("v1")
        os.utime(one / "local_a.json", ns=(1, saved))
        read_as = desktop_index._read_as

        def save_after_the_read(path, fingerprint):
            text = read_as(path, fingerprint)
            if Path(path) == one / "local_a.json" and text == "v1":
                (one / "local_a.json").write_text("v2, saved by the app")
                os.utime(one / "local_a.json", ns=(1, saved + 1_000_000_000))
            return text

        with patch.object(desktop_index, "_read_as", side_effect=save_after_the_read):
            manager.sync_session_index()
        assert (two / "local_a.json").read_text() == "v1"
        assert (two / "local_a.json").stat().st_mtime_ns == saved
        manager.sync_session_index()
        assert (one / "local_a.json").read_text() == "v2, saved by the app"
        assert (two / "local_a.json").read_text() == "v2, saved by the app"

    def test_an_open_window_only_gains_records_until_it_closes(self, manager, index):
        self._open(manager, "2")
        one = index / "uuid-1" / "org-1"
        two = index / "uuid-2" / "org-2"
        (two / "archived-sessions.idx").write_text('{"v":1,"archived":[]}')
        (one / "local_a.json").write_text("newer")
        os.utime(one / "local_a.json", ns=(1, 9_000_000_000_000_000_000))
        (one / "local_b.json").write_text("b")
        with patch.object(desktop, "running_pids", return_value=[7]):
            assert manager.sync_session_index() == 1
            assert manager.sync_session_index() == 0
        assert (two / "local_b.json").read_text() == "b"
        assert (two / "local_a.json").read_text() == "a"
        assert (two / "archived-sessions.idx").exists()
        assert manager.sync_session_index() == 1
        assert (two / "local_a.json").read_text() == "newer"
        assert not (two / "archived-sessions.idx").exists()

    def test_a_delete_waits_for_an_open_window_to_close(self, manager, index):
        self._open(manager, "2")
        one = index / "uuid-1" / "org-1"
        two = index / "uuid-2" / "org-2"
        (one / "local_a.json").unlink()
        with patch.object(desktop, "running_pids", return_value=[7]):
            assert manager.sync_session_index() == 0
        assert (two / "local_a.json").read_text() == "a"
        assert not (one / "local_a.json").exists()
        assert manager.sync_session_index() == 1
        assert not (two / "local_a.json").exists()
        assert not (one / "local_a.json").exists()

    def test_the_stock_apps_index_is_open_while_the_stock_app_runs(self, manager, index):
        self._open(manager, "2")
        one = index / "uuid-1" / "org-1"
        two = index / "uuid-2" / "org-2"
        (two / "local_a.json").write_text("newer")
        os.utime(two / "local_a.json", ns=(1, 9_000_000_000_000_000_000))
        with patch.object(desktop, "stock_instance_running", return_value=True):
            assert manager.sync_session_index() == 0
        assert (one / "local_a.json").read_text() == "a"
        assert manager.sync_session_index() == 1
        assert (one / "local_a.json").read_text() == "newer"

    def test_a_window_it_cannot_check_counts_as_open(self, manager, stock, tmp_path):
        profile = tmp_path / "profile"
        with patch.object(desktop, "running_pids", side_effect=SessionError("no pgrep")):
            assert manager._window_open(profile, stock)
        with patch.object(desktop, "running_pids", return_value=[]):
            assert not manager._window_open(profile, stock)
        app = "/Applications/Claude.app/Contents/MacOS/Claude"
        with patch.object(desktop, "stock_instance_running", _stock_instance_running), \
             patch.object(desktop, "stock_apps", return_value=[PurePosixPath("/Applications/Claude.app")]), \
             patch.object(app_profiles.subprocess, "run") as run:
            run.return_value = MagicMock(stdout=_ps(f"{app} --user-data-dir=/x"), returncode=0)
            assert not manager._window_open(stock, stock)
            run.return_value = MagicMock(stdout=_ps(app), returncode=0)
            assert manager._window_open(stock, stock)
            run.return_value = MagicMock(stdout="", stderr="ps: no", returncode=1)
            assert manager._window_open(stock, stock)
            run.side_effect = subprocess.TimeoutExpired("ps", 10)
            assert manager._window_open(stock, stock)

    def test_the_stock_app_counts_wherever_it_is_installed(self, manager, stock):
        system = PurePosixPath("/Applications/Claude.app")
        user = PurePosixPath("/Users/x/Applications/Claude.app")
        with patch.object(desktop, "stock_instance_running", _stock_instance_running), \
             patch.object(desktop, "stock_apps", return_value=[system, user]), \
             patch.object(app_profiles.subprocess, "run") as run:
            run.return_value = MagicMock(stdout=_ps(f"{user}/Contents/MacOS/Claude"), returncode=0)
            assert manager._window_open(stock, stock)
            run.return_value = MagicMock(stdout="", returncode=0)
            assert not manager._window_open(stock, stock)

    def test_an_unknown_stock_account_keeps_every_index_open_while_it_runs(
        self, manager, index, stock
    ):
        """With its ``config.json`` unreadable the stock app may be saving
        into any account's index, also one whose own window is closed."""
        self._open(manager, "1")
        self._open(manager, "2")
        one = index / "uuid-1" / "org-1"
        two = index / "uuid-2" / "org-2"
        (one / "local_a.json").write_text("newer")
        os.utime(one / "local_a.json", ns=(1, 9_000_000_000_000_000_000))
        (stock / "config.json").write_text("{")
        with patch.object(desktop, "stock_instance_running", return_value=True):
            assert manager.sync_session_index() == 0
        assert (two / "local_a.json").read_text() == "a"
        assert manager.sync_session_index() == 1
        assert (two / "local_a.json").read_text() == "newer"

    def test_a_stock_app_signed_in_as_nobody_keeps_no_index_open(self, manager, index, stock):
        self._open(manager, "1")
        self._open(manager, "2")
        one = index / "uuid-1" / "org-1"
        two = index / "uuid-2" / "org-2"
        (one / "local_a.json").write_text("newer")
        os.utime(one / "local_a.json", ns=(1, 9_000_000_000_000_000_000))
        (stock / "config.json").unlink()
        with patch.object(desktop, "stock_instance_running", return_value=True):
            assert manager.sync_session_index() == 1
        assert (two / "local_a.json").read_text() == "newer"

    def _state(self, manager):
        return manager.switcher.backup_dir / "desktop" / desktop.SESSION_SYNC_STATE

    def test_the_windows_are_looked_at_under_the_sync_lock(self, manager, index):
        """A sync that waited for another one, or for a window being opened,
        must see what that left: the open windows are read with the lock held."""
        self._open(manager, "2")
        held = []

        def look(window, stock):
            other = desktop_index.lock(self._state(manager))
            held.append(not other.acquire(timeout=0))
            other.release()
            return False

        with patch.object(manager, "_window_open", side_effect=look):
            manager.sync_session_index()
        assert held and all(held)

    def test_a_window_opened_while_records_sync_keeps_its_registry(
        self, manager, index, stock, tmp_path
    ):
        data_dir = self._open(manager, "2")
        self._registry(stock, {"wt-a": self._worktree(tmp_path, "wt-a", "local_s")})
        theirs = self._registry(data_dir, {"wt-b": self._worktree(tmp_path, "wt-b", "local_t")})
        before = theirs.read_text()
        # Closed when the records sync starts, open by the time they are done.
        answers = iter([False, False])
        with patch.object(manager, "_window_open", side_effect=lambda w, s: next(answers, w == data_dir)):
            manager.sync_session_index()
        assert theirs.read_text() == before

    def _three(self, tmp_path):
        dirs = [tmp_path / name for name in "abc"]
        for d in dirs:
            d.mkdir()
        return dirs, tmp_path / "state.json"

    def _sync(self, dirs, state, live=()):
        return desktop_index.sync(
            [desktop_index.IndexDir(d, d, d in live) for d in dirs], [], state
        )

    def test_a_copy_that_landed_is_recorded_when_another_did_not(self, tmp_path):
        """Otherwise deleting the source reads as the landed copy being new,
        and the session comes back."""
        (a, b, c), state = self._three(tmp_path)
        (a / "local_n.json").write_text("n")
        publish = desktop_index._publish

        def fail_in_c(target, *args, **kwargs):
            return None if target.parent == c else publish(target, *args, **kwargs)

        with patch.object(desktop_index, "_publish", side_effect=fail_in_c):
            assert self._sync([a, b, c], state) == 1
        assert (b / "local_n.json").read_text() == "n"
        (a / "local_n.json").unlink()
        assert self._sync([a, b, c], state) == 1
        assert not any((d / "local_n.json").exists() for d in (a, b, c))
        assert self._sync([a, b, c], state) == 0

    def test_a_copy_that_did_not_land_is_retried(self, tmp_path):
        (a, b, c), state = self._three(tmp_path)
        (a / "local_n.json").write_text("n")
        publish = desktop_index._publish

        def fail_in_c(target, *args, **kwargs):
            return None if target.parent == c else publish(target, *args, **kwargs)

        with patch.object(desktop_index, "_publish", side_effect=fail_in_c):
            self._sync([a, b, c], state)
        assert self._sync([a, b, c], state) == 1
        assert (c / "local_n.json").read_text() == "n"
        assert json.loads(state.read_text())["partial"] == []

    def test_a_delete_reaches_the_copy_a_sync_wrote_beside_an_open_window(self, tmp_path):
        """A saves a new version, closed B takes it, open C keeps the old
        one. Deleting the session in A then removes B's copy, and C's once
        its window is closed; neither brings it back."""
        (a, b, c), state = self._three(tmp_path)
        (a / "local_n.json").write_text("v1")
        self._sync([a, b, c], state)
        (a / "local_n.json").write_text("v2")
        os.utime(a / "local_n.json", ns=(1, 9_000_000_000_000_000_000))
        assert self._sync([a, b, c], state, live=[c]) == 1
        assert (b / "local_n.json").read_text() == "v2"
        assert (c / "local_n.json").read_text() == "v1"
        (a / "local_n.json").unlink()
        assert self._sync([a, b, c], state, live=[c]) == 1
        assert not (b / "local_n.json").exists()
        assert (c / "local_n.json").read_text() == "v1"
        assert self._sync([a, b, c], state) == 1
        assert not any((d / "local_n.json").exists() for d in (a, b, c))

    def test_a_save_outlives_a_delete_past_an_open_windows_old_copy(self, tmp_path):
        """The old copy an open window still holds must not keep the newer
        save from reaching the window the session was deleted in."""
        (a, b, c), state = self._three(tmp_path)
        (a / "local_n.json").write_text("v1")
        self._sync([a, b, c], state)
        (a / "local_n.json").unlink()
        (b / "local_n.json").write_text("v2")
        os.utime(b / "local_n.json", ns=(1, 9_000_000_000_000_000_000))
        assert self._sync([a, b, c], state, live=[c]) == 1
        assert (a / "local_n.json").read_text() == "v2"
        assert (c / "local_n.json").read_text() == "v1"
        assert self._sync([a, b, c], state, live=[c]) == 0
        assert self._sync([a, b, c], state) == 1
        assert [(d / "local_n.json").read_text() for d in (a, b, c)] == ["v2"] * 3

    def test_a_save_seen_while_every_window_was_open_is_older_than_a_later_delete(
        self, tmp_path
    ):
        """Nothing lands while every window is open, but the save is one the
        sync saw: a session deleted after it stays deleted."""
        (a, b, c), state = self._three(tmp_path)
        (a / "local_n.json").write_text("v1")
        self._sync([a, b, c], state)
        (b / "local_n.json").write_text("v2")
        os.utime(b / "local_n.json", ns=(1, 9_000_000_000_000_000_000))
        assert self._sync([a, b, c], state, live=[a, b, c]) == 0
        assert json.loads(state.read_text())["partial"] == ["local_n.json"]
        (a / "local_n.json").unlink()
        assert self._sync([a, b, c], state, live=[a, b, c]) == 0
        assert not (a / "local_n.json").exists()
        assert self._sync([a, b, c], state) == 2
        assert not any((d / "local_n.json").exists() for d in (a, b, c))

    def test_a_save_made_after_the_one_a_sync_saw_still_undoes_a_delete(self, tmp_path):
        (a, b, c), state = self._three(tmp_path)
        (a / "local_n.json").write_text("v1")
        self._sync([a, b, c], state)
        (b / "local_n.json").write_text("v2")
        os.utime(b / "local_n.json", ns=(1, 8_000_000_000_000_000_000))
        self._sync([a, b, c], state, live=[a, b, c])
        (a / "local_n.json").unlink()
        (b / "local_n.json").write_text("v3!")
        os.utime(b / "local_n.json", ns=(1, 9_000_000_000_000_000_000))
        assert self._sync([a, b, c], state, live=[a, b, c]) == 1
        assert (a / "local_n.json").read_text() == "v3!"

    @pytest.mark.parametrize("history", [
        b"\xff\xfe not utf-8",
        b"[]",
        b'{"dirs": [], "partial": {}}',
        b'{"dirs": {"KEY": null}, "partial": [3]}',
    ])
    def test_a_sync_history_in_another_shape_starts_over(self, tmp_path, history):
        (a, b, c), state = self._three(tmp_path)
        (a / "local_n.json").write_text("n")
        state.write_bytes(history.replace(b"KEY", json.dumps(str(a)).strip('"').encode()))
        assert self._sync([a, b, c], state) == 2
        assert set(json.loads(state.read_text())["dirs"]) == {str(a), str(b), str(c)}

    def test_a_directory_whose_history_is_unusable_is_read_as_new(self, tmp_path):
        """Its copy then counts as saved since, which brings a deleted
        record back and removes nothing."""
        (a, b, c), state = self._three(tmp_path)
        (a / "local_n.json").write_text("n")
        self._sync([a, b, c], state)
        stored = json.loads(state.read_text())
        stored["dirs"][str(c)] = None
        state.write_text(json.dumps(stored))
        (a / "local_n.json").unlink()
        assert self._sync([a, b, c], state) == 1
        assert [(d / "local_n.json").read_text() for d in (a, b, c)] == ["n"] * 3
        assert self._sync([a, b, c], state) == 0

    def test_a_sync_history_it_cannot_read_stops_the_sync(self, manager, index):
        """With an empty history the copy another window still holds would
        read as new and undo the delete."""
        self._open(manager, "2")
        one = index / "uuid-1" / "org-1"
        two = index / "uuid-2" / "org-2"
        state = self._state(manager)
        saved = state.read_text()
        (two / "local_a.json").unlink()
        state.unlink()
        state.mkdir()
        assert manager.sync_session_index() == 0
        assert (one / "local_a.json").exists() and not (two / "local_a.json").exists()
        state.rmdir()
        state.write_text(saved)
        assert manager.sync_session_index() == 1
        assert not (one / "local_a.json").exists()

    def test_a_sync_history_that_does_not_parse_starts_over_and_removes_nothing(
        self, manager, index
    ):
        self._open(manager, "2")
        one = index / "uuid-1" / "org-1"
        two = index / "uuid-2" / "org-2"
        (two / "local_a.json").unlink()
        self._state(manager).write_text("{")
        assert manager.sync_session_index() == 1
        assert (one / "local_a.json").read_text() == "a"
        assert (two / "local_a.json").read_text() == "a"
        assert json.loads(self._state(manager).read_text())["dirs"]

    def test_a_save_made_before_the_delete_reaches_it_is_kept(self, manager, index):
        self._open(manager, "2")
        one = index / "uuid-1" / "org-1"
        two = index / "uuid-2" / "org-2"
        (two / "local_a.json").unlink()
        listing = desktop_index._listing

        saves = iter(["saved by the app"])

        def save_after_listing(path):
            found = listing(path)
            if Path(path) == one:
                for text in saves:
                    (one / "local_a.json").write_text(text)
            return found

        with patch.object(desktop_index, "_listing", side_effect=save_after_listing):
            manager.sync_session_index()
        assert (one / "local_a.json").read_text() == "saved by the app"
        manager.sync_session_index()
        assert (two / "local_a.json").read_text() == "saved by the app"

    def test_a_new_copy_never_lands_on_a_record_made_meanwhile(self, manager, index):
        self._open(manager, "2")
        one = index / "uuid-1" / "org-1"
        two = index / "uuid-2" / "org-2"
        (one / "local_b.json").write_text("b")
        read_as = desktop_index._read_as

        def create_meanwhile(path, fingerprint):
            (two / "local_b.json").write_text("made by the app")
            return read_as(path, fingerprint)

        with patch.object(desktop_index, "_read_as", side_effect=create_meanwhile):
            manager.sync_session_index()
        assert (two / "local_b.json").read_text() == "made by the app"
        assert sorted(p.name for p in two.iterdir()) == ["local_a.json", "local_b.json"]

    def test_the_temp_file_of_a_new_record_is_removed_past_a_busy_moment(self, tmp_path):
        tmp = tmp_path / "local_b.json.x.tmp"
        tmp.write_text("b")
        unlink = os.unlink
        busy = iter([PermissionError(13, "in use")])

        def unlink_when_free(path):
            for exc in busy:
                raise exc
            unlink(path)

        with patch.object(desktop_index.os, "unlink", side_effect=unlink_when_free), \
             patch.object(desktop_index.time, "sleep"):
            desktop_index._drop(str(tmp))
        assert not tmp.exists()

    def test_a_filesystem_without_hard_links_gets_no_new_record(self, manager, index):
        """A rename standing in for the link could land on a record the app
        made between the check and the rename, in a window that just opened."""
        self._open(manager, "2")
        one = index / "uuid-1" / "org-1"
        two = index / "uuid-2" / "org-2"
        (one / "local_b.json").write_text("b")
        with patch.object(desktop_index.os, "link", side_effect=OSError(1, "not permitted")), \
             patch.object(desktop_index, "replace_with_retry") as rename:
            assert manager.sync_session_index() == 0
        rename.assert_not_called()
        assert sorted(p.name for p in two.iterdir()) == ["local_a.json"]
        assert manager.sync_session_index() == 1
        assert (two / "local_b.json").read_text() == "b"

    def _registry(self, profile, worktrees, **extra):
        path = profile / desktop_index.WORKTREE_REGISTRY
        path.write_text(json.dumps({"schemaVersion": 2, **extra, "worktrees": worktrees}, indent="\t"))
        return path

    def _worktree(self, tmp_path, name, lessee):
        path = tmp_path / "repo" / ".claude" / "worktrees" / name
        path.mkdir(parents=True, exist_ok=True)
        return {"name": name, "path": str(path), "leasedBy": lessee}

    def test_a_session_keeps_its_worktree_in_every_window(
        self, manager, index, stock, tmp_path
    ):
        data_dir = self._open(manager, "2")
        (index / "uuid-1" / "org-1" / "local_s.json").write_text(
            json.dumps({"sessionId": "local_s", "worktreeName": "wt-b"})
        )
        old = self._worktree(tmp_path, "wt-a", "local_s")
        current = self._worktree(tmp_path, "wt-b", "local_s")
        released = {**current, "leasedBy": None}
        gone = {"name": "wt-gone", "path": str(tmp_path / "gone"), "leasedBy": "local_x"}
        mine = self._registry(stock, {"wt-a": old, "wt-b": released}, originPins={"k": 1})
        theirs = self._registry(data_dir, {"wt-b": current, "wt-gone": gone})
        manager.sync_session_index()
        stock_view = json.loads(mine.read_text())
        assert stock_view["worktrees"]["wt-b"]["leasedBy"] == "local_s"
        assert stock_view["worktrees"]["wt-a"] == old
        assert "wt-gone" not in stock_view["worktrees"]
        assert stock_view["originPins"] == {"k": 1}
        assert json.loads(theirs.read_text())["worktrees"]["wt-a"] == old
        before = mine.read_text(), theirs.read_text()
        manager.sync_session_index()
        assert (mine.read_text(), theirs.read_text()) == before

    def test_an_index_not_made_yet_leases_nothing(self, tmp_path):
        assert desktop_index.leases([tmp_path / "uuid-2" / "org-2"]) == {}

    def test_leases_read_a_record_again_only_once_it_changed(self, tmp_path):
        record = tmp_path / "local_s.json"
        record.write_text(json.dumps({"sessionId": "local_s", "worktreeName": "wt-a"}))
        assert desktop_index.leases([tmp_path]) == {"wt-a": "local_s"}
        with patch.object(desktop_index, "_lease") as read:
            assert desktop_index.leases([tmp_path]) == {"wt-a": "local_s"}
        read.assert_not_called()
        record.write_text(json.dumps({"sessionId": "local_s", "worktreeName": "wt-b2"}))
        assert desktop_index.leases([tmp_path]) == {"wt-b2": "local_s"}
        record.write_text(json.dumps({"sessionId": "local_s", "worktreeName": "wt-b2", "isArchived": True}))
        assert desktop_index.leases([tmp_path]) == {}

    def test_the_newest_copy_of_a_record_says_what_it_leases(self, tmp_path):
        """Until every copy has landed an index can hold an older version,
        which may still lease a worktree the session has since left."""
        old, new = tmp_path / "old", tmp_path / "new"
        for d, worktree, mtime in ((old, "wt-old", 1), (new, "wt-new", 2)):
            d.mkdir()
            (d / "local_s.json").write_text(json.dumps({"sessionId": "local_s", "worktreeName": worktree}))
            os.utime(d / "local_s.json", ns=(1, mtime * 1_000_000_000))
        assert desktop_index.leases([old, new]) == {"wt-new": "local_s"}
        assert desktop_index.leases([new, old]) == {"wt-new": "local_s"}
        (new / "local_s.json").write_text(json.dumps({"sessionId": "local_s", "worktreeName": "wt-new", "isArchived": True}))
        os.utime(new / "local_s.json", ns=(1, 3_000_000_000))
        assert desktop_index.leases([new, old]) == {}

    def test_a_record_that_could_not_be_read_is_read_again(self, tmp_path):
        record = tmp_path / "local_s.json"
        record.write_text(json.dumps({"sessionId": "local_s", "worktreeName": "wt-a"}))
        lease = desktop_index._lease
        with patch.object(desktop_index, "_lease", side_effect=PermissionError(13, "denied")):
            assert desktop_index.leases([tmp_path]) == {}
        with patch.object(desktop_index, "_lease", side_effect=lease) as read:
            assert desktop_index.leases([tmp_path]) == {"wt-a": "local_s"}
        read.assert_called_once()

    def test_a_window_without_a_registry_gets_one(self, manager, index, stock, tmp_path):
        data_dir = self._open(manager, "2")
        (index / "uuid-1" / "org-1" / "local_s.json").write_text(
            json.dumps({"sessionId": "local_s", "worktreeName": "wt-a"})
        )
        entry = self._worktree(tmp_path, "wt-a", "local_s")
        self._registry(stock, {"wt-a": entry}, originPins={"k": 1})
        made = data_dir / desktop_index.WORKTREE_REGISTRY
        with patch.object(desktop, "running_pids", return_value=[7]):
            manager.sync_session_index()
        assert json.loads(made.read_text()) == {"schemaVersion": 2, "worktrees": {"wt-a": entry}}
        assert b"\r" not in made.read_bytes()
        before = made.read_text()
        manager.sync_session_index()
        assert made.read_text() == before

    def test_an_open_windows_registry_is_left_alone(self, manager, index, stock, tmp_path):
        data_dir = self._open(manager, "2")
        mine = self._registry(stock, {"wt-a": self._worktree(tmp_path, "wt-a", "local_s")})
        theirs = self._registry(data_dir, {"wt-b": self._worktree(tmp_path, "wt-b", "local_t")})
        before = theirs.read_text()
        with patch.object(desktop, "running_pids", return_value=[7]):
            manager.sync_session_index()
        assert theirs.read_text() == before
        assert set(json.loads(mine.read_text())["worktrees"]) == {"wt-a", "wt-b"}
        manager.sync_session_index()
        assert set(json.loads(theirs.read_text())["worktrees"]) == {"wt-a", "wt-b"}

    def test_without_hard_links_no_note_or_registry_is_created(
        self, manager, index, stock, tmp_path
    ):
        data_dir = self._open(manager, "2")
        note = stock / desktop_index.SIDE_NOTES / "local_p" / "new.md"
        note.parent.mkdir(parents=True)
        note.write_text("new")
        self._registry(stock, {"wt-a": self._worktree(tmp_path, "wt-a", "local_s")})
        copy = data_dir / desktop_index.SIDE_NOTES / "local_p" / "new.md"
        made = data_dir / desktop_index.WORKTREE_REGISTRY
        with patch.object(desktop_index.os, "link", side_effect=OSError(1, "not permitted")), \
             patch.object(desktop_index, "replace_with_retry") as rename:
            assert manager.sync_session_index() == 0
        rename.assert_not_called()
        assert not copy.exists() and not made.exists()
        assert not list(copy.parent.glob("*.tmp")) and not list(data_dir.glob("*.tmp"))
        assert manager.sync_session_index() == 2
        assert copy.read_text() == "new" and made.exists()

    def test_a_new_registry_never_lands_on_one_made_meanwhile(
        self, manager, index, stock, tmp_path
    ):
        """The window can start, and write its registry, after the sync saw
        it closed and without one."""
        data_dir = self._open(manager, "2")
        self._registry(stock, {"wt-a": self._worktree(tmp_path, "wt-a", "local_s")})
        made = data_dir / desktop_index.WORKTREE_REGISTRY
        install = desktop_index._install

        def create_meanwhile(tmp, target, expected):
            if target == made:
                made.write_text("made by the app")
            return install(tmp, target, expected)

        with patch.object(desktop_index, "_install", side_effect=create_meanwhile):
            manager.sync_session_index()
        assert made.read_text() == "made by the app"
        assert not list(data_dir.glob("*.tmp"))

    def test_an_open_window_only_gains_the_notes_it_lacks(self, manager, index, stock):
        data_dir = self._open(manager, "2")
        notes = stock / desktop_index.SIDE_NOTES / "local_p"
        notes.mkdir(parents=True)
        (notes / "old.md").write_text("first")
        os.utime(notes / "old.md", ns=(1, 1_000_000_000))
        manager.sync_session_index()
        (notes / "old.md").write_text("second")
        os.utime(notes / "old.md", ns=(1, 2_000_000_000))
        (notes / "new.md").write_text("new")
        copies = data_dir / desktop_index.SIDE_NOTES / "local_p"
        with patch.object(desktop, "running_pids", return_value=[7]):
            manager.sync_session_index()
        assert (copies / "new.md").read_text() == "new"
        assert (copies / "old.md").read_text() == "first"
        manager.sync_session_index()
        assert (copies / "old.md").read_text() == "second"

    def test_a_note_that_cannot_be_copied_does_not_stop_the_rest(self, manager, index, stock):
        data_dir = self._open(manager, "2")
        notes = stock / desktop_index.SIDE_NOTES
        for session in ("local_p", "local_q"):
            (notes / session).mkdir(parents=True)
            (notes / session / "findings.md").write_text(session)
        copies = data_dir / desktop_index.SIDE_NOTES
        copies.mkdir()
        (copies / "local_p").write_text("in the way of the directory")
        manager.sync_session_index()
        assert (copies / "local_q" / "findings.md").read_text() == "local_q"
        assert (copies / "local_p").read_text() == "in the way of the directory"

    def test_side_session_notes_reach_every_window(self, manager, index, stock):
        data_dir = self._open(manager, "2")
        note = stock / desktop_index.SIDE_NOTES / "local_p" / "findings.md"
        note.parent.mkdir(parents=True)
        note.write_text("first")
        os.utime(note, ns=(1, 1_000_000_000))
        manager.sync_session_index()
        copy = data_dir / desktop_index.SIDE_NOTES / "local_p" / "findings.md"
        assert copy.read_text() == "first"
        copy.write_text("second")
        os.utime(copy, ns=(1, 2_000_000_000))
        manager.sync_session_index()
        assert note.read_text() == "second"

    def test_the_only_org_dir_stands_in_for_an_unknown_org(self, manager, index):
        manager.switcher._get_sequence_data()["accounts"]["2"]["organizationUuid"] = ""
        (index / "uuid-2" / "personal").mkdir(parents=True)
        self._open(manager, "2")
        assert (index / "uuid-2" / "personal" / "local_a.json").read_text() == "a"

    def test_sharing_off_unlinks_an_old_link_and_stops_syncing(self, manager, index):
        own = index / "uuid-2" / "org-2"
        own.parent.mkdir(parents=True)
        own.symlink_to(index / "uuid-1" / "org-1")
        set_setting(manager.switcher.backup_dir, "desktop.shareSessions", "false")
        self._open(manager, "2")
        assert not own.exists()
        assert manager.sync_session_index() == 0
        assert (index / "uuid-1" / "org-1" / "local_a.json").read_text() == "a"

    def _scratch_session(self, index, sid, origin, *, compact=True):
        record = {"sessionId": sid, "cwd": str(origin), "originCwd": str(origin)}
        text = json.dumps(record, separators=(",", ":")) if compact else json.dumps(record)
        path = index / "uuid-1" / "org-1" / f"{sid}.json"
        path.write_text(text)
        return path

    def test_every_window_files_a_scratch_session_under_its_own_no_folder(
        self, manager, stock, index
    ):
        real = stock / "scratch-workspaces" / "uuid-1" / "org-1" / "scratch-2026-11-11-7a0ddb"
        real.mkdir(parents=True)
        path = self._scratch_session(index, "local_s", real)
        data_dir = self._open(manager, "2")
        self._open(manager, "1")
        assert json.loads(path.read_text())["originCwd"] == str(real)
        copy = json.loads((index / "uuid-2" / "org-2" / "local_s.json").read_text())
        link = data_dir / "scratch-workspaces" / "uuid-1" / "org-1" / real.name
        assert copy["originCwd"] == str(link)
        assert copy["cwd"] == str(real)
        assert is_link(link) and link.resolve() == real.resolve()
        assert manager.sync_session_index() == 0

    def test_a_session_saved_in_another_window_keeps_this_windows_folder(
        self, manager, stock, index
    ):
        real = stock / "scratch-workspaces" / "uuid-1" / "org-1" / "scratch-2026-11-11-7a0ddb"
        real.mkdir(parents=True)
        path = self._scratch_session(index, "local_s", real)
        data_dir = self._open(manager, "2")
        two = index / "uuid-2" / "org-2" / "local_s.json"
        saved = json.loads(two.read_text())
        saved["lastActivityAt"] = 2
        two.write_text(json.dumps(saved, separators=(",", ":")))
        os.utime(two, ns=(1, path.stat().st_mtime_ns + 1_000_000_000))
        manager.sync_session_index()
        back = json.loads(path.read_text())
        assert back["lastActivityAt"] == 2 and back["originCwd"] == str(real)
        assert str(data_dir) in json.loads(two.read_text())["originCwd"]

    def test_sessions_it_cannot_claim_are_copied_byte_for_byte(self, manager, stock, index):
        base = stock / "scratch-workspaces" / "uuid-1" / "org-1"
        kept = base / "scratch-2026-11-12-683815"
        kept.mkdir(parents=True)
        pretty = self._scratch_session(index, "local_pretty", kept, compact=False)
        gone = self._scratch_session(index, "local_gone", base / "scratch-2026-11-14-121fdc")
        folder = self._scratch_session(index, "local_repo", stock.parent / "repo")
        before = {p.name: p.read_text() for p in (pretty, gone, folder)}
        self._open(manager, "2")
        two = index / "uuid-2" / "org-2"
        assert {n: (two / n).read_text() for n in before} == before
        assert {p.name: p.read_text() for p in (pretty, gone, folder)} == before

