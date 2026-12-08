"""``cswap desktop`` on several accounts' windows (``desktop_windows``):
open them, quit them, restart them."""

from __future__ import annotations

import json
import re
from unittest.mock import MagicMock, patch

import pytest

from claude_swap import cli, desktop, desktop_windows
from claude_swap.desktop import OpenResult
from claude_swap.desktop_windows import DesktopManager
from claude_swap.models import Platform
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
def manager(switcher):
    m = DesktopManager(switcher)
    m.platform = Platform.MACOS
    with patch.object(desktop, "supported", return_value=True):
        yield m


def _opened(**kwargs):
    return patch.object(desktop, "open_window", return_value=OpenResult(pid=7, **kwargs))


class TestOpen:
    def test_all_opens_every_account_once(self, manager):
        with _opened(started=True) as opened:
            assert manager.open([], all_accounts=True) == 0
        assert [c.args[0] for c in opened.call_args_list] == [
            manager.data_dir("1", "account1@example.com"),
            manager.data_dir("2", "account2@example.com"),
        ]

    def test_unknown_account_fails_without_blocking_the_rest(self, manager, capsys):
        with _opened(started=True) as opened:
            assert manager.open(["nobody@example.com", "2"]) == 1
        assert opened.call_count == 1
        assert "nobody@example.com" in _plain(capsys.readouterr().err)

    def test_a_failure_names_its_account_among_several(self, manager):
        failures = []
        with patch.object(
            desktop, "open_window", side_effect=desktop.DesktopError("no app")
        ):
            assert manager.open(["1", "2"], report=failures.append) == 1
        assert failures == [
            "Error: Account-1 (account1@example.com): no app",
            "Error: Account-2 (account2@example.com): no app",
        ]


class TestQuitAndRestart:
    def test_quit_reports_closed_and_not_open(self, manager, capsys):
        with patch.object(desktop_windows, "quit_instance", side_effect=[True, False]):
            assert manager.quit(["1", "2"]) == 0
        out = _plain(capsys.readouterr().out)
        assert "Account-1 (account1@example.com) closed" in out
        assert "Account-2 (account2@example.com) not open" in out

    def test_restart_closes_then_reopens(self, manager):
        calls = []
        with patch.object(
            desktop_windows, "quit_instance",
            side_effect=lambda d, **_: calls.append("quit") or True,
        ), patch.object(desktop_windows, "wait_closed", return_value=True), \
             patch.object(
                 desktop, "open_window",
                 side_effect=lambda d: calls.append("open") or OpenResult(pid=1, started=True),
             ):
            assert manager.restart(["1"]) == 0
        assert calls == ["quit", "open"]

    def test_restart_does_not_reopen_a_window_that_is_still_closing(self, manager):
        """``open`` would take the dying window for the open one."""
        failures = []
        with patch.object(desktop_windows, "quit_instance", return_value=True), \
             patch.object(desktop_windows, "wait_closed", return_value=False), \
             patch.object(manager, "open") as reopen:
            assert manager.restart(["1"], report=failures.append) == 1
        reopen.assert_not_called()
        assert failures == [
            "  Account-1 (account1@example.com): its window is still closing; not reopened"
        ]

    def test_restart_all_reopens_only_the_windows_that_were_open(self, manager):
        with patch.object(desktop_windows, "quit_instance", side_effect=[True, False]), \
             patch.object(desktop_windows, "wait_closed", return_value=True), \
             patch.object(manager, "open", return_value=0) as reopen:
            assert manager.restart([], all_accounts=True) == 0
        assert [c.args[0] for c in reopen.call_args_list] == [["1"]]

    def test_quit_all_also_closes_a_folder_without_an_account(self, manager, capsys):
        """``purge`` refuses on any open folder, so ``--quit --all`` must
        reach one whose account is gone."""
        orphan = desktop.desktop_root(manager.switcher.backup_dir) / "gone_example.com-0000"
        orphan.mkdir(parents=True)
        with patch.object(
            desktop_windows, "running_pids",
            side_effect=lambda d, p=None, **_: [77] if d == orphan else [],
        ), patch.object(desktop_windows, "quit_instance", return_value=True) as quit:
            assert manager.quit([], all_accounts=True) == 0
        assert quit.call_args_list[-1].args[0] == orphan
        assert "gone_example.com-0000 closed (no account slot)" in _plain(
            capsys.readouterr().out
        )

    def test_profiles_mark_the_open_windows(self, manager):
        one = manager.data_dir("1", "account1@example.com")
        with patch.object(
            desktop_windows, "running_pids",
            side_effect=lambda d, p=None, **_: [31] if d == one else [],
        ):
            rows = manager.profiles()
        assert [(p.number, p.running) for p in rows] == [("1", True), ("2", False)]


class TestStockWindow:
    """The account the normal app is signed in as has that app as its
    window, so the session sync and the window it opens agree."""

    @pytest.fixture
    def stock(self, manager, tmp_path, sample_sequence_data):
        stock = tmp_path / "Application Support" / "Claude"
        stock.mkdir(parents=True)
        (stock / "config.json").write_text(json.dumps({
            "lastKnownAccountUuid": sample_sequence_data["accounts"]["1"]["uuid"],
        }))
        app = tmp_path / "Claude.app"
        app.mkdir()
        with patch.object(desktop_windows, "default_user_data_dir", return_value=stock), \
             patch.object(desktop_windows, "stock_apps", return_value=[app]):
            yield stock

    def test_the_stock_login_opens_the_stock_app(self, manager, stock, capsys):
        with patch.object(desktop_windows, "stock_pids", return_value=[]), \
             patch.object(desktop_windows, "running_pids", return_value=[]), \
             patch.object(manager, "sync_session_index", return_value=0), \
             patch.object(desktop_windows.spawn, "run", return_value=MagicMock(returncode=0)) as run, \
             _opened(started=True) as opened:
            assert manager.open(["1", "2"]) == 0
        assert run.call_args.args[0] == ["/usr/bin/open", "-b", desktop.BUNDLE_ID]
        assert [c.args[0] for c in opened.call_args_list] == [
            manager.data_dir("2", "account2@example.com"),
        ]
        assert "the Claude app, where Account-1" in _plain(capsys.readouterr().out)

    def test_an_open_stock_app_is_brought_forward(self, manager, stock):
        with patch.object(desktop_windows, "stock_pids", return_value=[7]), \
             patch.object(desktop_windows, "main_pids", return_value=[7]), \
             patch.object(desktop, "focus") as focus, \
             patch.object(desktop_windows.spawn, "run") as run:
            assert manager.open(["1"]) == 0
        focus.assert_called_once_with(7)
        run.assert_not_called()

    def test_the_stock_login_syncs_sessions_before_the_stock_app_starts(self, manager, stock):
        """The app reads its session index when it starts."""
        calls = []
        with patch.object(desktop_windows, "stock_pids", return_value=[]), \
             patch.object(manager, "sync_session_index", side_effect=lambda: calls.append("sync") or 0), \
             patch.object(manager, "sync_shared_state") as shared, \
             patch.object(
                 desktop_windows.spawn, "run",
                 side_effect=lambda *a, **k: calls.append("start") or MagicMock(returncode=0),
             ):
            assert manager.open(["1"]) == 0
        assert calls == ["sync", "start"]
        shared.assert_not_called()

    def test_profiles_list_the_stock_app_for_its_login(self, manager, stock):
        with patch.object(desktop_windows, "stock_pids", return_value=[7]), \
             patch.object(desktop_windows, "running_pids", return_value=[]):
            rows = {p.number: p for p in manager.profiles()}
        assert rows["1"].data_dir == stock and rows["1"].running
        assert rows["2"].data_dir == manager.data_dir("2", "account2@example.com")
        assert not rows["2"].running

    def test_quit_and_restart_act_on_the_stock_app(self, manager, stock):
        asked = []

        def quit_instance(data_dir, pids_of=None, **_):
            asked.append((data_dir, pids_of and pids_of()))
            return data_dir == stock

        with patch.object(desktop_windows, "stock_pids", return_value=[7]), \
             patch.object(desktop_windows, "quit_instance", side_effect=quit_instance), \
             patch.object(desktop_windows, "wait_closed", return_value=True), \
             patch.object(manager, "open", return_value=0) as reopen:
            assert manager.restart([], all_accounts=True) == 0
        assert asked[0] == (stock, [7])
        assert asked[1] == (manager.data_dir("2", "account2@example.com"), None)
        assert [c.args[0] for c in reopen.call_args_list] == [["1"]]

    def test_off_macos_the_account_keeps_its_own_window(self, manager, stock):
        manager.platform = Platform.WINDOWS
        assert manager.window_dir("1", "account1@example.com") == manager.data_dir(
            "1", "account1@example.com"
        )


class TestCli:
    @pytest.fixture(autouse=True)
    def _supported(self, temp_home):
        with patch.object(desktop, "supported", return_value=True):
            yield

    def test_several_accounts_and_all_route_to_the_manager(self):
        with patch.object(DesktopManager, "open", return_value=0) as op:
            cli._desktop_command(["1", "2"])
            cli._desktop_command(["--all"])
        assert [c.args for c in op.call_args_list] == [(["1", "2"], False), ([], True)]

    def test_quit_and_restart_route_to_the_manager(self):
        with patch.object(DesktopManager, "quit", return_value=0) as quit, \
             patch.object(DesktopManager, "restart", return_value=1) as restart:
            cli._desktop_command(["--quit", "2"])
            with pytest.raises(SystemExit) as exc:
                cli._desktop_command(["--restart", "--all"])
        assert exc.value.code == 1
        quit.assert_called_once_with(["2"], False)
        restart.assert_called_once_with([], True)

    @pytest.mark.parametrize(
        "argv, message",
        [
            (["--quit"], "--quit needs an account or --all"),
            (["--restart"], "--restart needs an account or --all"),
            (["--all", "1"], "--all takes no accounts"),
            (["--quit", "--restart", "1"], "are exclusive"),
            (["1", "2", "--delete"], "--delete needs one account"),
        ],
    )
    def test_usage_errors(self, capsys, argv, message):
        with pytest.raises(SystemExit) as exc:
            cli._desktop_command(argv)
        assert exc.value.code == 2
        assert message in capsys.readouterr().err

    def test_listed_in_help(self, capsys):
        with patch("sys.argv", ["cswap", "--help"]):
            with pytest.raises(SystemExit):
                cli.main()
        out = capsys.readouterr().out
        assert "desktop --quit" in out and "desktop --restart" in out
