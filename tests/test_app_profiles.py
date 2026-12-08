"""Processes of an app on a ``--user-data-dir`` profile (``app_profiles``):
found by the whole token on their command lines, quit politely and then by
force, and the copy on the stock profile told apart from the rest."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import PurePosixPath, PureWindowsPath
from unittest.mock import MagicMock, patch

import pytest

from claude_swap import app_profiles as desktop
from claude_swap.exceptions import SessionError
from claude_swap.models import Platform


def _ps(text: str) -> str:
    """``ps -axo pid=,command=`` output for the given command lines."""
    return "".join(f"{100 + i} {line}\n" for i, line in enumerate(text.splitlines()))


class TestRunningPids:
    def test_drops_itself_and_noise(self, tmp_path):
        with patch.object(desktop.subprocess, "run") as run, \
             patch.object(desktop.os, "getpid", return_value=77):
            run.return_value = MagicMock(stdout="77\n101\n102\nnoise\n")
            pids = desktop.running_pids(tmp_path / "2-a", Platform.MACOS)
        assert pids == [101, 102]

    @pytest.mark.skipif(sys.platform == "win32", reason="pgrep is POSIX")
    def test_matches_the_whole_token_through_the_real_pgrep(self, tmp_path):
        """Run the pattern through the system ``pgrep``, not Python's ``re``:
        the two dialects differ, and BSD ``pgrep`` (macOS) has no ``\\s``,
        so a pattern that only ever met ``re`` matched nothing there."""
        data_dir = tmp_path / "2-a"
        sleeper = "import time; time.sleep(30)"
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", sleeper, f"--user-data-dir={dir_}", *rest],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            for dir_, rest in (
                (data_dir, []),
                (data_dir, ["--type=renderer"]),
                (str(data_dir) + "b", []),
            )
        ]
        try:
            platform = Platform.MACOS if sys.platform == "darwin" else Platform.LINUX
            found = desktop.running_pids(data_dir, platform)
        finally:
            for proc in procs:
                proc.kill()
                proc.wait()
        assert sorted(found) == sorted(p.pid for p in procs[:2])

    def test_unknowable_reads_as_not_running(self, tmp_path):
        with patch.object(desktop.subprocess, "run", side_effect=OSError("no pgrep")):
            assert desktop.running_pids(tmp_path, Platform.LINUX) == []

    def test_strict_refuses_to_read_a_failed_check_as_closed(self, tmp_path):
        with patch.object(desktop.subprocess, "run", side_effect=OSError("no pgrep")):
            with pytest.raises(SessionError, match="Could not tell"):
                desktop.running_pids(tmp_path, Platform.LINUX, strict=True)
        with patch.object(desktop.subprocess, "run") as run:
            run.return_value = MagicMock(stdout="", stderr="bad regex", returncode=2)
            with pytest.raises(SessionError, match="bad regex"):
                desktop.running_pids(tmp_path, Platform.LINUX, strict=True)
            assert desktop.running_pids(tmp_path, Platform.LINUX) == []

    def test_strict_accepts_pgrep_matching_nothing(self, tmp_path):
        with patch.object(desktop.subprocess, "run") as run:
            run.return_value = MagicMock(stdout="", stderr="", returncode=1)
            assert desktop.running_pids(tmp_path, Platform.LINUX, strict=True) == []

    def test_windows_asks_cim_for_the_command_line(self, tmp_path):
        with patch.object(desktop.subprocess, "run") as run:
            run.return_value = MagicMock(stdout="4242\r\n")
            assert desktop.running_pids(tmp_path / "1-a", Platform.WINDOWS) == [4242]
        argv = run.call_args.args[0]
        assert argv[0] == "powershell"
        script = argv[-1]
        assert f"$d = [regex]::Escape('{tmp_path / '1-a'}'); " in script
        # The query's own PowerShell carries the needle: it must skip itself.
        assert "$_.ProcessId -ne $PID" in script
        assert "-cmatch $p" in script
        assert '"' not in script

    @staticmethod
    def _pattern(directory):
        """The regex ``_windows_dir_pattern`` has PowerShell build."""
        script = desktop._windows_dir_pattern(directory)
        head, _, body = script.partition("; $p = ")
        assert head == f"$d = [regex]::Escape('{directory}')"
        parts = [part.strip() for part in body.rstrip("; ").split(" + ")]
        return re.compile("".join(
            re.escape(str(directory)) if part == "$d" else part.strip("'") for part in parts
        ))

    def test_windows_matches_the_forms_a_window_writes(self):
        """The command lines of a window of Claude Desktop 18.35363.2 (the
        MSIX package), on a profile path without a space and with one."""
        exe = '"C:\\Program Files\\WindowsApps\\Claude_x\\app\\Claude.exe"'
        plain = PureWindowsPath("C:\\Users\\live\\desktop\\2-a")
        spaced = PureWindowsPath("C:\\Users\\live\\b k\\desktop\\2-a")
        for directory in (plain, spaced):
            bare = f"--user-data-dir={directory}"
            given = f'"{bare}"' if " " in str(directory) else bare
            pattern = self._pattern(directory)
            for line in (
                f"C:\\Users\\live\\claude-desktop.exe {given}",
                f"{exe} --type=crashpad-handler {given} /prefetch:4",
                f'{exe} --type=renderer --user-data-dir="{directory}" --lang=en',
                f'{exe} --type=gpu-process --user-data-dir="{directory}"',
            ):
                assert pattern.search(line), line

    def test_windows_matches_no_longer_directory(self):
        """``2-a`` is neither ``2-ab`` nor ``2-a b``, however it is quoted."""
        exe = "C:\\x\\Claude.exe"
        directory = PureWindowsPath("C:\\Users\\live\\desktop\\2-a")
        pattern = self._pattern(directory)
        for line in (
            f"{exe} --user-data-dir={directory}b",
            f'{exe} --type=renderer --user-data-dir="{directory}b" --lang=en',
            f'{exe} --type=renderer --user-data-dir="{directory} b" --lang=en',
            f'{exe} "--user-data-dir={directory} b"',
            f'{exe} --type=crashpad-handler "--user-data-dir={directory} b" /prefetch:4',
        ):
            assert not pattern.search(line), line

    @pytest.mark.skipif(sys.platform != "win32", reason="CIM is Windows-only")
    def test_matches_the_whole_token_through_the_real_cim(self, tmp_path):
        """Run the query through the real PowerShell: it must not report
        itself, whose command line carries the needle, nor ``2-ab`` or
        ``2-a b``, and it must find the directory a helper quotes."""
        data_dir = tmp_path / "2-a"
        sleeper = "import time; time.sleep(30)"
        # A venv's python.exe is a launcher that starts the base interpreter
        # as a child with the same command line: start that one directly so
        # each sleeper is one process.
        python = getattr(sys, "_base_executable", None) or sys.executable
        procs = [
            subprocess.Popen(
                [python, "-c", sleeper, f"--user-data-dir={dir_}", *rest],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            for dir_, rest in (
                (data_dir, []),
                (data_dir, ["--type=renderer"]),
                (str(data_dir) + "b", []),
            )
        ]
        # A string is the command line as written: the quotes stay where a
        # helper puts them.
        procs += [
            subprocess.Popen(
                f'"{python}" -c "{sleeper}" --type=gpu-process --user-data-dir="{dir_}" --x',
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            for dir_ in (data_dir, str(data_dir) + "b", str(data_dir) + " b")
        ]
        procs.append(subprocess.Popen(
            [python, "-c", sleeper, f"--user-data-dir={data_dir} b"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ))
        try:
            found = desktop.running_pids(data_dir, Platform.WINDOWS)
        finally:
            for proc in procs:
                proc.kill()
                proc.wait()
        assert sorted(found) == sorted(p.pid for p in (*procs[:2], procs[3]))


class TestWindowPid:
    def test_the_window_owner_among_the_profiles_processes(self, tmp_path):
        ps = "  10 /x/Claude --user-data-dir=/p\n  11 /x/Helper --type=renderer --user-data-dir=/p\n"
        with patch.object(desktop, "running_pids", return_value=[11, 10]), \
             patch.object(desktop.subprocess, "run", return_value=MagicMock(stdout=ps)):
            assert desktop.window_pid(tmp_path, Platform.MACOS) == 10

    def test_none_when_the_profile_is_closed(self, tmp_path):
        with patch.object(desktop, "running_pids", return_value=[]):
            assert desktop.window_pid(tmp_path, Platform.MACOS) is None


class TestQuit:
    def test_term_goes_to_the_browser_process_only(self, tmp_path):
        """Helpers carry ``--type=``; the one that does not owns the window."""
        ps = "  10 /x/Claude --user-data-dir=/p\n  11 /x/Helper --type=renderer --user-data-dir=/p\n"
        with patch.object(desktop.subprocess, "run", return_value=MagicMock(stdout=ps)):
            assert desktop.main_pids([10, 11], Platform.MACOS) == [10]
        with patch.object(desktop, "running_pids", side_effect=[[10, 11], []]), \
             patch.object(desktop, "main_pids", return_value=[10]), \
             patch.object(desktop, "_signal") as sig:
            assert desktop.quit_instance(tmp_path, timeout=1, platform=Platform.MACOS)
        assert sig.call_args_list[0].args[0] == [10]

    def test_unknown_main_falls_back_to_every_pid(self, tmp_path):
        with patch.object(desktop, "running_pids", side_effect=[[10, 11], []]), \
             patch.object(desktop, "main_pids", return_value=[]), \
             patch.object(desktop, "_signal") as sig:
            desktop.quit_instance(tmp_path, timeout=1, platform=Platform.MACOS)
        assert sig.call_args_list[0].args[0] == [10, 11]

    def test_nothing_running_is_a_noop(self, tmp_path):
        with patch.object(desktop, "running_pids", return_value=[]), \
             patch.object(desktop, "_signal") as sig:
            assert desktop.quit_instance(tmp_path, platform=Platform.MACOS) is False
        sig.assert_not_called()

    def test_term_then_kill_after_the_timeout(self, tmp_path):
        clock = iter([0.0, 0.1, 10.0, 10.0])
        with patch.object(desktop, "running_pids", return_value=[5]), \
             patch.object(desktop, "_signal") as sig, \
             patch.object(desktop.time, "monotonic", side_effect=clock), \
             patch.object(desktop.time, "sleep"):
            assert desktop.quit_instance(tmp_path, timeout=5, platform=Platform.MACOS)
        forces = [c.kwargs["force"] for c in sig.call_args_list]
        assert forces == [False, True]

    def test_term_alone_when_the_window_leaves(self, tmp_path):
        with patch.object(desktop, "running_pids", side_effect=[[5], []]), \
             patch.object(desktop, "_signal") as sig:
            assert desktop.quit_instance(tmp_path, platform=Platform.MACOS)
        assert [c.kwargs["force"] for c in sig.call_args_list] == [False]

    def test_wait_closed_gives_up_after_the_timeout(self, tmp_path):
        with patch.object(desktop, "running_pids", side_effect=[[5], []]), \
             patch.object(desktop.time, "sleep"):
            assert desktop.wait_closed(tmp_path, platform=Platform.MACOS)
        with patch.object(desktop, "running_pids", return_value=[5]), \
             patch.object(desktop.time, "sleep"):
            assert not desktop.wait_closed(tmp_path, timeout=0, platform=Platform.MACOS)


class TestStockInstance:
    def test_stock_instance_is_the_binary_without_a_profile_flag(self, tmp_path):
        app = PurePosixPath("/Applications/Claude.app")
        both = (
            "/Applications/Claude.app/Contents/MacOS/Claude --user-data-dir=/x/1-a\n"
            "/Applications/Claude.app/Contents/MacOS/Claude\n"
        )
        with patch.object(desktop.subprocess, "run") as run:
            run.return_value = MagicMock(stdout=_ps(both))
            assert desktop.stock_instance_running(app, Platform.MACOS)
            run.return_value = MagicMock(stdout=_ps(both.splitlines()[0]))
            assert not desktop.stock_instance_running(app, Platform.MACOS)
        assert run.call_args.args[0][:2] == ["ps", "-axo"]

    def test_strict_stock_check_refuses_to_read_a_failed_listing_as_closed(self):
        app = PurePosixPath("/Applications/Claude.app")
        with patch.object(desktop.subprocess, "run") as run:
            run.return_value = MagicMock(stdout="", stderr="", returncode=1)
            assert not desktop.stock_instance_running(app, Platform.MACOS)
            with pytest.raises(SessionError, match="exit status 1"):
                desktop.stock_instance_running(app, Platform.MACOS, strict=True)
            run.side_effect = subprocess.TimeoutExpired("ps", 10)
            assert not desktop.stock_instance_running(app, Platform.MACOS)
            with pytest.raises(SessionError):
                desktop.stock_instance_running(app, Platform.MACOS, strict=True)
            run.side_effect = None
            run.return_value = MagicMock(stdout="", returncode=0)
            assert not desktop.stock_instance_running(app, Platform.MACOS, strict=True)
        assert not desktop.stock_instance_running(app, Platform.WINDOWS)
        with pytest.raises(SessionError):
            desktop.stock_instance_running(app, Platform.WINDOWS, strict=True)

    def test_stock_instance_ignores_what_another_profile_runs(self):
        # Everything a window on another profile leaves in the process
        # list without the flag, plus the host Chrome starts on its own.
        app = PurePosixPath("/Applications/Claude.app")
        contents = "/Applications/Claude.app/Contents"
        others = (
            f"{contents}/MacOS/Claude --user-data-dir=/x/2-b\n"
            f"{contents}/Frameworks/Electron Framework.framework/Helpers/"
            "chrome_crashpad_handler --no-rate-limit --database=/x/2-b/Crashpad\n"
            f"{contents}/Helpers/disclaimer --pgroup -- /x/2-b/claude-code/claude\n"
            f"{contents}/Helpers/chrome-native-host chrome-extension://abc/\n"
        )
        with patch.object(desktop.subprocess, "run") as run:
            run.return_value = MagicMock(stdout=_ps(others))
            assert not desktop.stock_instance_running(app, Platform.MACOS)
            run.return_value = MagicMock(stdout=_ps(others + f"{contents}/MacOS/Claude\n"))
            assert desktop.stock_instance_running(app, Platform.MACOS)

    def test_stock_instance_of_a_bare_executable(self):
        # Off macOS the app is the executable, which its helpers share.
        app = PurePosixPath("/opt/claude/claude")
        others = (
            "/opt/claude/claude --user-data-dir=/x/2-b\n"
            "/opt/claude/claude --type=zygote --no-zygote-sandbox\n"
            "/opt/claude/claude_crashpad_handler --database=/x/2-b/Crashpad\n"
        )
        with patch.object(desktop.subprocess, "run") as run:
            run.return_value = MagicMock(stdout=_ps(others))
            assert not desktop.stock_instance_running(app, Platform.LINUX)
            for stock in ("/opt/claude/claude\n", "/opt/claude/claude --no-sandbox\n"):
                run.return_value = MagicMock(stdout=_ps(others + stock))
                assert desktop.stock_instance_running(app, Platform.LINUX)


class TestRelocate:
    def test_a_rename_that_fails_midway_is_undone(self, tmp_path):
        """The second profile cannot take its new name: the first one, already
        renamed, goes back, so a swap never leaves one account moved."""
        a, b = tmp_path / "1-a", tmp_path / "2-b"
        new_a, new_b = tmp_path / "2-a", tmp_path / "1-b"
        a.mkdir()
        b.mkdir()
        new_b.mkdir()  # taken
        with pytest.raises(SessionError, match="Could not move the Chrome profile"):
            desktop.relocate_profile_dirs([(a, new_a), (b, new_b)], "Chrome")
        assert a.is_dir() and b.is_dir() and not new_a.exists()
        assert not list(tmp_path.glob("*.relocating"))
