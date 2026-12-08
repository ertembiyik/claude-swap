"""Every account's Claude Desktop window at once: open, quit, restart.

``desktop.py`` opens one account's window on a data folder of its own. This
module works on several of them for ``cswap desktop`` with more than one
account or ``--all``, ``--quit`` and ``--restart``, and for the menu bar,
which runs the same actions. Opening still goes through
:func:`desktop.open_window`; a window is closed by its processes, found by
the ``--user-data-dir`` token on their command lines (``app_profiles``).

Each window is also a separate copy of the app's own state, and the Code
tab lists its local sessions from ``claude-code-sessions/`` in the data
folder, so a new window lists none of the sessions the normal app has (the
transcripts themselves are shared, in ``~/.claude/projects``). That
directory, ``local-agent-mode-sessions/`` and ``spaces-present/`` are keyed
by account uuid one level down, so with ``desktop.shareSessions`` (default
on, macOS only) every window's folder links to the normal app's copies, a
copy the folder made on its own merged in first. The Code tab lists only
``claude-code-sessions/<account uuid>/<org uuid>/`` and saves into it only
while it is a real directory, so each account keeps its own and
``desktop_index`` copies session records, worktree registries and
side-session notes between them.

On macOS the account the normal app is signed in as has that app as its
window: opening, quitting and restarting it acts on the normal app, so its
"No folder" chats stay under No folder there.

The Code tab's environments are per account too, but live in the data
folder's ``localStorage`` under the account uuid, where no link reaches
them; ``desktop_envs`` copies one account's onto another on request.
"""

from __future__ import annotations

import filecmp
import json
import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from claude_swap import desktop, spawn
from claude_swap.app_profiles import (
    main_pids,
    quit_instance,
    running_pids,
    stock_instance_running,
    stock_pids,
    wait_closed,
)
from claude_swap.exceptions import (
    AccountNotFoundError,
    ClaudeSwitchError,
    LockError,
    SessionError,
)
from claude_swap.fsutil import (
    atomic_write_text,
    can_junction,
    is_link,
    link_points_at,
    make_dir_link,
    remove_link,
)
from claude_swap.models import Platform
from claude_swap.printer import accent, dimmed, error, muted, warning
from claude_swap.session import QUARANTINE_DIRNAME

if TYPE_CHECKING:
    from claude_swap.switcher import ClaudeAccountSwitcher


# State the app keeps per account uuid one level down, so one shared copy
# serves every window and each still lists only its own account's.
SESSION_INDEX = "claude-code-sessions"
SHARED_STATE_ITEMS: tuple[str, ...] = (
    SESSION_INDEX,
    "local-agent-mode-sessions",
    "spaces-present",
)
# What the last session index sync saw, in the desktop root.
SESSION_SYNC_STATE = ".session-index.json"


def stock_apps() -> list[Path]:
    """Where Claude Desktop is installed on macOS, most likely first."""
    return [Path("/Applications/Claude.app"), Path.home() / "Applications" / "Claude.app"]


def default_user_data_dir() -> Path:
    """The data folder of the normal app, started without ``--user-data-dir``
    (macOS)."""
    return Path.home() / "Library" / "Application Support" / "Claude"


def stock_account_uuid(stock_dir: Path, *, strict: bool = False) -> str | None:
    """The account the normal app last signed in as, from its
    ``config.json`` (``lastKnownAccountUuid``, the uuid cswap stores for an
    account); None when unknown. With ``strict`` a file that cannot be read
    or parsed raises ``SessionError`` instead, for a caller to whom not
    knowing is not the same as no account."""
    try:
        data = json.loads((stock_dir / "config.json").read_bytes().decode("utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        if strict:
            raise SessionError(
                f"Could not tell which account {stock_dir} is signed in as ({exc})."
            ) from exc
        return None
    value = data.get("lastKnownAccountUuid") if isinstance(data, dict) else None
    return value if isinstance(value, str) and value else None


@dataclass(frozen=True)
class DesktopProfile:
    """One account's Claude Desktop window as the menu bar lists it."""

    number: str
    email: str
    alias: str
    data_dir: Path
    pids: tuple[int, ...]

    @property
    def running(self) -> bool:
        return bool(self.pids)


class DesktopManager:
    """Opens, lists, quits and restarts per-account Claude Desktop windows."""

    def __init__(self, switcher: ClaudeAccountSwitcher):
        self.switcher = switcher
        self.platform = switcher.platform

    def _accounts(self) -> dict[str, dict]:
        return (self.switcher._get_sequence_data() or {}).get("accounts", {})

    def data_dir(self, number: str, email: str) -> Path:
        """The account's own data folder (``desktop.profile_dir``)."""
        return self.switcher._desktop_dir(
            self._accounts().get(number) or {"email": email}
        )

    def window_dir(self, number: str, email: str) -> Path:
        """The data folder the account's window runs on: the normal app's
        for the account signed in there (macOS), else its own."""
        uuid_ = self._account_uuid(number)
        if self.platform == Platform.MACOS and uuid_:
            stock = default_user_data_dir()
            if stock_account_uuid(stock) == uuid_ and any(a.exists() for a in stock_apps()):
                return stock
        return self.data_dir(number, email)

    def _is_stock(self, data_dir: Path) -> bool:
        return self.platform == Platform.MACOS and data_dir == default_user_data_dir()

    def window_pids(self, data_dir: Path) -> list[int]:
        if self._is_stock(data_dir):
            return [pid for app in stock_apps() for pid in stock_pids(app, self.platform)]
        return running_pids(data_dir, self.platform)

    def _pids_of(self, data_dir: Path) -> Callable[[], list[int]] | None:
        """The lookup ``quit_instance`` and ``wait_closed`` need for the
        normal app, which carries no ``--user-data-dir``."""
        if self._is_stock(data_dir):
            return lambda: self.window_pids(data_dir)
        return None

    def window_pid(self, data_dir: Path) -> int | None:
        """The process that owns the window on ``data_dir``, if one runs."""
        found = main_pids(self.window_pids(data_dir), self.platform)
        return found[0] if found else None

    def profiles(self) -> list[DesktopProfile]:
        """Every stored account with its window, in slot order."""
        accounts = self._accounts()
        rows = []
        for number in sorted(accounts, key=lambda n: int(n) if n.isdigit() else 0):
            record = accounts[number]
            email = record.get("email", "")
            data_dir = self.window_dir(number, email)
            rows.append(DesktopProfile(
                number=number,
                email=email,
                alias=record.get("alias", "") or "",
                data_dir=data_dir,
                pids=tuple(self.window_pids(data_dir)),
            ))
        return rows

    def _targets(
        self, identifiers: list[str], all_accounts: bool,
        report: Callable[[str], None] = error,
    ) -> list[tuple[str, str] | None]:
        """(number, email) per requested account; unknown ones are reported
        and give None, so the rest still run."""
        if all_accounts:
            return [(p.number, p.email) for p in self.profiles()]
        targets: list[tuple[str, str] | None] = []
        for ident in identifiers:
            try:
                number, email, _ = self.switcher.resolve_account(ident)
            except AccountNotFoundError as exc:
                report(f"Error: {exc}")
                targets.append(None)
                continue
            targets.append((number, email))
        return targets

    def _account_uuid(self, number: str) -> str:
        return str(self._accounts().get(number, {}).get("uuid", "") or "")

    # -- commands ----------------------------------------------------------

    def open(
        self, identifiers: list[str], all_accounts: bool = False,
        report: Callable[[str], None] = error,
    ) -> int:
        """Open the windows of the given accounts, or bring them forward.
        Returns 1 when any of them could not be opened; each failure goes
        to ``report``."""
        if not desktop.supported():
            raise desktop.DesktopError(desktop.UNSUPPORTED)
        targets = self._targets(identifiers, all_accounts, report)
        if not targets:
            print(dimmed("No accounts are managed yet."))
            return 0
        failed = any(t is None for t in targets)
        for target in targets:
            if target is None:
                continue
            number, email = target
            label = f"Account-{number} ({email})"
            try:
                failed = not self._open_one(number, email, label) or failed
            except ClaudeSwitchError as exc:
                report(f"Error: {exc}" if len(targets) == 1 else f"Error: {label}: {exc}")
                failed = True
        return 1 if failed else 0

    def _open_one(self, number: str, email: str, label: str) -> bool:
        """Open one account's window and say what happened; False when the
        app did not take the folder."""
        folder = self.window_dir(number, email)
        if self._is_stock(folder):
            self._open_stock(folder, label)
            return True
        # A first start is left alone, so desktop.open_window still tells
        # whether the app took the folder; the next start shares it.
        if desktop.has_profile(folder) and not self.window_pids(folder):
            self.sync_shared_state(folder, number)
        result = desktop.open_window(folder)
        if not result.started:
            print(f"The Claude Desktop window of {label} is already open.")
        elif result.folder_unused:
            warning(
                f"Claude Desktop started, but it left {folder} empty: this "
                "version of the app did not use the folder cswap gave it, so "
                "the window is not a separate one. `cswap desktop` does not "
                "work with it."
            )
            return False
        elif result.first_use:
            print(f"{accent('Opened')} a Claude Desktop window for {label}.")
            print(
                f"Sign in there as {email}. cswap does not check which "
                "account a window is signed in to."
            )
            print(muted(
                "If the browser offers to open the app after the sign-in "
                "link, cancel and choose \"Log in with code\": the code "
                "signs in the window you typed your email in."
            ))
        else:
            print(f"{accent('Opened')} the Claude Desktop window of {label}.")
        if result.started and not result.first_use:
            last = self.switcher.desktop_last_account(number)
            if last:
                warning(other_account_note(self.switcher, email, last))
        return True

    def _open_stock(self, stock: Path, label: str) -> None:
        """Bring the normal app forward, or start it after the session sync
        it reads at start."""
        pid = self.window_pid(stock)
        if pid is not None:
            desktop.focus(pid)
            print(f"The Claude Desktop window of {label} is already open (the Claude app).")
            return
        self.sync_session_index()
        try:
            proc = spawn.run(
                ["/usr/bin/open", "-b", desktop.BUNDLE_ID],
                capture_output=True, text=True, timeout=10, env=desktop._launch_env(),
            )
        except (OSError, subprocess.SubprocessError) as e:
            raise desktop.DesktopError(f"Could not start Claude Desktop: {e}") from e
        if proc.returncode != 0:
            raise desktop.DesktopError(
                f"Could not start Claude Desktop. Is it installed? ({desktop.DOWNLOAD_URL})"
            )
        print(f"{accent('Opened')} the Claude app, where {label} is signed in.")

    def quit(
        self, identifiers: list[str], all_accounts: bool = False,
        report: Callable[[str], None] = error,
    ) -> int:
        """Close the given accounts' windows. Returns 1 for an unknown
        account. ``--all`` also closes a window on a folder that is no
        account's, so ``cswap purge``, which refuses while one runs, can go
        ahead."""
        targets = self._targets(identifiers, all_accounts, report)
        failed = any(t is None for t in targets)
        seen: set[str] = set()
        for target in targets:
            if target is None:
                continue
            number, email = target
            label = f"Account-{number} ({email})"
            data_dir = self.window_dir(number, email)
            seen.add(data_dir.name)
            if quit_instance(data_dir, platform=self.platform, pids_of=self._pids_of(data_dir)):
                print(f"  {label} {accent('closed')}")
            else:
                print(f"  {label} {dimmed('not open')}")
        if all_accounts:
            root = desktop.desktop_root(self.switcher.backup_dir)
            for name in sorted(self.open_profile_dirs()):
                if name not in seen and quit_instance(root / name, platform=self.platform):
                    print(f"  {name} {accent('closed')} {dimmed('(no account slot)')}")
        return 1 if failed else 0

    def restart(
        self, identifiers: list[str], all_accounts: bool = False,
        report: Callable[[str], None] = error,
    ) -> int:
        """Close the given accounts' windows and open them again; ``--all``
        restarts the windows that are open and opens no other.

        A window still closing when the wait runs out is reported and not
        reopened: ``open`` would take it for the open window and leave the
        account with none once it exits. Returns 1 when any requested
        account could not be restarted.
        """
        targets = self._targets(identifiers, all_accounts, report)
        failed = any(t is None for t in targets)
        for target in targets:
            if target is None:
                continue
            number, email = target
            data_dir = self.window_dir(number, email)
            label = f"Account-{number} ({email})"
            pids_of = self._pids_of(data_dir)
            if quit_instance(data_dir, platform=self.platform, pids_of=pids_of):
                if not wait_closed(data_dir, platform=self.platform, pids_of=pids_of):
                    report(f"  {label}: its window is still closing; not reopened")
                    failed = True
                    continue
                print(f"  {label} {accent('closed')}")
            elif all_accounts:
                continue
            failed = bool(self.open([number], report=report)) or failed
        return 1 if failed else 0

    def open_profile_dirs(self) -> dict[str, list[int]]:
        """``{folder name: pids}`` for every folder under the desktop root
        a window runs on, whether or not an account owns it."""
        root = desktop.desktop_root(self.switcher.backup_dir)
        if not root.is_dir():
            return {}
        live = {}
        for d in sorted(root.iterdir()):
            if d.is_dir() and (pids := running_pids(d, self.platform)):
                live[d.name] = pids
        return live

    def sync_envs(
        self, identifiers: list[str], all_accounts: bool = False,
        source: str | None = None,
    ) -> int:
        """Replace the given accounts' Code tab environments with those of
        ``source`` (default: the ``desktop.envSource`` setting)."""
        from claude_swap import desktop_envs

        return desktop_envs.sync(self, identifiers, all_accounts, source)

    # -- shared state ------------------------------------------------------

    def sync_shared_state(self, data_dir: Path, number: str | None = None) -> None:
        """Link (or unlink) the stock profile's per-account state into
        ``data_dir`` according to ``desktop.shareSessions``, then sync every
        account's session index (``sync_session_index``).

        Only called while no window uses ``data_dir``: merging moves files
        out from under a running app. With sharing on, a real directory the
        profile accumulated is merged into the stock copy first (identical
        files dropped, differing ones set aside under ``history-conflicts/``,
        nothing lost), then replaced by a link; a link elsewhere is
        repointed. With sharing off, a link is removed and the app grows a
        private directory again. A volume that takes no link keeps the
        profile private. What a repointed link led to is not
        merged: it was another stock profile's copy, not this profile's
        own, and other windows may still be linked to it. It is named, so
        nothing stops being listed without a word.
        """
        if self.platform != Platform.MACOS:
            return
        share = self._sharing()
        stock = default_user_data_dir()
        if share:
            self._mkdir_private(stock)
            if not can_junction(data_dir, stock):
                print(dimmed(
                    f"  not sharing sessions: {data_dir} takes no directory link"
                ))
                return
        for name in SHARED_STATE_ITEMS:
            dest = data_dir / name
            src = stock / name
            if not share:
                if is_link(dest):
                    remove_link(dest)
                continue
            if is_link(dest):
                if link_points_at(dest, src):
                    continue
                try:
                    left = any(dest.iterdir())
                except (FileNotFoundError, NotADirectoryError):
                    left = False  # the link led nowhere
                except OSError:
                    left = True  # not knowing is not empty
                if left:
                    print(dimmed(
                        f"  {name} is now shared from {src}; what "
                        f"{os.path.realpath(dest)} holds stays there"
                    ))
                remove_link(dest)
            elif dest.is_dir():
                # The stock app rewrites its archived lists while it is open.
                union = not self._window_open(stock, stock)
                if not self._merge_aside(src, dest, f"desktop-{data_dir.name}", name, union):
                    continue
                print(dimmed(f"  merged the profile's {name} into {src}"))
            elif dest.exists():
                dest.unlink()
            try:
                self._mkdir_private(src)
                make_dir_link(src, dest)
            except OSError as exc:
                print(dimmed(f"  not sharing {name}: {exc}"))
        if share:
            self.sync_session_index()
        elif number is not None:
            own = self._index_dir(stock / SESSION_INDEX, number)
            if own is not None and is_link(own):
                remove_link(own)

    def _index_dir(self, root: Path, number: str) -> Path | None:
        """``<root>/<account uuid>/<org uuid>`` for a stored account: the
        org cswap stored for it, else the only org the app made a directory
        for. None when either is unknown."""
        data = self.switcher._get_sequence_data() or {}
        record = data.get("accounts", {}).get(number, {})
        account = str(record.get("uuid", "") or "")
        if not account:
            return None
        org = str(record.get("organizationUuid", "") or "")
        if not org:
            try:
                orgs = [d.name for d in (root / account).iterdir() if d.is_dir()]
            except OSError:
                return None
            if len(orgs) != 1:
                return None
            org = orgs[0]
        return root / account / org

    def sync_session_index(self) -> int:
        """Copy Code tab session records between every account's index so
        each window lists the same sessions (``desktop_index.sync``), then
        the worktree registries and side-session notes, so a session resumed
        in another window keeps its worktree and its side sessions' notes.

        Covers the account the stock app is signed in as and every account
        whose profile exists; returns how many files changed. Does nothing
        with ``desktop.shareSessions`` off or off macOS.
        """
        from claude_swap import desktop_index

        if self.platform != Platform.MACOS or not self._sharing():
            return 0
        stock = default_user_data_dir()
        root = stock / SESSION_INDEX
        try:
            signed_in = stock_account_uuid(stock, strict=True)
            stock_known = True
        except SessionError:
            signed_in, stock_known = None, False
        accounts = (self.switcher._get_sequence_data() or {}).get("accounts", {})
        dirs = []
        for number, record in sorted(accounts.items()):
            path = self._index_dir(root, number)
            if path is None:
                continue
            own = self.data_dir(number, record.get("email", ""))
            if record.get("uuid") == signed_in:
                profile = stock
            elif own.is_dir():
                profile = own
            else:
                continue
            dirs.append((path, profile, own))
        profiles = desktop.desktop_root(self.switcher.backup_dir)
        windows = [stock] + sorted(
            d for d in (profiles.iterdir() if profiles.is_dir() else []) if d.is_dir()
        )
        if len(windows) < 2:
            return 0
        state = profiles / SESSION_SYNC_STATE
        changes = 0

        def open_windows() -> dict[Path, bool]:
            return {w: self._window_open(w, stock) for w in windows}

        try:
            # One lock for the whole pass, taken before the windows are
            # looked at: what another sync or ``open`` did while this one
            # waited is then already in what it reads.
            with desktop_index.lock(state):
                live = open_windows()
                if len(dirs) >= 2:
                    scratch = [w / desktop_index.SCRATCH for w in windows]
                    # The stock app and the account's own window both save
                    # into the index of the account they are signed in as;
                    # with its account unknown the stock app may be saving
                    # into any of them.
                    anywhere = live[stock] and not stock_known
                    changes += desktop_index.sync(
                        [
                            desktop_index.IndexDir(
                                path, profile,
                                live[profile] or live.get(own, False) or anywhere,
                            )
                            for path, profile, own in dirs
                        ],
                        scratch, state,
                    )
                leased = desktop_index.leases([path for path, _, _ in dirs])
                # Read again: the records above can take a while, and a
                # window opened meanwhile has loaded its registry.
                live = open_windows()

                def per_window(name: str) -> list[desktop_index.WindowFile]:
                    return [desktop_index.WindowFile(w / name, live[w]) for w in windows]

                changes += desktop_index.sync_worktrees(
                    per_window(desktop_index.WORKTREE_REGISTRY), leased
                )
                changes += desktop_index.sync_notes(per_window(desktop_index.SIDE_NOTES))
        except (OSError, LockError) as exc:
            print(dimmed(f"  not syncing Code tab sessions: {exc}"))
        return changes

    def _sharing(self) -> bool:
        from claude_swap.settings import load_desktop_settings

        return load_desktop_settings(self.switcher.backup_dir).share_sessions

    def _window_open(self, window: Path, stock: Path) -> bool:
        """Is a window open on the profile ``window``? The session sync
        only adds files to an open window's profile. A process listing that
        failed reads as open, which costs a late copy and never a lost
        save."""
        try:
            if window != stock:
                return bool(running_pids(window, self.platform, strict=True))
            return any(
                stock_instance_running(app, self.platform, strict=True)
                for app in stock_apps()
            )
        except SessionError:
            return True

    def _merge_aside(
        self, src: Path, dest: Path, label: str, name: str, union: bool = True
    ) -> bool:
        """``_merge_into`` with differing files kept under a fresh run
        directory in quarantine; False (and said so) when it failed."""
        # The time, for reading, plus a random suffix, so two merges in the
        # same second never share a directory.
        run = f"{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}"
        conflicts = self.switcher.backup_dir / QUARANTINE_DIRNAME / label / run
        try:
            set_aside = self._merge_into(src, dest, conflicts, union)
        except OSError as exc:
            print(dimmed(f"  not sharing {name}: merging {dest} failed ({exc})"))
            return False
        if set_aside:
            print(dimmed(
                f"  {set_aside} file(s) in {name} differed from the shared "
                f"copy; kept under {conflicts}"
            ))
        return True

    @classmethod
    def _merge_into(cls, src: Path, dest: Path, conflicts: Path, union: bool = True) -> int:
        """Move the profile's own directory at ``dest`` into ``src``.

        File by file. A file that already exists under ``src`` is dropped
        only when both copies are byte-identical; archived-session lists
        are unioned, unless ``union`` is off because a window may be
        rewriting the one under ``src``. A list set aside instead is not
        merged later and need not be: it is the app's hint of which records
        to skip reading at start (Desktop 18.35363.2), and a record it does
        not name is read and carries ``isArchived`` itself. Any other
        differing copy is moved to
        ``conflicts/<dest.name>/<relative path>``, so the stock copy is
        never overwritten and the profile's copy is never lost. ``dest`` is
        removed once empty; an OSError propagates and leaves the remaining
        files in place for the next try. Returns how many files were set
        aside.

        Not ``SessionManager``'s history merge: that one decides between two
        Claude Code transcripts by their timestamps and by which sessions are
        live in ``~/.claude``, neither of which means anything for the
        desktop app's state files.
        """
        set_aside = 0
        cls._mkdir_private(src)
        for path in sorted(dest.rglob("*"), reverse=True):
            rel = path.relative_to(dest)
            target = src / rel
            if path.is_dir() and not is_link(path):
                path.rmdir()  # children already moved (reverse walk)
                continue
            if target.exists():
                if filecmp.cmp(str(path), str(target), shallow=False):
                    path.unlink()
                    continue
                if union and cls._union_archived(path, target):
                    path.unlink()
                    continue
                target = conflicts / dest.name / rel
                set_aside += 1
            cls._mkdir_private(target.parent)
            shutil.move(str(path), str(target))
        dest.rmdir()
        return set_aside

    @staticmethod
    def _union_archived(path: Path, target: Path) -> bool:
        """Write the union of two ``archived-sessions.idx`` files
        (``{"v": 1, "archived": [session ids]}``) into ``target``, so a
        session archived in either account stays archived. False for any
        other file, or one in another shape."""
        if path.name != "archived-sessions.idx":
            return False
        try:
            mine = json.loads(path.read_text(encoding="utf-8"))
            theirs = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not all(
            isinstance(d, dict)
            and d.get("v") == 1
            and isinstance(d.get("archived"), list)
            and all(isinstance(i, str) for i in d["archived"])
            for d in (mine, theirs)
        ):
            return False
        merged = dict(theirs)
        merged["archived"] = sorted(set(theirs["archived"]) | set(mine["archived"]))
        atomic_write_text(target, json.dumps(merged, separators=(",", ":")))
        return True

    @staticmethod
    def _mkdir_private(path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(path, 0o700)

def other_account_note(
    switcher: ClaudeAccountSwitcher, email: str, last_account: str
) -> str:
    """The sentence for a window whose last sign-in was another account
    (``last_account`` as ``desktop_last_account`` gives it)."""
    who = (
        "an account cswap does not manage" if last_account == "other"
        else f"Account-{last_account} "
        f"({switcher.account_identity(last_account)['email']})"
    )
    return (
        f"Last signed in as {who}, not {email}. Sign out in that window "
        "and sign in again to change it."
    )
