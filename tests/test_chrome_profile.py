"""``cswap chrome`` first-open preparation: the new account's profile is a
copy of the stock Chrome's last-used profile minus its claude.ai cookies,
named after the account, with a window colour of its own; and
``chrome.followSwitch`` brings the account's browser forward after
``cswap switch``.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap import chrome, cli
from claude_swap.chrome import (
    CLAUDE_EXTENSION_STATE,
    check_cookie_jars,
    CLAUDE_URL,
    EXTENSION_URL,
    ChromeManager,
    brand_profile,
    clone_profile,
    drop_encrypted_pref_hashes,
    last_used_profile,
    profile_color,
    strip_claude_cookies,
    transplant_claude_cookies,
)
from claude_swap.exceptions import ConfigError, SessionError
from claude_swap.models import Platform
from claude_swap.settings import load_chrome_settings, set_setting
from claude_swap.switcher import ClaudeAccountSwitcher


def _plain(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def _cookie_db(path: Path, hosts: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE cookies (host_key TEXT, name TEXT, encrypted_value BLOB)"
    )
    conn.executemany(
        "INSERT INTO cookies VALUES (?, ?, ?)",
        [(h, f"c{i}", b"\x01") for i, h in enumerate(hosts)],
    )
    conn.commit()
    conn.close()


def _hosts(path: Path) -> list[str]:
    conn = sqlite3.connect(path)
    try:
        return sorted(r[0] for r in conn.execute("SELECT host_key FROM cookies"))
    finally:
        conn.close()


def _secure_prefs(profile: Path) -> dict:
    """Write a ``Secure Preferences`` shaped like Chrome's and return it:
    every guarded preference carries an HMAC and an encrypted hash."""
    ext = "a" * 32
    prefs = {
        "extensions": {"settings": {ext: {"path": f"{ext}/1.0_0"}}},
        "homepage": "https://example.com/",
        "protection": {
            "macs": {
                "extensions": {
                    "settings": {ext: "MAC1"},
                    "settings_encrypted_hash": {ext: "ENC1"},
                    "ui": {"developer_mode_encrypted_hash": "ENC2"},
                },
                "homepage": "MAC2",
                "homepage_encrypted_hash": "ENC3",
            },
            "super_mac": "MAC3",
            "super_encrypted_hash": "ENC4",
        },
    }
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "Secure Preferences").write_text(json.dumps(prefs))
    return prefs


@pytest.fixture
def stock(tmp_path):
    """A stock Chrome user-data-dir whose last-used profile is ``Profile 2``."""
    root = tmp_path / "stock"
    (root / "Local State").parent.mkdir(parents=True)
    (root / "Local State").write_text(json.dumps({"profile": {"last_used": "Profile 2"}}))
    prof = root / "Profile 2"
    _cookie_db(prof / "Network" / "Cookies", [
        "example.com", "claude.ai", ".claude.ai", "notclaude.ai", ".sub.claude.ai",
    ])
    (prof / "Network" / "Cookies-journal").write_text("scratch")
    (prof / "Preferences").write_text(json.dumps({"profile": {"name": "Person 1"}}))
    (prof / "Extensions" / chrome.CLAUDE_EXTENSION_ID / "1.0").mkdir(parents=True)
    (prof / "Extensions" / chrome.CLAUDE_EXTENSION_ID / "1.0" / "manifest.json").write_text("{}")
    (prof / "Cache" / "index").parent.mkdir(parents=True)
    (prof / "Cache" / "index").write_text("cache")
    (prof / "Sessions" / "Tabs_1").parent.mkdir(parents=True)
    (prof / "Sessions" / "Tabs_1").write_text("tabs")
    (prof / "Local Storage" / "leveldb").mkdir(parents=True)
    (prof / "Local Storage" / "leveldb" / "000003.log").write_text("data")
    (prof / "Local Storage" / "leveldb" / "LOCK").write_text("")
    (prof / "Bookmarks").write_text("{}")
    (prof / "SingletonLock").write_text("host-1")
    return root


@pytest.fixture
def switcher(temp_home, sample_sequence_data):
    sw = ClaudeAccountSwitcher()
    sw._setup_directories()
    sw._write_json(sw.sequence_file, sample_sequence_data)
    return sw


@pytest.fixture
def manager(switcher, tmp_path, stock):
    app = tmp_path / "Google Chrome.app"
    app.mkdir()
    m = ChromeManager(switcher)
    m.platform = Platform.MACOS
    m._app = app
    return m


class TestLastUsedProfile:
    def test_reads_local_state(self, stock):
        assert last_used_profile(stock) == "Profile 2"

    def test_default_without_local_state(self, tmp_path):
        assert last_used_profile(tmp_path) == "Default"

    def test_refuses_a_path_as_a_name(self, tmp_path):
        (tmp_path / "Local State").write_text(json.dumps({"profile": {"last_used": "../x"}}))
        assert last_used_profile(tmp_path) == "Default"


class TestClone:
    def test_copies_state_and_skips_caches_locks_and_tabs(self, stock, tmp_path):
        dest = tmp_path / "dest"
        report = clone_profile(stock / "Profile 2", dest)
        copied = sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file())
        assert copied == [
            "Bookmarks",
            f"Extensions/{chrome.CLAUDE_EXTENSION_ID}/1.0/manifest.json",
            "Local Storage/leveldb/000003.log",
            "Network/Cookies",
            "Network/Cookies-journal",  # the journal travels with its database
            "Preferences",
        ]
        assert report.files == 6 and report.skipped_unreadable == 0
        assert "example.com" in _hosts(dest / "Network" / "Cookies")

    def test_unreadable_cookie_jar_is_refused_before_copying(self, stock, tmp_path):
        dest = tmp_path / "dest"
        with patch("builtins.open", side_effect=PermissionError("Operation not permitted")):
            with pytest.raises(PermissionError):
                clone_profile(stock / "Profile 2", dest)
        assert not dest.exists()

    def test_unreadable_file_midway_is_counted_not_fatal(self, stock, tmp_path):
        dest = tmp_path / "dest"
        real = chrome.shutil.copy2

        def copy2(src, dst, **kw):
            if Path(src).name == "Bookmarks":
                raise PermissionError("nope")
            return real(src, dst, **kw)

        with patch.object(chrome.shutil, "copy2", side_effect=copy2):
            report = clone_profile(stock / "Profile 2", dest)
        assert report.skipped_unreadable == 1
        assert not (dest / "Bookmarks").exists()
        assert (dest / "Preferences").exists()


class TestStripCookies:
    def test_removes_claude_ai_and_subdomains_only(self, stock):
        db = stock / "Profile 2" / "Network" / "Cookies"
        assert strip_claude_cookies(stock / "Profile 2") == 3
        assert _hosts(db) == ["example.com", "notclaude.ai"]

    def test_legacy_location_too(self, tmp_path):
        _cookie_db(tmp_path / "Cookies", ["claude.ai", "a.com"])
        assert strip_claude_cookies(tmp_path) == 1
        assert _hosts(tmp_path / "Cookies") == ["a.com"]

    def test_no_jar_is_zero(self, tmp_path):
        assert strip_claude_cookies(tmp_path) == 0

    def test_unwritable_jar_raises_instead_of_keeping_the_login(self, tmp_path):
        (tmp_path / "Cookies").write_bytes(b"SQLite format 3\x00" + b"\x00" * 80)
        with pytest.raises(sqlite3.Error):
            strip_claude_cookies(tmp_path)


class TestCheckJars:
    def test_ok_and_missing_pass(self, tmp_path):
        check_cookie_jars(tmp_path)
        _cookie_db(tmp_path / "Cookies", ["a.com"])
        check_cookie_jars(tmp_path)

    def test_torn_copy_is_reported(self, tmp_path):
        _cookie_db(tmp_path / "Cookies", ["a.com"])
        with open(tmp_path / "Cookies", "r+b") as fh:
            fh.seek(0, 2)
            fh.truncate(fh.tell() // 2)  # half a database, as a mid-write copy could be
        with pytest.raises(sqlite3.Error, match="Cookies"):
            check_cookie_jars(tmp_path)


class TestDropEncryptedHashes:
    def test_removes_encrypted_hashes_and_keeps_the_macs(self, tmp_path):
        before = _secure_prefs(tmp_path)
        assert drop_encrypted_pref_hashes(tmp_path) == 4
        after = json.loads((tmp_path / "Secure Preferences").read_text())
        ext = "a" * 32
        assert after["protection"] == {
            "macs": {
                "extensions": {"settings": {ext: "MAC1"}, "ui": {}},
                "homepage": "MAC2",
            },
            "super_mac": "MAC3",
        }
        # the guarded values themselves are what the HMACs cover: untouched
        assert after["extensions"] == before["extensions"]
        assert after["homepage"] == before["homepage"]

    def test_only_looks_under_protection(self, tmp_path):
        (tmp_path / "Preferences").write_text(json.dumps({
            "site_encrypted_hash": "a user value", "protection": {"macs": {}},
        }))
        raw = (tmp_path / "Preferences").read_text()
        assert drop_encrypted_pref_hashes(tmp_path) == 0
        assert (tmp_path / "Preferences").read_text() == raw  # not rewritten

    def test_preferences_file_is_covered_too(self, tmp_path):
        (tmp_path / "Preferences").write_text(json.dumps({
            "protection": {"macs": {"homepage_encrypted_hash": "ENC"}},
        }))
        assert drop_encrypted_pref_hashes(tmp_path) == 1

    def test_missing_or_broken_files_are_left_alone(self, tmp_path):
        assert drop_encrypted_pref_hashes(tmp_path) == 0
        (tmp_path / "Secure Preferences").write_text("{not json")
        (tmp_path / "Preferences").write_text("[]")
        assert drop_encrypted_pref_hashes(tmp_path) == 0
        assert (tmp_path / "Secure Preferences").read_text() == "{not json"


class TestBrand:
    def test_names_and_colours_an_existing_preferences_file(self, tmp_path):
        (tmp_path / "Preferences").write_text(json.dumps({
            "profile": {"name": "Person 1", "other": 1}, "keep": True,
        }))
        brand_profile(tmp_path, "work", (66, 133, 244))
        prefs = json.loads((tmp_path / "Preferences").read_text())
        assert prefs["keep"] is True and prefs["profile"]["other"] == 1
        assert prefs["profile"]["name"] == "work"
        assert prefs["profile"]["using_default_name"] is False
        assert prefs["profile"]["exit_type"] == "Normal"
        # 0xFF4285F4 as a signed 32-bit int, the way Chrome writes SkColor
        assert prefs["browser"]["theme"]["user_color"] == -12417548
        assert prefs["browser"]["theme"]["color_variant"] == 3  # vibrant
        assert prefs["autogenerated_theme_color"] == -12417548

    def test_creates_preferences_in_an_empty_profile(self, tmp_path):
        brand_profile(tmp_path / "Default", "me@x.com", (0, 0, 0))
        prefs = json.loads((tmp_path / "Default" / "Preferences").read_text())
        assert prefs["profile"]["name"] == "me@x.com"

    def test_colour_follows_the_slot_and_wraps(self):
        assert profile_color("1") != profile_color("2")
        assert profile_color("1") == profile_color("9")
        assert profile_color("x") == profile_color("1")


class TestFirstOpen:
    def test_clones_strips_brands_and_skips_the_store(self, manager, stock, capsys):
        with patch.object(chrome, "stock_user_data_dir", return_value=stock), \
             patch.object(chrome, "stock_instance_running", return_value=False), \
             patch.object(chrome, "running_pids", return_value=[]), \
             patch.object(chrome, "launch") as launch:
            assert manager.open(["2"]) == 0
        data_dir = manager.data_dir("2", "account2@example.com")
        launch.assert_called_once_with(manager._app, data_dir, [CLAUDE_URL], Platform.MACOS)
        assert _hosts(data_dir / "Default" / "Network" / "Cookies") == [
            "example.com", "notclaude.ai",
        ]
        prefs = json.loads((data_dir / "Default" / "Preferences").read_text())
        assert prefs["profile"]["name"] == "account2@example.com"
        assert not (data_dir / "Local State").exists()  # macOS: key is in the Keychain
        out = _plain(capsys.readouterr().out)
        assert "copied 6 file(s) from Profile 2, dropped 3 claude.ai cookie(s)" in out
        assert "copy of your Chrome profile" in out and "side panel" in out

    def test_copy_drops_the_encrypted_hashes_the_stock_profile_keeps(self, manager, stock):
        _secure_prefs(stock / "Profile 2")
        with patch.object(chrome, "stock_user_data_dir", return_value=stock), \
             patch.object(chrome, "stock_instance_running", return_value=False), \
             patch.object(chrome, "running_pids", return_value=[]), \
             patch.object(chrome, "launch"):
            assert manager.open(["2"]) == 0
        default = manager.data_dir("2", "account2@example.com") / "Default"
        copied = (default / "Secure Preferences").read_text()
        assert "MAC1" in copied and "encrypted_hash" not in copied
        assert "encrypted_hash" in (stock / "Profile 2" / "Secure Preferences").read_text()

    def test_alias_names_the_profile(self, manager, stock, switcher):
        data = switcher._get_sequence_data()
        data["accounts"]["1"]["alias"] = "work"
        switcher._write_json(switcher.sequence_file, data)
        with patch.object(chrome, "stock_user_data_dir", return_value=stock), \
             patch.object(chrome, "stock_instance_running", return_value=False), \
             patch.object(chrome, "running_pids", return_value=[]), \
             patch.object(chrome, "launch"):
            manager.open(["1"])
        prefs = json.loads(
            (manager.data_dir("1", "account1@example.com") / "Default" / "Preferences").read_text()
        )
        assert prefs["profile"]["name"] == "work"

    def test_windows_also_copies_local_state(self, manager, stock):
        manager.platform = Platform.WINDOWS
        with patch.object(chrome, "stock_user_data_dir", return_value=stock), \
             patch.object(chrome, "stock_instance_running", return_value=False), \
             patch.object(chrome, "running_pids", return_value=[]), \
             patch.object(chrome, "launch"):
            manager.open(["2"])
        assert (manager.data_dir("2", "account2@example.com") / "Local State").is_file()

    def test_open_stock_browser_is_mentioned(self, manager, stock, capsys):
        with patch.object(chrome, "stock_user_data_dir", return_value=stock), \
             patch.object(chrome, "stock_instance_running", return_value=True), \
             patch.object(chrome, "running_pids", return_value=[]), \
             patch.object(chrome, "launch"):
            manager.open(["2"])
        assert "the stock Chrome is open" in _plain(capsys.readouterr().out)

    def test_unreadable_stock_profile_fails_the_account_with_the_fix(
        self, manager, stock, capsys
    ):
        with patch.object(chrome, "stock_user_data_dir", return_value=stock), \
             patch.object(chrome, "stock_instance_running", return_value=False), \
             patch.object(chrome, "running_pids", return_value=[]), \
             patch.object(chrome, "clone_profile", side_effect=PermissionError("denied")), \
             patch.object(chrome, "launch") as launch:
            assert manager.open(["2"]) == 1
        launch.assert_not_called()
        assert not manager.data_dir("2", "account2@example.com").exists()
        err = _plain(capsys.readouterr().err)
        assert "Full Disk Access" in err and "chrome.cloneStockProfile" in err

    def test_failed_copy_leaves_no_half_profile(self, manager, stock):
        with patch.object(chrome, "stock_user_data_dir", return_value=stock), \
             patch.object(chrome, "stock_instance_running", return_value=False), \
             patch.object(chrome, "running_pids", return_value=[]), \
             patch.object(chrome, "clone_profile", side_effect=OSError("disk full")), \
             patch.object(chrome, "launch") as launch:
            assert manager.open(["2"]) == 1
        launch.assert_not_called()
        assert not manager.data_dir("2", "account2@example.com").exists()

    def test_cloning_off_gives_a_branded_empty_profile_and_the_store(
        self, manager, stock, capsys
    ):
        set_setting(manager.switcher.backup_dir, "chrome.cloneStockProfile", "false")
        with patch.object(chrome, "stock_user_data_dir", return_value=stock), \
             patch.object(chrome, "running_pids", return_value=[]), \
             patch.object(chrome, "launch") as launch:
            assert manager.open(["2"]) == 0
        data_dir = manager.data_dir("2", "account2@example.com")
        launch.assert_called_once_with(
            manager._app, data_dir, [EXTENSION_URL, CLAUDE_URL], Platform.MACOS
        )
        assert not (data_dir / "Default" / "Network").exists()
        prefs = json.loads((data_dir / "Default" / "Preferences").read_text())
        assert prefs["profile"]["name"] == "account2@example.com"
        assert "fresh browser profile" in _plain(capsys.readouterr().out)

    def test_missing_stock_profile_falls_back_to_empty(self, manager, tmp_path, capsys):
        with patch.object(chrome, "stock_user_data_dir", return_value=tmp_path / "none"), \
             patch.object(chrome, "running_pids", return_value=[]), \
             patch.object(chrome, "launch") as launch:
            assert manager.open(["2"]) == 0
        assert launch.call_args.args[2] == [EXTENSION_URL, CLAUDE_URL]
        assert "no stock Chrome profile" in _plain(capsys.readouterr().out)

    def test_torn_cookie_jar_fails_the_account_and_names_the_fix(
        self, manager, stock, capsys
    ):
        with patch.object(chrome, "stock_user_data_dir", return_value=stock), \
             patch.object(chrome, "stock_instance_running", return_value=True), \
             patch.object(chrome, "running_pids", return_value=[]), \
             patch.object(chrome, "check_cookie_jars", side_effect=sqlite3.DatabaseError("torn")), \
             patch.object(chrome, "launch") as launch:
            assert manager.open(["2"]) == 1
        launch.assert_not_called()
        assert not manager.data_dir("2", "account2@example.com").exists()
        err = _plain(capsys.readouterr().err)
        assert "not usable (torn)" in err and "stock Chrome closed" in err

    def test_failed_cookie_strip_fails_the_account(self, manager, stock, capsys):
        with patch.object(chrome, "stock_user_data_dir", return_value=stock), \
             patch.object(chrome, "stock_instance_running", return_value=False), \
             patch.object(chrome, "running_pids", return_value=[]), \
             patch.object(chrome, "strip_claude_cookies", side_effect=sqlite3.OperationalError("locked")), \
             patch.object(chrome, "launch") as launch:
            assert manager.open(["2"]) == 1
        launch.assert_not_called()
        assert not manager.data_dir("2", "account2@example.com").exists()

    def test_second_open_does_not_clone_again(self, manager, stock):
        data_dir = manager.data_dir("2", "account2@example.com")
        (data_dir / "Default").mkdir(parents=True)
        with patch.object(chrome, "stock_user_data_dir", return_value=stock), \
             patch.object(chrome, "running_pids", return_value=[]), \
             patch.object(chrome, "clone_profile") as clone, \
             patch.object(chrome, "launch"):
            manager.open(["2"])
        clone.assert_not_called()


class TestTransplant:
    def test_moves_claude_rows_only(self, tmp_path):
        _cookie_db(tmp_path / "acct" / "Cookies", ["claude.ai", ".claude.ai", "mine.com"])
        _cookie_db(tmp_path / "fresh" / "Cookies", ["example.com"])
        assert transplant_claude_cookies(tmp_path / "acct", tmp_path / "fresh") == 2
        assert _hosts(tmp_path / "fresh" / "Cookies") == [".claude.ai", "claude.ai", "example.com"]

    def test_schema_mismatch_refuses_rather_than_dropping_the_login(self, tmp_path):
        _cookie_db(tmp_path / "acct" / "Cookies", ["claude.ai"])
        (tmp_path / "fresh").mkdir()
        conn = sqlite3.connect(tmp_path / "fresh" / "Cookies")
        conn.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT, extra INT)")
        conn.commit(); conn.close()
        with pytest.raises(ConfigError, match="different layout.*retry --sync"):
            transplant_claude_cookies(tmp_path / "acct", tmp_path / "fresh")

    def test_missing_jar_is_zero(self, tmp_path):
        assert transplant_claude_cookies(tmp_path / "a", tmp_path / "b") == 0


class TestSync:
    @pytest.fixture
    def opened(self, manager, stock):
        """Account 2 opened once (cloned), then lived a little: its own
        claude.ai login, extension state, a bookmark change."""
        with patch.object(chrome, "stock_user_data_dir", return_value=stock), \
             patch.object(chrome, "stock_instance_running", return_value=False), \
             patch.object(chrome, "running_pids", return_value=[]), \
             patch.object(chrome, "launch"):
            manager.open(["2"])
        default = manager.data_dir("2", "account2@example.com") / "Default"
        conn = sqlite3.connect(default / "Network" / "Cookies")
        conn.execute("INSERT INTO cookies VALUES ('claude.ai', 'sessionKey', X'02')")
        conn.commit(); conn.close()
        (default / CLAUDE_EXTENSION_STATE).mkdir(parents=True)
        (default / CLAUDE_EXTENSION_STATE / "000001.log").write_text("account-2 state")
        (default / "Bookmarks").write_text("changed in the account profile")
        # meanwhile the stock profile gained a site and a new extension
        stock_default = stock / "Profile 2"
        conn = sqlite3.connect(stock_default / "Network" / "Cookies")
        conn.execute("INSERT INTO cookies VALUES ('newsite.com', 'x', X'01')")
        conn.commit(); conn.close()
        (stock_default / "Extensions" / "newext" / "1.0").mkdir(parents=True)
        (stock_default / "Extensions" / "newext" / "1.0" / "manifest.json").write_text("{}")
        (stock_default / CLAUDE_EXTENSION_STATE).mkdir(parents=True)
        (stock_default / CLAUDE_EXTENSION_STATE / "000001.log").write_text("account-1 state")
        return default

    def test_stock_wins_except_login_and_extension_state(self, manager, stock, opened, capsys):
        with patch.object(chrome, "stock_user_data_dir", return_value=stock), \
             patch.object(chrome, "stock_instance_running", return_value=False), \
             patch.object(chrome, "running_pids", return_value=[]):
            assert manager.sync(["2"]) == 0
        jar = opened / "Network" / "Cookies"
        conn = sqlite3.connect(jar)
        rows = sorted(conn.execute("SELECT host_key, name FROM cookies"))
        conn.close()
        assert ("newsite.com", "x") in rows                # from the stock profile
        assert ("claude.ai", "sessionKey") in rows         # the account's own login
        assert not any(h in ("claude.ai", ".claude.ai") and n != "sessionKey" for h, n in rows)
        assert (opened / "Extensions" / "newext").is_dir()  # new stock extension
        assert (opened / CLAUDE_EXTENSION_STATE / "000001.log").read_text() == "account-2 state"
        assert (opened / "Bookmarks").read_text() == "{}"   # the profile's own change is gone
        prefs = json.loads((opened / "Preferences").read_text())
        assert prefs["profile"]["name"] == "account2@example.com"
        leftovers = [d.name for d in opened.parent.iterdir() if d.name != "Default"]
        assert leftovers == []
        out = _plain(capsys.readouterr().out)
        assert "2. account2@example.com synced (1 claude.ai cookie(s) and the extension state kept)" in out

    def test_resynced_copy_drops_the_encrypted_hashes(self, manager, stock, opened):
        _secure_prefs(stock / "Profile 2")
        with patch.object(chrome, "stock_user_data_dir", return_value=stock), \
             patch.object(chrome, "stock_instance_running", return_value=False), \
             patch.object(chrome, "running_pids", return_value=[]):
            assert manager.sync(["2"]) == 0
        copied = (opened / "Secure Preferences").read_text()
        assert "MAC1" in copied and "encrypted_hash" not in copied

    def test_refuses_while_the_browser_is_open(self, manager, stock, opened, capsys):
        with patch.object(chrome, "stock_user_data_dir", return_value=stock), \
             patch.object(chrome, "running_pids", return_value=[5]), \
             patch.object(chrome, "clone_profile") as clone:
            assert manager.sync(["2"]) == 1
        clone.assert_not_called()
        assert (opened / "Bookmarks").read_text() == "changed in the account profile"
        assert "browser open (PID 5)" in _plain(capsys.readouterr().err)

    def test_never_opened_is_a_note_not_a_failure(self, manager, stock, capsys):
        with patch.object(chrome, "stock_user_data_dir", return_value=stock), \
             patch.object(chrome, "running_pids", return_value=[]):
            assert manager.sync([], all_accounts=True) == 0
        out = _plain(capsys.readouterr().out)
        assert "1. account1@example.com never opened" in out

    def test_failed_copy_keeps_the_old_profile(self, manager, stock, opened, capsys):
        with patch.object(chrome, "stock_user_data_dir", return_value=stock), \
             patch.object(chrome, "stock_instance_running", return_value=False), \
             patch.object(chrome, "running_pids", return_value=[]), \
             patch.object(chrome, "clone_profile", side_effect=OSError("disk full")):
            assert manager.sync(["2"]) == 1
        assert (opened / "Bookmarks").read_text() == "changed in the account profile"
        assert [d.name for d in opened.parent.iterdir()] == ["Default"]
        assert "disk full" in _plain(capsys.readouterr().err)

    def test_transplant_failure_keeps_the_old_profile(self, manager, stock, opened, capsys):
        with patch.object(chrome, "stock_user_data_dir", return_value=stock), \
             patch.object(chrome, "stock_instance_running", return_value=False), \
             patch.object(chrome, "running_pids", return_value=[]), \
             patch.object(chrome, "transplant_claude_cookies", side_effect=sqlite3.OperationalError("locked")):
            assert manager.sync(["2"]) == 1
        assert (opened / "Bookmarks").read_text() == "changed in the account profile"
        assert [d.name for d in opened.parent.iterdir()] == ["Default"]
        assert "could not carry this account's claude.ai cookies over (locked)" in _plain(
            capsys.readouterr().err
        )

    def test_missing_stock_profile_is_an_error(self, manager, tmp_path, capsys):
        with patch.object(chrome, "stock_user_data_dir", return_value=tmp_path / "none"):
            assert manager.sync(["2"]) == 1
        assert "no stock Chrome profile" in _plain(capsys.readouterr().err)

    def test_cli_routes_sync(self, temp_home, capsys):
        with patch("claude_swap.cli.ClaudeAccountSwitcher"), \
             patch("claude_swap.cli._guard_root"), \
             patch("claude_swap.chrome.ChromeManager") as cls:
            cls.return_value.sync.return_value = 0
            cli._chrome_command(["--sync", "2"])
        cls.return_value.sync.assert_called_once_with(["2"], False)
        with pytest.raises(SystemExit) as exc:
            cli._chrome_command(["--sync"])
        assert exc.value.code == 2 and "--sync needs an account" in capsys.readouterr().err
        with pytest.raises(SystemExit):
            cli._chrome_command(["--sync", "--quit", "2"])


class TestFollowSwitch:
    def test_off_by_default(self, manager):
        manager.data_dir("2", "account2@example.com").mkdir(parents=True)
        with patch.object(chrome, "launch") as launch:
            manager.follow_switch("2", "account2@example.com")
        launch.assert_not_called()

    def test_on_brings_an_existing_profile_forward(self, manager, capsys):
        set_setting(manager.switcher.backup_dir, "chrome.followSwitch", "true")
        data_dir = manager.data_dir("2", "account2@example.com")
        data_dir.mkdir(parents=True)
        with patch.object(chrome, "launch") as launch:
            manager.follow_switch("2", "account2@example.com")
        launch.assert_called_once_with(manager._app, data_dir, [CLAUDE_URL], Platform.MACOS)
        assert "brought forward" in _plain(capsys.readouterr().out)

    def test_on_never_creates_a_profile(self, manager):
        set_setting(manager.switcher.backup_dir, "chrome.followSwitch", "true")
        with patch.object(chrome, "launch") as launch:
            manager.follow_switch("2", "account2@example.com")
        launch.assert_not_called()

    def test_launch_failure_is_a_note_not_an_error(self, manager, capsys):
        set_setting(manager.switcher.backup_dir, "chrome.followSwitch", "true")
        manager.data_dir("2", "account2@example.com").mkdir(parents=True)
        with patch.object(chrome, "launch", side_effect=SessionError("could not open")):
            manager.follow_switch("2", "account2@example.com")
        assert "chrome.followSwitch: could not open" in _plain(capsys.readouterr().out)

    def test_cli_hook_only_after_a_real_switch(self, temp_home):
        with patch("claude_swap.chrome.ChromeManager") as cls:
            cli._follow_switch(object(), {"switched": False, "to": {"number": 2, "email": "b"}})
            cls.return_value.follow_switch.assert_not_called()
            cli._follow_switch(object(), {"switched": True, "to": {"number": 2, "email": "b"}})
            cls.return_value.follow_switch.assert_called_once_with("2", "b")

    def test_cli_hook_swallows_errors(self, temp_home, capsys):
        with patch("claude_swap.chrome.ChromeManager", side_effect=ConfigError("no chrome")):
            cli._follow_switch(object(), {"switched": True, "to": {"number": 1, "email": "a"}})
        assert "chrome.followSwitch: no chrome" in _plain(capsys.readouterr().out)

    def test_hook_runs_after_the_dispatch_chain_only_for_switches(self, temp_home):
        """A ``--status`` payload must not reach the hook, and the hook must
        not sit inside the elif chain where it would swallow later branches."""
        with patch("claude_swap.cli.ClaudeAccountSwitcher") as sw, \
             patch("claude_swap.cli._guard_root"), \
             patch("claude_swap.cli._follow_switch") as hook, \
             patch("claude_swap.update_check.check_for_update", return_value=None), \
             patch("sys.argv", ["claude-swap", "--status"]):
            sw.return_value.status.return_value = {"switched": True, "to": {"number": 2, "email": "b"}}
            cli.main()
        sw.return_value.status.assert_called_once()
        hook.assert_not_called()

    def test_switch_to_runs_the_hook(self, temp_home):
        with patch("claude_swap.cli.ClaudeAccountSwitcher") as sw, \
             patch("claude_swap.cli._guard_root"), \
             patch("claude_swap.cli._follow_switch") as hook, \
             patch("claude_swap.update_check.check_for_update", return_value=None), \
             patch("sys.argv", ["claude-swap", "switch", "2"]):
            sw.return_value.switch_to.return_value = {"switched": True, "to": {"number": 2, "email": "b"}}
            cli.main()
        hook.assert_called_once()


class TestSettings:
    def test_defaults(self, tmp_path):
        s = load_chrome_settings(tmp_path)
        assert s.clone_stock_profile is True and s.follow_switch is False

    def test_round_trip(self, tmp_path):
        set_setting(tmp_path, "chrome.cloneStockProfile", "false")
        set_setting(tmp_path, "chrome.followSwitch", "true")
        s = load_chrome_settings(tmp_path)
        assert s.clone_stock_profile is False and s.follow_switch is True

    def test_wrong_type_falls_back(self, tmp_path):
        from claude_swap.settings import settings_path

        settings_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
        settings_path(tmp_path).write_text(
            '{"schemaVersion": 1, "chrome": {"cloneStockProfile": "yes", "followSwitch": 1}}'
        )
        s = load_chrome_settings(tmp_path)
        assert s.clone_stock_profile is True and s.follow_switch is False
