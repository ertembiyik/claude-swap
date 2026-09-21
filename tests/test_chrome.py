"""``cswap chrome``: Chrome with Claude in Chrome, one profile per stored account.

The extension works as whoever is signed in to claude.ai in the browser,
a cookie that is a different credential from the one cswap stores for
Claude Code. Chrome honors ``--user-data-dir``, so each account gets a
permanent browser profile under ``<backup>/chrome/`` with its own login
and its own copy of the extension. Chrome's process singleton hands a
second launch on the same profile to the running browser, which is how an
open account is brought forward. Nothing copies a login: the user installs
the extension and signs in once per profile.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath
from unittest.mock import MagicMock, patch

import pytest

from claude_swap import chrome, cli
from claude_swap.chrome import (
    CLAUDE_URL,
    EXTENSION_URL,
    ChromeManager,
    chrome_dir_for,
    find_app,
)
from claude_swap.exceptions import ConfigError, SessionError
from claude_swap.models import Platform
from claude_swap.settings import (
    load_chrome_settings,
    set_setting,
    settings_path,
    unset_setting,
)
from claude_swap.switcher import ClaudeAccountSwitcher


def _plain(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


@pytest.fixture
def switcher(temp_home, sample_sequence_data):
    sw = ClaudeAccountSwitcher()
    sw._setup_directories()
    sw._write_json(sw.sequence_file, sample_sequence_data)
    return sw


@pytest.fixture
def app(tmp_path):
    bundle = tmp_path / "Google Chrome.app"
    bundle.mkdir()
    return bundle


@pytest.fixture
def manager(switcher, app):
    """A manager on macOS with the browser found and nothing open unless a
    test says so."""
    m = ChromeManager(switcher)
    m.platform = Platform.MACOS
    m._app = app
    return m


class TestLayout:
    def test_profile_sits_beside_the_session_profiles(self, tmp_path):
        d = chrome_dir_for(tmp_path, "2", "user@x.com")
        assert d == tmp_path / "chrome" / "2-user_x.com"

    def test_windows_forbidden_chars_are_replaced(self, tmp_path):
        d = chrome_dir_for(tmp_path, "1", 'a<b>:"|?*@x.com')
        assert not set('<>:"|?*') & set(d.name)


class TestFindApp:
    def test_setting_wins_over_the_stock_location(self, tmp_path):
        custom = tmp_path / "Brave Browser.app"
        custom.mkdir()
        assert find_app(str(custom), Platform.MACOS) == custom

    def test_setting_that_points_nowhere_names_the_fix(self, tmp_path):
        with pytest.raises(ConfigError, match="chrome.appPath points at .*unset"):
            find_app(str(tmp_path / "missing.app"), Platform.MACOS)

    def test_stock_location_is_found(self, tmp_path):
        stock = tmp_path / "Applications" / "Google Chrome.app"
        stock.mkdir(parents=True)
        with patch.object(chrome, "default_app_candidates", return_value=[stock]):
            assert find_app(None, Platform.MACOS) == stock

    def test_missing_install_says_where_it_looked_and_allows_other_browsers(
        self, tmp_path
    ):
        with patch.object(
            chrome, "default_app_candidates", return_value=[tmp_path / "nope.app"]
        ):
            with pytest.raises(ConfigError, match="not found .*nope.app.*Brave"):
                find_app(None, Platform.MACOS)

    def test_linux_looks_on_path(self, tmp_path):
        exe = tmp_path / "google-chrome"
        exe.write_text("")
        with patch.object(chrome.shutil, "which", side_effect=lambda n: (
            str(exe) if n == "google-chrome" else None
        )):
            assert find_app(None, Platform.LINUX) == exe

    def test_linux_without_chrome_names_the_binaries(self):
        with patch.object(chrome.shutil, "which", return_value=None):
            with pytest.raises(ConfigError, match="google-chrome.*chromium.*on PATH"):
                find_app(None, Platform.LINUX)

    def test_windows_candidates_follow_the_install_roots(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PROGRAMFILES", str(tmp_path / "pf"))
        monkeypatch.setenv("PROGRAMFILES(X86)", str(tmp_path / "pf86"))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
        tail = Path("Google") / "Chrome" / "Application" / "chrome.exe"
        assert chrome.default_app_candidates(Platform.WINDOWS) == [
            tmp_path / "pf" / tail, tmp_path / "pf86" / tail, tmp_path / "local" / tail,
        ]


class TestLaunch:
    def test_macos_hands_the_profile_and_urls_to_open(self, tmp_path):
        """``open -n`` so LaunchServices, not this terminal, owns the browser;
        ``--args`` carries the profile dir, the first-run flags and the URLs
        through to Chrome."""
        data_dir = tmp_path / "2-x"
        # PurePosixPath so the macOS path keeps its slashes on a Windows host.
        with patch.object(chrome.subprocess, "run") as run:
            run.return_value = MagicMock(returncode=0)
            chrome.launch(
                PurePosixPath("/Applications/Google Chrome.app"), data_dir,
                [CLAUDE_URL], Platform.MACOS,
            )
        assert run.call_args.args[0] == [
            "open", "-n", "-a", "/Applications/Google Chrome.app", "--args",
            f"--user-data-dir={data_dir}",
            "--no-first-run", "--no-default-browser-check", CLAUDE_URL,
        ]

    def test_macos_open_failure_is_an_error(self, tmp_path):
        with patch.object(chrome.subprocess, "run") as run:
            run.return_value = MagicMock(returncode=1, stderr="Unable to find", stdout="")
            with pytest.raises(SessionError, match="could not open .*Unable to find"):
                chrome.launch(Path("/x/Chrome.app"), tmp_path, [], Platform.MACOS)

    def test_macos_binary_path_is_started_directly(self, tmp_path):
        """``chrome.appPath`` may name the executable inside a bundle, or a
        bare Chromium build; ``open -a`` only takes bundles."""
        exe = tmp_path / "Chromium"
        with patch.object(chrome.subprocess, "Popen") as popen:
            chrome.launch(exe, tmp_path / "p", [CLAUDE_URL], Platform.MACOS)
        assert popen.call_args.args[0][0] == str(exe)

    def test_other_platforms_start_the_binary_detached(self, tmp_path):
        exe = tmp_path / "google-chrome"
        with patch.object(chrome.subprocess, "Popen") as popen:
            chrome.launch(exe, tmp_path / "p", [CLAUDE_URL], Platform.LINUX)
        args, kwargs = popen.call_args
        assert args[0] == [
            str(exe), f"--user-data-dir={tmp_path / 'p'}",
            "--no-first-run", "--no-default-browser-check", CLAUDE_URL,
        ]
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["stdout"] is subprocess.DEVNULL
        if sys.platform != "win32":
            assert kwargs["start_new_session"] is True

    def test_popen_failure_is_an_error(self, tmp_path):
        with patch.object(chrome.subprocess, "Popen", side_effect=OSError("denied")):
            with pytest.raises(SessionError, match="could not start .*denied"):
                chrome.launch(tmp_path / "chrome", tmp_path / "p", [], Platform.LINUX)


class TestManager:
    def test_first_open_creates_a_private_profile_and_shows_the_store(
        self, manager, app, capsys
    ):
        with patch.object(chrome, "running_pids", return_value=[]), \
             patch.object(chrome, "launch") as launch:
            assert manager.open(["2"]) == 0
        data_dir = manager.data_dir("2", "account2@example.com")
        launch.assert_called_once_with(
            app, data_dir, [EXTENSION_URL, CLAUDE_URL], Platform.MACOS
        )
        assert data_dir.is_dir()
        if sys.platform != "win32":
            assert data_dir.stat().st_mode & 0o777 == 0o700
        out = _plain(capsys.readouterr().out)
        assert "2. account2@example.com" in out
        assert "install Claude in Chrome" in out and "sign in" in out

    def test_second_open_skips_the_store_and_the_setup_hint(self, manager, app, capsys):
        data_dir = manager.data_dir("1", "account1@example.com")
        data_dir.mkdir(parents=True)
        with patch.object(chrome, "running_pids", return_value=[]), \
             patch.object(chrome, "launch") as launch:
            assert manager.open(["account1@example.com"]) == 0
        launch.assert_called_once_with(app, data_dir, [CLAUDE_URL], Platform.MACOS)
        out = _plain(capsys.readouterr().out)
        assert "opening" in out and "sign in" not in out

    def test_open_browser_is_brought_forward_through_the_singleton(
        self, manager, app, capsys
    ):
        """Chrome hands a second launch on the same profile to the running
        browser, so the same launch is the activation."""
        data_dir = manager.data_dir("1", "account1@example.com")
        data_dir.mkdir(parents=True)
        with patch.object(chrome, "running_pids", return_value=[9]), \
             patch.object(chrome, "launch") as launch:
            assert manager.open(["1"]) == 0
        launch.assert_called_once_with(app, data_dir, [CLAUDE_URL], Platform.MACOS)
        assert "already open" in _plain(capsys.readouterr().out)

    def test_all_opens_every_account_once(self, manager):
        with patch.object(chrome, "running_pids", return_value=[]), \
             patch.object(chrome, "launch") as launch:
            assert manager.open([], all_accounts=True) == 0
        dirs = [c.args[1].name for c in launch.call_args_list]
        assert dirs == ["1-account1_example.com", "2-account2_example.com"]

    def test_unknown_account_fails_without_blocking_the_rest(self, manager, capsys):
        with patch.object(chrome, "running_pids", return_value=[]), \
             patch.object(chrome, "launch") as launch:
            assert manager.open(["nobody@example.com", "2"]) == 1
        assert launch.call_count == 1
        assert "nobody@example.com: account not found" in _plain(
            capsys.readouterr().err
        )

    def test_launch_failure_is_reported_per_account(self, manager, capsys):
        with patch.object(chrome, "running_pids", return_value=[]), \
             patch.object(chrome, "launch", side_effect=SessionError("could not open")):
            assert manager.open(["1"]) == 1
        assert "1. account1@example.com: could not open" in _plain(
            capsys.readouterr().err
        )

    def test_app_is_resolved_from_settings(self, switcher, tmp_path):
        custom = tmp_path / "Microsoft Edge.app"
        custom.mkdir()
        set_setting(switcher.backup_dir, "chrome.appPath", str(custom))
        m = ChromeManager(switcher)
        m.platform = Platform.MACOS
        assert m.app() == custom

    def test_missing_browser_is_a_config_error_before_any_launch(self, switcher):
        m = ChromeManager(switcher)
        m.platform = Platform.LINUX
        with patch.object(chrome.shutil, "which", return_value=None), \
             patch.object(chrome, "launch") as launch:
            with pytest.raises(ConfigError):
                m.open(["1"])
        launch.assert_not_called()

    def test_quit_reports_closed_and_not_open(self, manager, capsys):
        with patch.object(chrome, "quit_instance", side_effect=[True, False]):
            assert manager.quit(["1", "2"]) == 0
        out = _plain(capsys.readouterr().out)
        assert "1. account1@example.com closed" in out
        assert "2. account2@example.com not open" in out

    def test_quit_all_also_closes_a_profile_without_a_slot(self, manager, capsys):
        """``purge`` refuses on any open profile dir and says to run
        ``--quit --all``, so that must reach a profile whose account is gone."""
        orphan = manager.switcher.backup_dir / "chrome" / "9-gone_example.com"
        orphan.mkdir(parents=True)
        with patch.object(
            chrome, "running_pids",
            side_effect=lambda d, p=None, **_: [77] if d.name.startswith("9-") else [],
        ), patch.object(chrome, "quit_instance", return_value=True) as quit:
            assert manager.quit([], all_accounts=True) == 0
        assert [c.args[0].name for c in quit.call_args_list] == [
            "1-account1_example.com", "2-account2_example.com", "9-gone_example.com",
        ]
        assert "9-gone_example.com closed (no account slot)" in _plain(
            capsys.readouterr().out
        )

    def test_show_lists_open_closed_and_never_opened(self, manager, capsys):
        manager.data_dir("2", "account2@example.com").mkdir(parents=True)
        with patch.object(
            chrome, "running_pids",
            side_effect=lambda d, p=None, **_: [31] if d.name.startswith("1-") else [],
        ):
            manager.show()
        out = _plain(capsys.readouterr().out)
        assert "Chrome profiles:" in out
        assert re.search(r"1\. account1@example.com\s+open\s+PID 31", out)
        assert re.search(r"2\. account2@example.com\s+closed", out)

    def test_show_with_no_accounts(self, temp_home, capsys):
        sw = ClaudeAccountSwitcher()
        sw._setup_directories()
        ChromeManager(sw).show()
        assert "No accounts stored yet" in _plain(capsys.readouterr().out)


class TestLifecycle:
    def test_remove_refuses_while_the_browser_is_open(self, switcher):
        chrome_dir_for(switcher.backup_dir, "2", "account2@example.com").mkdir(parents=True)
        with patch.object(chrome, "running_pids", return_value=[12]), \
             patch("claude_swap.app_profiles.running_pids", return_value=[]), \
             patch.object(switcher, "_ensure_no_live_session"), \
             patch.object(switcher, "_delete_account_credentials") as creds:
            with pytest.raises(SessionError, match="Chrome is open .*--quit 2"):
                switcher._delete_account_files("2", "account2@example.com")
        creds.assert_not_called()

    def test_remove_checks_strictly_before_deleting(self, switcher):
        chrome_dir_for(switcher.backup_dir, "2", "account2@example.com").mkdir(parents=True)
        with patch.object(chrome, "running_pids", return_value=[]) as pids, \
             patch("claude_swap.app_profiles.running_pids", return_value=[]), \
             patch.object(switcher, "_ensure_no_live_session"), \
             patch.object(switcher, "_delete_account_credentials"):
            switcher._delete_account_files("2", "account2@example.com")
        assert pids.call_args.kwargs["strict"] is True

    def test_remove_keeps_the_account_when_the_profile_will_not_go(self, switcher):
        profile = chrome_dir_for(switcher.backup_dir, "2", "account2@example.com")
        profile.mkdir(parents=True)
        with patch.object(chrome, "running_pids", return_value=[]), \
             patch("claude_swap.app_profiles.running_pids", return_value=[]), \
             patch.object(chrome.shutil, "rmtree", side_effect=OSError("busy")), \
             patch.object(switcher, "_ensure_no_live_session"), \
             patch.object(switcher, "_delete_account_credentials") as creds:
            with pytest.raises(SessionError, match="Could not remove the Chrome .*busy"):
                switcher._delete_account_files("2", "account2@example.com")
        creds.assert_not_called()

    def test_remove_takes_the_chrome_profile_with_the_account(self, switcher):
        profile = chrome_dir_for(switcher.backup_dir, "2", "account2@example.com")
        (profile / "Default").mkdir(parents=True)
        (profile / "Default" / "Cookies").write_text("session")
        with patch.object(chrome, "running_pids", return_value=[]), \
             patch("claude_swap.app_profiles.running_pids", return_value=[]), \
             patch.object(switcher, "_ensure_no_live_session"), \
             patch.object(switcher, "_delete_account_credentials"):
            switcher._delete_account_files("2", "account2@example.com")
        assert not profile.exists()

    def test_move_takes_the_profile_and_the_new_slots_colour(self, switcher):
        profile = chrome_dir_for(switcher.backup_dir, "2", "account2@example.com")
        (profile / "Default").mkdir(parents=True)
        (profile / "Default" / "Cookies").write_text("login of account two")
        chrome.brand_profile(profile / "Default", "work", chrome.profile_color("2"))
        with patch.object(chrome, "running_pids", return_value=[]):
            switcher.move_account("2", "5")
        moved = chrome_dir_for(switcher.backup_dir, "5", "account2@example.com")
        assert (moved / "Default" / "Cookies").read_text() == "login of account two"
        assert not profile.exists()
        prefs = json.loads((moved / "Default" / "Preferences").read_text())
        assert prefs["profile"]["name"] == "work"
        assert prefs["browser"]["theme"]["user_color"] == chrome._skcolor(
            chrome.profile_color("5")
        )

    def test_swap_trades_the_profiles(self, switcher):
        one = chrome_dir_for(switcher.backup_dir, "1", "account1@example.com")
        two = chrome_dir_for(switcher.backup_dir, "2", "account2@example.com")
        for profile, login in ((one, "one"), (two, "two")):
            (profile / "Default").mkdir(parents=True)
            (profile / "Default" / "Cookies").write_text(login)
        with patch.object(chrome, "running_pids", return_value=[]):
            switcher.swap_accounts("1", "2")
        root = switcher.backup_dir
        assert (
            chrome_dir_for(root, "2", "account1@example.com") / "Default" / "Cookies"
        ).read_text() == "one"
        assert (
            chrome_dir_for(root, "1", "account2@example.com") / "Default" / "Cookies"
        ).read_text() == "two"
        assert not one.exists() and not two.exists()

    def test_move_refuses_while_the_browser_is_open(self, switcher):
        profile = chrome_dir_for(switcher.backup_dir, "2", "account2@example.com")
        profile.mkdir(parents=True)
        with patch.object(chrome, "running_pids", return_value=[12]):
            with pytest.raises(SessionError, match="Chrome is open .*--move-account"):
                switcher.move_account("2", "5")
        assert profile.exists()
        assert "2" in switcher._get_sequence_data()["accounts"]

    def test_swap_refuses_while_either_browser_is_open(self, switcher):
        profile = chrome_dir_for(switcher.backup_dir, "2", "account2@example.com")
        profile.mkdir(parents=True)
        with patch.object(chrome, "running_pids", return_value=[12]):
            with pytest.raises(SessionError, match="Chrome is open .*--swap-accounts"):
                switcher.swap_accounts("1", "2")
        assert profile.exists()
        data = switcher._get_sequence_data()
        assert data["accounts"]["2"]["email"] == "account2@example.com"

    def test_a_chrome_profile_that_will_not_move_fails_the_move(self, switcher):
        """The login in the profile cannot be rebuilt, so the move fails as a
        whole instead of leaving the profile under the old number."""
        email = "account2@example.com"
        chrome_profile = chrome_dir_for(switcher.backup_dir, "2", email)
        chrome_profile.mkdir(parents=True)
        chrome_dir_for(switcher.backup_dir, "5", email).mkdir(parents=True)  # taken
        with patch.object(chrome, "running_pids", return_value=[]):
            with pytest.raises(SessionError, match="Could not move the Chrome profile"):
                switcher.move_account("2", "5")
        assert chrome_profile.is_dir()
        assert "2" in switcher._get_sequence_data()["accounts"]

    def test_a_failed_swap_puts_both_profiles_and_their_colours_back(self, switcher):
        one = chrome_dir_for(switcher.backup_dir, "1", "account1@example.com")
        two = chrome_dir_for(switcher.backup_dir, "2", "account2@example.com")
        for number, profile in (("1", one), ("2", two)):
            chrome.brand_profile(profile / "Default", None, chrome.profile_color(number))
        with patch.object(chrome, "running_pids", return_value=[]), \
             patch.object(switcher, "_write_json", side_effect=OSError("disk full")):
            with pytest.raises(OSError, match="disk full"):
                switcher.swap_accounts("1", "2")
        assert sorted(p.name for p in one.parent.iterdir()) == [one.name, two.name]
        for number, profile in (("1", one), ("2", two)):
            prefs = json.loads((profile / "Default" / "Preferences").read_text())
            assert prefs["browser"]["theme"]["user_color"] == chrome._skcolor(
                chrome.profile_color(number)
            )

    def test_purge_refuses_while_a_browser_is_open(self, switcher):
        profile = chrome_dir_for(switcher.backup_dir, "1", "account1@example.com")
        profile.mkdir(parents=True)
        with patch.object(chrome, "running_pids", return_value=[8]), \
             patch("claude_swap.app_profiles.running_pids", return_value=[]), \
             patch("builtins.input") as ask:
            with pytest.raises(SessionError, match="Chrome open .*--quit --all"):
                switcher.purge()
        ask.assert_not_called()

    def test_purge_lists_and_removes_chrome_profiles(self, switcher, capsys):
        profile = chrome_dir_for(switcher.backup_dir, "1", "account1@example.com")
        profile.mkdir(parents=True)
        with patch.object(chrome, "running_pids", return_value=[]), \
             patch("claude_swap.app_profiles.running_pids", return_value=[]), \
             patch("builtins.input", return_value="y"):
            switcher.purge()
        out = _plain(capsys.readouterr().out)
        assert "All Chrome profiles" in out
        assert "Chrome profiles: 1-account1_example.com" in out
        assert not profile.exists()


class TestSettings:
    def test_default_is_unset(self, tmp_path):
        assert load_chrome_settings(tmp_path).app_path is None

    def test_round_trip_through_config_set(self, tmp_path):
        set_setting(tmp_path, "chrome.appPath", "/Applications/Brave Browser.app")
        assert load_chrome_settings(tmp_path).app_path == (
            "/Applications/Brave Browser.app"
        )
        unset_setting(tmp_path, "chrome.appPath")
        assert load_chrome_settings(tmp_path).app_path is None

    def test_wrong_type_is_ignored(self, tmp_path):
        settings_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
        settings_path(tmp_path).write_text(
            '{"schemaVersion": 1, "chrome": {"appPath": 7}}'
        )
        assert load_chrome_settings(tmp_path).app_path is None

    def test_empty_value_is_refused(self, tmp_path):
        with pytest.raises(ConfigError):
            set_setting(tmp_path, "chrome.appPath", "")


class TestCli:
    def test_dispatched_from_main(self, temp_home):
        with patch("claude_swap.cli._chrome_command") as fn, \
             patch.object(sys, "argv", ["claude-swap", "chrome", "2"]):
            cli.main()
        fn.assert_called_once_with(["2"])

    def test_accounts_open_and_exit_code_follows_the_manager(self, temp_home):
        with patch("claude_swap.cli.ClaudeAccountSwitcher"), \
             patch("claude_swap.cli._guard_root"), \
             patch("claude_swap.chrome.ChromeManager") as cls:
            cls.return_value.open.return_value = 1
            with pytest.raises(SystemExit) as exc:
                cli._chrome_command(["1", "work"])
        assert exc.value.code == 1
        cls.return_value.open.assert_called_once_with(["1", "work"], False)

    def test_all_and_quit_route_to_the_manager(self, temp_home):
        with patch("claude_swap.cli.ClaudeAccountSwitcher"), \
             patch("claude_swap.cli._guard_root"), \
             patch("claude_swap.chrome.ChromeManager") as cls:
            cls.return_value.open.return_value = 0
            cls.return_value.quit.return_value = 0
            cli._chrome_command(["--all"])
            cli._chrome_command(["--quit", "2"])
        cls.return_value.open.assert_called_once_with([], True)
        cls.return_value.quit.assert_called_once_with(["2"], False)

    def test_bare_chrome_lists(self, temp_home):
        with patch("claude_swap.cli.ClaudeAccountSwitcher"), \
             patch("claude_swap.cli._guard_root"), \
             patch("claude_swap.chrome.ChromeManager") as cls:
            cli._chrome_command([])
        cls.return_value.show.assert_called_once_with()
        cls.return_value.open.assert_not_called()

    def test_quit_without_a_target_is_a_usage_error(self, temp_home, capsys):
        with pytest.raises(SystemExit) as exc:
            cli._chrome_command(["--quit"])
        assert exc.value.code == 2
        assert "--quit needs an account or --all" in capsys.readouterr().err

    def test_config_error_exits_one(self, temp_home, capsys):
        with patch("claude_swap.cli.ClaudeAccountSwitcher"), \
             patch("claude_swap.cli._guard_root"), \
             patch("claude_swap.chrome.ChromeManager") as cls:
            cls.return_value.open.side_effect = ConfigError("Google Chrome not found")
            with pytest.raises(SystemExit) as exc:
                cli._chrome_command(["1"])
        assert exc.value.code == 1
        assert "Google Chrome not found" in _plain(capsys.readouterr().err)

    def test_listed_in_help(self, temp_home, capsys):
        with patch.object(sys, "argv", ["claude-swap", "--help"]), \
             pytest.raises(SystemExit):
            cli.main()
        out = capsys.readouterr().out
        assert "chrome <num|email ...>" in out
        assert "chrome --quit <num|email>" in out
