"""Every account's Claude Desktop window at once: open, quit, restart.

``desktop.py`` opens one account's window on a data folder of its own. This
module works on several of them for ``cswap desktop`` with more than one
account or ``--all``, ``--quit`` and ``--restart``, and for the menu bar,
which runs the same actions. Opening still goes through
:func:`desktop.open_window`; a window is closed by its processes, found by
the ``--user-data-dir`` token on their command lines (``app_profiles``).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from claude_swap import desktop
from claude_swap.app_profiles import main_pids, quit_instance, running_pids, wait_closed
from claude_swap.exceptions import AccountNotFoundError, ClaudeSwitchError
from claude_swap.printer import accent, dimmed, error, muted, warning

if TYPE_CHECKING:
    from claude_swap.switcher import ClaudeAccountSwitcher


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
        """The data folder the account's window runs on."""
        return self.data_dir(number, email)

    def window_pids(self, data_dir: Path) -> list[int]:
        return running_pids(data_dir, self.platform)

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
            if quit_instance(data_dir, platform=self.platform):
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
            if quit_instance(data_dir, platform=self.platform):
                if not wait_closed(data_dir, platform=self.platform):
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
