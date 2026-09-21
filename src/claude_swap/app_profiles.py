"""Processes of an app opened on a profile folder of its own.

``cswap chrome`` and ``cswap desktop`` start a Chromium app (Chrome, Claude
Desktop) with ``--user-data-dir=<folder>``, one folder per account. A
process whose command line carries exactly that token runs on that folder;
the helpers here find, quit and move those folders, and find the copy of
the app running on its own stock profile, which carries no such token.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from claude_swap.exceptions import SessionError
from claude_swap.models import Platform

USER_DATA_FLAG = "--user-data-dir"
# On every process Chromium starts for itself, never on the main one.
_CHILD_TYPE_FLAG = " --type="
QUIT_TIMEOUT_S = 5.0
# Where a profile waits between its old slot's name and its new one.
RELOCATING_SUFFIX = ".relocating"


def _user_data_arg(data_dir: Path) -> str:
    return f"{USER_DATA_FLAG}={data_dir}"


def running_pids(
    data_dir: Path, platform: Platform | None = None, *, strict: bool = False
) -> list[int]:
    """PIDs of the Claude processes bound to exactly ``data_dir``.

    Matches the whole ``--user-data-dir=<dir>`` token, terminated by
    whitespace or the end of the command line, so ``2-a`` never matches
    ``2-ab``; helpers inherit the flag, so one window is several PIDs.
    On Windows most of them quote the directory (``_windows_dir_pattern``).
    The pattern is POSIX ERE for ``pgrep``: ``[[:space:]]``, not ``\\s``,
    which BSD ``pgrep`` (macOS) does not understand and never matches.
    Empty on every failure: not knowing reads as "not running", which only
    ever costs a second window, never a lost one. A caller about to delete
    the profile passes ``strict``: there not knowing must not read as
    closed, so a failed check raises ``SessionError`` instead.
    """
    platform = platform or Platform.detect()
    me = os.getpid()
    try:
        if platform == Platform.WINDOWS:
            proc = _windows_matching_pids(data_dir)
            failed = proc.returncode != 0
        else:
            pattern = re.escape(_user_data_arg(data_dir)) + r"([[:space:]]|$)"
            proc = subprocess.run(
                ["pgrep", "-f", pattern],
                capture_output=True, text=True, timeout=10,
            )
            # pgrep: 0 matched, 1 matched nothing, anything else failed.
            failed = proc.returncode not in (0, 1)
        if failed and strict:
            detail = (proc.stderr or "").strip() or f"exit status {proc.returncode}"
            raise OSError(detail)
        out = proc.stdout
    except (OSError, subprocess.TimeoutExpired) as exc:
        if strict:
            raise SessionError(
                f"Could not tell whether anything still runs on {data_dir} "
                f"({exc}); refusing to remove it."
            ) from exc
        return []
    pids = []
    for token in out.split():
        try:
            pid = int(token)
        except ValueError:
            continue
        if pid != me:
            pids.append(pid)
    return pids


def _windows_matching_pids(data_dir: Path) -> subprocess.CompletedProcess:
    """The CIM query listing, one per line on stdout, the PIDs whose
    command line carries ``--user-data-dir=<data_dir>`` as a whole token
    (``_windows_dir_pattern``): the main process and the crash handler as
    the argument was given, 5 of a window's 7 processes with the directory
    quoted (Claude Desktop 18.35363.2, the MSIX package).

    The PowerShell running the query carries the directory in its own
    command line, so it skips ``$PID`` or every account would always read
    as open.
    """
    script = (
        _windows_dir_pattern(data_dir) +
        "Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID "
        "-and $_.CommandLine -ne $null -and $_.CommandLine -cmatch $p } "
        "| ForEach-Object { $_.ProcessId }"
    )
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, timeout=20,
    )


def _windows_dir_pattern(directory: Path) -> str:
    """PowerShell that sets ``$p`` to the regex finding a command line
    whose ``--user-data-dir`` is exactly ``directory``.

    A process carries the directory in one of three forms: the bare
    argument ``--user-data-dir=<dir>``, which ends at whitespace or the end
    of the line; the argument quoted whole, ``"--user-data-dir=<dir>"``,
    as Windows writes one that holds a space; and ``--user-data-dir="<dir>"``,
    which every helper but the crash handler writes, space or not (Claude
    Desktop 18.35363.2, the MSIX package). A quoted form ends at its
    quote, and the bare one does not start inside a quoted argument, so
    ``2-a`` matches neither ``2-ab`` nor ``2-a b``. The quote is ``\\x22``
    in the regex: a literal ``"`` would have to survive the trip through
    ``powershell.exe``'s own argument parsing.
    """
    literal = str(directory).replace("'", "''")
    flag = USER_DATA_FLAG
    return (
        f"$d = [regex]::Escape('{literal}'); "
        f"$p = '(^|\\s){flag}=' + $d + '(\\s|$)|\\x22{flag}=' + $d + '\\x22|"
        f"{flag}=\\x22' + $d + '\\x22'; "
    )


def main_pids(pids: list[int], platform: Platform | None = None) -> list[int]:
    """The browser processes among ``pids``: every helper carries a
    ``--type=`` on its command line, the process that owns the window does
    not. Empty when the command lines cannot be read."""
    platform = platform or Platform.detect()
    if not pids or platform == Platform.WINDOWS:
        return []
    try:
        proc = subprocess.run(
            ["ps", "-o", "pid=,command=", "-p", ",".join(map(str, pids))],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    found = []
    for line in proc.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and "--type=" not in parts[1]:
            try:
                found.append(int(parts[0]))
            except ValueError:
                pass
    return found


def window_pid(data_dir: Path, platform: Platform | None = None) -> int | None:
    """The process that owns the window bound to ``data_dir``, if one runs."""
    found = main_pids(running_pids(data_dir, platform), platform)
    return found[0] if found else None


def quit_instance(
    data_dir: Path, timeout: float = QUIT_TIMEOUT_S, platform: Platform | None = None,
    pids_of: Callable[[], list[int]] | None = None,
) -> bool:
    """Ask the account's window to quit, then force it once ``timeout`` passes.

    The polite signal goes to the browser process only: Electron and Chrome
    both shut down cleanly on TERM, taking their helpers with them, but a
    helper killed underneath them counts as a crash and the next start
    opens with a restore bar. Only the forced round hits every process.
    Returns True when something was running. ``pids_of`` replaces the
    lookup by ``--user-data-dir``, for the stock profile. On Windows the
    polite round is ``taskkill /T`` without ``/F``, which left every
    process of a window running for the 12 seconds it was watched, so
    there the forced round is what closes it (Claude Desktop 18.35363.2,
    the MSIX package).
    """
    platform = platform or Platform.detect()
    pids_of = pids_of or (lambda: running_pids(data_dir, platform))
    pids = pids_of()
    if not pids:
        return False
    _signal(main_pids(pids, platform) or pids, force=False, platform=platform)
    deadline = time.monotonic() + timeout
    while pids_of():
        if time.monotonic() >= deadline:
            _signal(pids_of(), force=True, platform=platform)
            break
        time.sleep(0.2)
    return True


def wait_closed(
    data_dir: Path, timeout: float = QUIT_TIMEOUT_S, platform: Platform | None = None,
    pids_of: Callable[[], list[int]] | None = None,
) -> bool:
    """Wait until nothing runs on ``data_dir``; False when something still
    does after ``timeout``. ``quit_instance`` returns right after its forced
    round, before those processes are gone. ``pids_of`` is the lookup
    ``quit_instance`` was given."""
    pids_of = pids_of or (lambda: running_pids(data_dir, platform))
    deadline = time.monotonic() + timeout
    while pids_of():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)
    return True


def _signal(pids: list[int], *, force: bool, platform: Platform) -> None:
    for pid in pids:
        try:
            if platform == Platform.WINDOWS:
                cmd = ["taskkill", "/PID", str(pid), "/T"] + (["/F"] if force else [])
                subprocess.run(cmd, capture_output=True, timeout=10)
            else:
                import signal

                os.kill(pid, signal.SIGKILL if force else signal.SIGTERM)
        except (OSError, subprocess.TimeoutExpired):
            pass


def stock_instance_running(
    app: Path, platform: Platform | None = None, *, strict: bool = False
) -> bool:
    """Is Claude Desktop open on the stock profile: the app's main process
    started with no ``--user-data-dir``? Best effort, POSIX only: False on
    Windows and when the process listing fails. A caller for whom not
    knowing must not read as closed passes ``strict`` and gets a
    ``SessionError`` in both cases instead.

    Only the main process counts. An instance on another profile also runs
    programs from inside the app that never carry the flag (the crash
    handler, the wrapper around each Claude Code session), and so does
    whoever else starts one (Chrome, for the app's native messaging host).
    """
    return bool(stock_pids(app, platform, strict=strict))


def stock_pids(
    app: Path, platform: Platform | None = None, *, strict: bool = False
) -> list[int]:
    """PIDs of ``app``'s main processes on the stock profile, as
    ``stock_instance_running`` finds them."""
    platform = platform or Platform.detect()
    try:
        if platform == Platform.WINDOWS:
            raise OSError("no check for the stock app on Windows")
        proc = subprocess.run(
            ["ps", "-axo", "pid=,command="], capture_output=True, text=True, timeout=10,
        )
        if strict and proc.returncode != 0:
            raise OSError((proc.stderr or "").strip() or f"exit status {proc.returncode}")
    except (OSError, subprocess.TimeoutExpired) as exc:
        if strict:
            raise SessionError(
                f"Could not tell whether Claude Desktop is open on its own profile ({exc})."
            ) from exc
        return []
    found = []
    for line in proc.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if (
            len(parts) == 2 and parts[0].isdigit()
            and _is_main_process(parts[1], app) and USER_DATA_FLAG not in parts[1]
        ):
            found.append(int(parts[0]))
    return found


def _is_main_process(command: str, app: Path) -> bool:
    """Is the command line that of ``app``'s main process?

    A macOS bundle keeps its main executable, and nothing else, in
    ``Contents/MacOS``; anywhere else ``app`` is the executable itself.
    Chromium starts its helpers from the same executable on Linux, always
    with a ``--type=``, which the main process never has.
    """
    if _CHILD_TYPE_FLAG in command:
        return False
    if app.suffix == ".app":
        return command.startswith(f"{app}/Contents/MacOS/")
    exe = str(app)
    return command == exe or command.startswith(exe + " ")


def relocate_profile_dirs(moves: list[tuple[Path, Path]], what: str) -> None:
    """Rename every ``(old, new)`` profile directory: all of them, or none.

    A profile directory is named after its account's slot number, so
    ``cswap swap`` and ``cswap move`` have to take it along. Left behind, it
    would be deleted with the old slot's files, and the account would open
    an empty profile under its new number. Two accounts that share an email
    trade the same two paths, so every source is parked under a temporary
    name before any of them takes its new one. A source that does not exist
    is skipped: that account never opened a window.

    Raises:
        SessionError: a rename failed, a destination is already taken, or a
            temporary name is left over from an interrupted move. The
            renames already made are undone first.
    """
    done: list[tuple[Path, Path]] = []
    try:
        parked: list[tuple[Path, Path]] = []
        for old, new in moves:
            if not old.exists():
                continue
            temp = old.with_name(old.name + RELOCATING_SUFFIX)
            if temp.exists():
                raise FileExistsError(f"{temp} is left over from an interrupted move")
            os.replace(old, temp)
            done.append((old, temp))
            parked.append((temp, new))
        for temp, new in parked:
            if new.exists():
                raise FileExistsError(f"{new} already exists")
            os.replace(temp, new)
            done.append((temp, new))
    except OSError as exc:
        stranded = []
        for before, after in reversed(done):
            try:
                os.replace(after, before)
            except OSError:
                stranded.append(str(after))
        outcome = (
            f"A profile is left at {', '.join(stranded)}."
            if stranded else "Nothing was changed."
        )
        raise SessionError(
            f"Could not move the {what} profile to its new slot: {exc}. {outcome}"
        ) from exc
