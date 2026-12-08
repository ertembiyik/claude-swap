"""Keep every account's Code tab session index in step.

Claude Desktop lists ``claude-code-sessions/<account uuid>/<org uuid>/``
for the signed-in account only, and refuses to save into that directory
when it is a link: it opens it with ``O_NOFOLLOW`` (Desktop 7.37095), so a
linked directory fails every save with ``ENOTDIR``. Each account therefore
keeps a real directory, and ``sync`` copies session records between them:
the newest copy of each ``local_*.json`` wins, a record deleted from one
directory is deleted from the rest, and every copy gets its ``originCwd``
filed under its own window's "No folder" (``claim_origin``).

A window reads the index only at start, so a copy lands in another window
the next time that window opens.

The app takes no lock a sync could share, so a file it may be saving is
never replaced or removed. While a window is open (``live``) its files only
gain what is missing, by an exclusive create that cannot land on a save;
replacing and deleting there wait for a sync that finds the window closed.
A copy keeps the modification time of the version it copies, so the time
it was made never outranks a later save.

Whether a window is open is read under the lock every sync holds. A window
that starts after that read is not seen: a record it saves between the
check of that record and its replacement is overwritten.

The worktree registry and side-session notes are per window too:
``sync_worktrees`` and ``sync_notes`` share them the same way, so a session
resumed in another window keeps its worktree, and with it its scratchpad
and folder grants.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import stat
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from claude_swap.fsutil import (
    atomic_write_text,
    is_link,
    make_dir_link,
    remove_link,
    replace_with_retry,
)
from claude_swap.locking import FileLock

RECORD_PREFIX = "local_"
RECORD_SUFFIX = ".json"
# The app's hint of which records are archived; it rebuilds a missing one.
ARCHIVED_HINT = "archived-sessions.idx"
SCRATCH = "scratch-workspaces"
WORKTREE_REGISTRY = "git-worktrees.json"
SIDE_NOTES = "side-session-notes"


@dataclass(frozen=True)
class IndexDir:
    """An account's session index, the profile whose window lists it, and
    whether that window is open."""

    path: Path
    profile: Path
    live: bool = False


@dataclass(frozen=True)
class WindowFile:
    """A file or directory one window keeps, and whether that window is open."""

    path: Path
    live: bool = False


def _dump(record: dict) -> str:
    return json.dumps(record, separators=(",", ":"), ensure_ascii=False)


def _parse(raw: str) -> dict | None:
    """The record, only when it round-trips byte for byte, so a rewrite
    changes nothing else in the app's file."""
    try:
        record = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(record, dict) or _dump(record) != raw:
        return None
    return record


def claim_origin(origin: str, profile: Path, scratch_roots: list[Path]) -> str | None:
    """``originCwd`` filed under ``profile``'s "No folder", or None to keep it.

    The app files a session there only when ``originCwd`` lies, as a string,
    under its own ``<profile>/scratch-workspaces/``. For a folder under
    another profile's ``scratch-workspaces/<acct>/<org>/<dir>`` this links
    ``<profile>/scratch-workspaces/<acct>/<org>/<dir>`` to the real folder
    and returns the path through the link.
    """
    own = profile / SCRATCH
    if origin.startswith(str(own) + os.sep):
        return None
    for root in scratch_roots:
        prefix = str(root) + os.sep
        if root == own or not origin.startswith(prefix):
            continue
        parts = origin[len(prefix):].split(os.sep)
        if len(parts) < 3 or not all(parts[:3]):
            return None
        real = os.path.realpath(os.path.join(prefix, *parts[:3]))
        if not os.path.isdir(real):
            return None
        link = own.joinpath(*parts[:3])
        if is_link(link) or link.exists():
            if os.path.realpath(link) != real:
                return None
        else:
            link.parent.mkdir(parents=True, exist_ok=True)
            make_dir_link(real, link)
        return str(own.joinpath(*parts))
    return None


def _fingerprint(path: Path) -> tuple[str, int] | None:
    """``mtime_ns:size`` and mtime of ``path``; None only when it is gone,
    any other failure aborts the sync."""
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return f"{st.st_mtime_ns}:{st.st_size}", st.st_mtime_ns


def _listing(path: Path) -> dict[str, tuple[str, int]]:
    # Raises when unreadable: an empty listing would read as every record deleted.
    found = {}
    for name in os.listdir(path):
        if name.startswith(RECORD_PREFIX) and name.endswith(RECORD_SUFFIX):
            fp = _fingerprint(path / name)
            if fp is not None:
                found[name] = fp
    return found


def _read_as(path: Path, fingerprint: str) -> str | None:
    """The text of ``path`` while it is still the version ``fingerprint``
    names, else None."""
    try:
        # newline="": the app's line ends are copied as they are.
        with open(path, encoding="utf-8", newline="") as f:
            raw = f.read()
    except (OSError, UnicodeDecodeError):
        return None
    fp = _fingerprint(path)
    return raw if fp is not None and fp[0] == fingerprint else None


def _stamp(st: os.stat_result) -> str:
    return f"{st.st_mtime_ns}:{st.st_size}"


def _drop(tmp: str) -> None:
    """Remove the temp file a new record was linked from, so the record does
    not stay a file with two names. Retried: on Windows a scanner can hold a
    fresh file open for a few milliseconds."""
    delay = 0.002
    for _ in range(8):
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(delay)
            delay = min(delay * 2, 0.25)
        else:
            return


def _install(tmp: str, target: Path, expected: str | None) -> bool:
    """Move the finished ``tmp`` to ``target`` only while ``target`` is
    still the version ``expected`` names (None: absent). False when it is
    not, or when it cannot be done safely; ``tmp`` is then left for the
    caller to remove.

    An absent target is created through a hard link, which fails when the
    name exists, so it never lands on a file made meanwhile; on a
    filesystem without hard links nothing is created. A replacement is a
    check and a rename. A save can still land between the two, which is
    why callers replace only files no open window saves.
    """
    if expected is None:
        try:
            os.link(tmp, target)
        except OSError:
            return False
        _drop(tmp)
        return True
    now = _fingerprint(target)
    if now is None or now[0] != expected:
        return False
    replace_with_retry(tmp, target)
    return True


def _publish(
    target: Path, text: str, expected: str | None, mtime_ns: int | None = None
) -> str | None:
    """Write ``text`` to ``target`` through a temp file and ``_install``,
    dated ``mtime_ns`` when given. Returns the fingerprint written, or None
    when it skipped or failed."""
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f"{target.name}.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if mtime_ns is not None:
            os.utime(tmp, ns=(mtime_ns, mtime_ns))
        # Read back: a filesystem may round the time it was given.
        written = _stamp(os.stat(tmp))
        if _install(tmp, target, expected):
            return written
    except OSError:
        pass
    if tmp is not None:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
    return None


def ensure_real_dir(path: Path) -> None:
    """Make ``path`` a real directory, replacing a link an earlier release
    put there; what the link led to stays where it is and syncs back in."""
    if is_link(path):
        remove_link(path)
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(path, 0o700)


def lock(state_file: Path) -> FileLock:
    """The lock a caller holds around a sync, and around reading which
    windows are open for it."""
    return FileLock(state_file.with_suffix(".lock"))


def _load_state(state_file: Path) -> tuple[dict[str, dict[str, str]], set[str]]:
    """What the last sync stored: per directory the version of each record,
    and the records it left partial. Empty when there is no file yet, and
    for whatever in the file is not in that shape: nothing else would ever
    rewrite it, and an empty history only brings back a record deleted
    since, it removes nothing. Any other failure to read it raises OSError,
    since the next read may succeed and a deletion must not be undone
    meanwhile."""
    try:
        raw = state_file.read_bytes()
    except FileNotFoundError:
        return {}, set()
    try:
        state = json.loads(raw.decode("utf-8"))
    except ValueError:
        return {}, set()
    dirs = state.get("dirs") if isinstance(state, dict) else None
    partial = state.get("partial") if isinstance(state, dict) else None
    return (
        {k: v for k, v in dirs.items() if isinstance(v, dict)} if isinstance(dirs, dict) else {},
        {n for n in partial if isinstance(n, str)} if isinstance(partial, list) else set(),
    )


def sync(dirs: list[IndexDir], scratch_roots: list[Path], state_file: Path) -> int:
    """Bring every directory in ``dirs`` to the same set of records;
    returns how many files it wrote or removed. Raises OSError, changing
    nothing, when a directory cannot be listed or ``state_file`` cannot be
    read. The caller holds ``lock(state_file)``.

    ``state_file`` remembers, per directory, the version of each record the
    last sync saw or wrote. That tells a record deleted in one window from
    one new to another, and lets an unchanged record skip being read. A
    record whose newest version did not reach every directory is listed as
    ``partial`` so the next sync retries it: one a ``live`` directory holds
    in another version, or still holds after a delete, waits there for its
    window to close.
    """
    seen, was_partial = _load_state(state_file)
    for d in dirs:
        ensure_real_dir(d.path)
    now = {str(d.path): _listing(d.path) for d in dirs}
    synced = {key: dict(seen.get(key, {})) for key in now}
    changes = 0
    touched: set[str] = set()

    deleted = {
        name
        for key, before in seen.items() if key in now
        for name in before if name not in now[key]
    }
    pending: set[str] = set()
    for name in deleted:
        gone = [key for key in now if name not in now[key]]
        # A copy saved since the last sync outlives the delete and undoes
        # it: the copies below then take that version, also where an open
        # window still holds the one that was deleted.
        if any(
            name in now[key] and seen.get(key, {}).get(name) != now[key][name][0]
            for key in now
        ):
            for key in gone:
                synced[key].pop(name, None)
            continue
        for d in dirs:
            key = str(d.path)
            fp = now[key].get(name)
            if fp is None:
                continue
            if d.live or _fingerprint(d.path / name) != fp:
                pending.add(name)
                continue
            try:
                (d.path / name).unlink()
            except OSError:
                pending.add(name)
                continue
            del now[key][name]
            synced[key].pop(name, None)
            touched.add(key)
            changes += 1
        if name not in pending:
            for key in gone:
                synced[key].pop(name, None)

    names = set().union(*(set(v) for v in now.values())) - pending
    partial = was_partial & pending
    for name in sorted(names):
        copies = {k: v[name] for k, v in now.items() if name in v}
        if name not in was_partial and len(copies) == len(dirs) and all(
            seen.get(k, {}).get(name) == fp[0] for k, fp in copies.items()
        ):
            continue
        partial.add(name)
        # What this sync saw is recorded where nothing lands too: only a
        # save made after it undoes a delete.
        for key, fp in copies.items():
            synced[key][name] = fp[0]
        winner_key = max(copies, key=lambda k: copies[k][1])
        # Nothing can land while every other copy sits in an open window.
        if all(
            d.live and str(d.path) in copies
            for d in dirs if str(d.path) != winner_key
        ):
            continue
        raw = _read_as(Path(winner_key) / name, copies[winner_key][0])
        if raw is None:
            continue
        record = _parse(raw)
        landed: dict[str, str] = {}
        for d in dirs:
            key = str(d.path)
            target = d.path / name
            text = raw
            if record is not None and isinstance(record.get("originCwd"), str):
                try:
                    origin = claim_origin(record["originCwd"], d.profile, scratch_roots)
                except OSError:
                    origin = None
                if origin is not None:
                    text = _dump({**record, "originCwd": origin})
            expected = copies[key][0] if key in copies else None
            if expected is not None:
                current = raw if key == winner_key else _read_as(target, expected)
                if current == text:
                    landed[key] = expected
                    continue
                if d.live:
                    continue
            fp = _publish(target, text, expected, copies[winner_key][1])
            if fp is None:
                continue
            landed[key] = fp
            touched.add(key)
            changes += 1
        # Each copy that landed is recorded even when another did not,
        # so a delete of any of them is still told from a new record.
        for key, fp in landed.items():
            synced[key][name] = fp
        if len(landed) == len(dirs):
            partial.discard(name)

    # An open window keeps its hint: it rewrites it from memory, and a
    # record the hint does not name is read in full at the next start.
    closed = {str(d.path) for d in dirs if not d.live}
    for key in touched & closed:
        with contextlib.suppress(OSError):
            (Path(key) / ARCHIVED_HINT).unlink()
    atomic_write_text(
        state_file, json.dumps({"dirs": synced, "partial": sorted(partial)})
    )
    return changes


# Record path -> (fingerprint, what ``leases`` read from that version).
# Records run to megabytes and a menu bar refresh asks every time.
_LEASES: dict[str, tuple[str, tuple[str, str] | None]] = {}


def _lease(path: Path) -> tuple[str, str] | None:
    """The worktree a record leases and its session; None when it leases
    none. Raises OSError when the record cannot be read."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None
    if not isinstance(record, dict) or record.get("isArchived"):
        return None
    worktree, session = record.get("worktreeName"), record.get("sessionId")
    if isinstance(worktree, str) and isinstance(session, str) and worktree:
        return worktree, session
    return None


def leases(indexes: list[Path]) -> dict[str, str]:
    """Worktree name -> the session whose record is in it, for every live
    session in ``indexes``. Where they hold a record in different versions,
    as they do until its copies have all landed, the newest speaks: an
    older one may still lease a worktree the session has since left. A
    record is read again only once it changed; one that could not be read
    is left out and read again next time."""
    newest: dict[str, tuple[int, Path, str]] = {}
    for index in indexes:
        try:
            listing = _listing(index)
        except FileNotFoundError:
            continue  # an account the app has not saved a session for yet
        for name, (fingerprint, mtime) in listing.items():
            if name not in newest or mtime > newest[name][0]:
                newest[name] = (mtime, index / name, fingerprint)
    found = {}
    for _, path, fingerprint in newest.values():
        cached = _LEASES.get(str(path))
        if cached is None or cached[0] != fingerprint:
            try:
                cached = _LEASES[str(path)] = (fingerprint, _lease(path))
            except OSError:
                _LEASES.pop(str(path), None)
                continue
        if cached[1] is not None:
            found[cached[1][0]] = cached[1][1]
    return found


def sync_worktrees(registries: list[WindowFile], leased: dict[str, str]) -> int:
    """Give every window's worktree registry the worktrees the others made.

    Each window keeps its own ``git-worktrees.json``; a session resumed in a
    window whose registry does not lease it its worktree gets a fresh one,
    so its working folder, scratchpad and folder grants all move. A missing
    entry is copied in, and a session's current worktree (``leased``, from
    the shared index) takes the copy that leases it to that session. Every
    other entry a registry has stays as the app wrote it. Returns how many
    registries changed.

    The app (Desktop 18.35363.2) loads the registry once, keeps it in memory
    and writes all of it back, so an open window's registry is left alone.
    A window that has none yet gets one holding the entries and the newest
    ``schemaVersion`` of the others; the keys it leaves out
    (``untrackedDirGc``, ``pendingTombstones``) the app reads with a default.
    The caller holds ``lock``.
    """
    loaded: dict[Path, dict] = {}
    # Registries this sync may write, by the version to replace (None: create).
    writable: dict[Path, str | None] = {}
    versions = []
    for registry in registries:
        path = registry.path
        fp = _fingerprint(path)
        if fp is None:
            if path.parent.is_dir() and not os.path.lexists(path):
                loaded[path] = {"worktrees": {}}
                writable[path] = None
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or not isinstance(data.get("worktrees"), dict):
            continue
        loaded[path] = data
        if not registry.live:
            writable[path] = fp[0]
        if isinstance(data.get("schemaVersion"), int):
            versions.append(data["schemaVersion"])
    changes = 0
    for path, expected in writable.items():
        data = loaded[path]
        merged = dict(data["worktrees"])
        for other, other_data in loaded.items():
            if other == path:
                continue
            for name, entry in other_data["worktrees"].items():
                if not isinstance(entry, dict) or not os.path.isdir(str(entry.get("path", ""))):
                    continue
                mine = merged.get(name)
                lessee = leased.get(name)
                if mine is None or (
                    lessee is not None
                    and entry.get("leasedBy") == lessee
                    and isinstance(mine, dict)
                    and mine.get("leasedBy") != lessee
                ):
                    merged[name] = entry
        if merged == data["worktrees"]:
            continue
        new = {**data, "worktrees": merged}
        if expected is None and versions:
            new = {"schemaVersion": max(versions), **new}
        text = json.dumps(new, indent="\t", ensure_ascii=False)
        if _publish(path, text, expected) is not None:
            changes += 1
    return changes


def sync_notes(dirs: list[WindowFile]) -> int:
    """Copy side-session notes between windows: every file reaches every
    directory, the newest copy of a path winning. Nothing is deleted, and an
    open window's directory only gains the notes it lacks. A note that
    cannot be copied is skipped; the rest still are. Returns how many files
    it wrote. The caller holds ``lock``."""
    newest: dict[Path, tuple[int, Path]] = {}
    for window in dirs:
        root = window.path
        for top, _, names in os.walk(root):
            for name in names:
                src = Path(top) / name
                try:
                    st = src.lstat()
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                rel = src.relative_to(root)
                if rel not in newest or st.st_mtime_ns > newest[rel][0]:
                    newest[rel] = (st.st_mtime_ns, src)
    changes = 0
    for rel, (mtime, src) in sorted(newest.items()):
        for window in dirs:
            target = window.path / rel
            tmp = None
            try:
                try:
                    st = target.lstat()
                except FileNotFoundError:
                    expected = None
                else:
                    if st.st_mtime_ns >= mtime or window.live:
                        continue
                    expected = _stamp(st)
                target.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp = tempfile.mkstemp(
                    dir=target.parent, prefix=f"{target.name}.", suffix=".tmp"
                )
                os.close(fd)
                shutil.copy2(src, tmp)
                # Still the version chosen: a newer save is the next sync's.
                if src.lstat().st_mtime_ns == mtime and _install(tmp, target, expected):
                    changes += 1
                    continue
            except OSError:
                pass
            if tmp is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
    return changes
