"""Offline restore CLI: replace the live DB with one of its backups.

Usage:
    python -m wattracker.restore_backup                # list backups + usage
    python -m wattracker.restore_backup --restore N    # restore backup number N
    python -m wattracker.restore_backup N              # same, positional

Why offline only
----------------
A running server keeps state in memory that belongs to the old database, and its
code may be older than the restored schema. So this tool REFUSES to run when a
server appears to be up: it checks for a ``python -m wattracker`` process and for
something accepting TCP on port 8000. It also refuses when it cannot get SQLite's
exclusive lock on the live DB, which any other WAL connection that has read the
DB blocks, even an idle one. The lock is a second check, not a replacement for
stopping the server: a connection that was opened but has never touched the DB
holds no lock and goes unnoticed. It then simply reads the restored database,
unless the DB file was deleted or moved away after it was opened: it still has
the old file, and writing through it can corrupt the restored one.

Safety
------
The live DB is overwritten in place, by one SQLite transaction. It is
deliberately NOT replaced with ``os.replace``. A program that opens the DB while
the restore holds the lock waits with the old file already open; replacing the
file would leave it writing a ``-wal`` for the old file beside the new one, which
corrupts the restored DB. Writing in place keeps it one file, so whoever waited
sees the restored data. All-or-nothing then comes from SQLite's ``-wal``: until
the commit is on disk, reopening the DB finds the old data.

Whether there is a live DB is decided once, before anything else, and never
again. The steps below are for when there is one. If it goes away meanwhile, the
restore refuses: opening it does not create an empty one in its place.

A file with no tables at the start is taken for a DB that another program is just
creating: SQLite starts with an empty file, and WAL mode adds a header page before
the first table. If it has any once it is locked, the restore refuses and leaves
it alone. A DB that had tables at the start is not told apart from another one put
in its place meanwhile: whatever is there once it is locked is saved in step 3 and
then replaced.

1. Copy the chosen backup to a temp file next to the live DB and check that copy
   (SQLite header + ``PRAGMA quick_check``). The backup itself is never opened.
2. Lock the live DB exclusively, or refuse because it is in use, and fold its
   ``-wal`` into it. The lock is held through step 5, so no commit can land in
   between and be lost.
3. Take a ``pre-restore`` backup of the *current* DB, so a mistaken restore is
   itself reversible. If the restore then fails with the live DB unchanged, that
   backup is deleted again. Old ones are pruned only after a success, and never
   the chosen one, this new one, or the live DB itself if it is among them.
4. Write the checked copy over the live DB through the locked connection, with
   SQLite's backup API, in a single step.
5. Fold the ``-wal`` into the live DB and check the result.

If there was no live DB at the start, there is nothing to lock, and another
program may create one at any moment, even while the backup is being copied and
checked. So this path never overwrites or deletes a file it did not make. It
refuses, and leaves everything as it was, when:

* a ``-wal`` / ``-shm`` / ``-journal`` file is there. SQLite would apply it to the
  restored file, and it may be in use or hold the only copy of someone's data.
  The exception is Windows with an empty ``-wal``, which WatTracker itself leaves
  beside a relocated DB, and the ``-shm`` that goes with it, if that is an
  ordinary file. The ``-wal`` holds
  nothing, and nobody is using the pair, because Windows does not let a DB that
  SQLite has open be deleted or moved away.
* a DB has appeared since the start, whether or not it is still open. The temp
  file is hard-linked into place, which fails if the name is taken, however early
  or late that happened.
* the hard link fails otherwise, for example because the filesystem has none.
  There is no fallback: checking first and then replacing could lose a DB created
  between the two.

Schema note: restoring an OLDER-schema backup is fine -- ``init_db`` migrates it
forward on the next server start (and takes its own pre-migration backup first).
Restoring a NEWER-schema backup against older code makes ``init_db`` refuse to
touch it (the future-schema guard); update the code before starting the server.
"""
from __future__ import annotations

import os
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
from contextlib import closing, contextmanager
from typing import Callable, Iterator, List, Optional

from . import backup
from .config import _restrict, db_path, server_host, server_port
from .db import _restrict_db_files, read_only_uri

# A callable returning (running: bool, why: str). Injectable so tests can force
# either verdict without a real server or process table.
ServerCheck = Callable[[], "tuple[bool, str]"]

# How long to wait for another connection to let go of the live DB. Long enough
# for a write in flight; an open app never lets go, so waiting longer is no help.
_LOCK_TIMEOUT_S = 5.0

_TEMP_PREFIX = ".wattracker-restore-"

_MAGIC = b"SQLite format 3\0"  # what every non-empty SQLite database starts with


class _DatabaseInUse(Exception):
    """Another connection has the live DB open."""


class _NotInstalled(Exception):
    """The staged copy was not put in place. The message is for the operator."""


_CREATED_MEANWHILE = (
    "another program created a database during the restore.\n"
    "Quit that program and check its database before trying again. "
    "This restore did not change it."
)


def _server_running(port: Optional[int] = None) -> "tuple[bool, str]":
    """Best-effort detection of a live wattracker server.

    True if either a ``python -m wattracker`` process is found (pgrep) or
    something accepts a TCP connection on ``port``.
    """
    port = server_port() if port is None else port
    try:
        res = subprocess.run(
            ["pgrep", "-f", "--", "-m wattracker"],
            capture_output=True,
            text=True,
        )
        # pgrep exits 0 when at least one match is found. Exclude our own PID so
        # this very process (also "-m wattracker.restore_backup") never counts.
        pids = [
            p for p in res.stdout.split() if p.strip() and int(p) != os.getpid()
        ]
        if res.returncode == 0 and pids:
            return True, f"a wattracker process is running (pid {pids[0]})"
    except (OSError, ValueError):
        pass  # pgrep missing (non-unix) -> fall back to the port probe
    try:
        with socket.create_connection((server_host(), port), timeout=0.5):
            return True, f"something is listening on port {port}"
    except OSError:
        pass
    return False, ""


def _fmt_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    for unit, div in (("KB", 1024), ("MB", 1024**2), ("GB", 1024**3)):
        if n < div * 1024 or unit == "GB":
            return f"{n/div:.1f} {unit}"
    return f"{n} B"


def _print_list(backups: List[dict]) -> None:
    if not backups:
        print("No backups found.")
        return
    print("Available backups (newest first):")
    for i, b in enumerate(backups, start=1):
        ts = b["timestamp"].strftime("%Y-%m-%d %H:%M:%S")
        print(f"  [{i}] {ts}  {b['reason']:<13} {_fmt_size(b['size'])}")


def _usage() -> None:
    if getattr(sys, "frozen", False):
        prog = sys.executable.replace("\\", "/").rsplit("/", 1)[-1]
        if sys.platform == "win32" and prog.casefold() == "wattracker.exe":
            prog += " restore"
    else:
        prog = "python -m wattracker.restore_backup"
    print(
        f"\nUsage:\n"
        f"  {prog}                list backups\n"
        f"  {prog} --restore N    restore backup number N\n"
        f"  {prog} N              restore backup number N (positional)\n",
        file=sys.stderr,
    )


def _stage(src: str, dest: str) -> None:
    """Copy ``src`` over the existing ``dest``, flushed to disk, and verify it.

    Raises ``sqlite3.DatabaseError`` if the copy is not a sound SQLite database.
    """
    with open(src, "rb") as fin, open(dest, "wb") as fout:
        shutil.copyfileobj(fin, fout)
        fout.flush()
        os.fsync(fout.fileno())
    # SQLite accepts a zero-byte file as a valid empty database; we must not.
    with open(dest, "rb") as f:
        if f.read(16) != _MAGIC:
            raise sqlite3.DatabaseError("file is not a SQLite database")
    with closing(_open_staged(dest)) as conn:
        _quick_check(conn)


def _open_staged(path: str) -> sqlite3.Connection:
    # Backups carry the WAL flag, and even a mode=ro open of one creates -wal
    # and -shm files. immutable=1 does not.
    return sqlite3.connect(read_only_uri(path) + "&immutable=1", uri=True)


def _quick_check(conn: sqlite3.Connection) -> None:
    rows = conn.execute("PRAGMA quick_check").fetchall()
    if rows != [("ok",)]:
        raise sqlite3.DatabaseError(f"quick_check failed: {rows[0][0]}")


def _never_wait(status: int, remaining: int, total: int) -> None:
    """``Connection.backup`` progress hook: it would retry a locked DB forever."""
    if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        raise _DatabaseInUse


def _size(live: str) -> Optional[int]:
    """The size of ``live``, or None if there is none. ``OSError`` if unknown.

    ``os.path.exists`` would report any error as "not there".
    """
    try:
        return os.lstat(live).st_size
    except FileNotFoundError:
        return None


def _has_no_tables(live: str, size: int) -> bool:
    """Whether ``live``, of ``size`` bytes, is a DB without any tables yet.

    True for an empty file or a lone header page. Only reads bytes: opening the
    DB could change it. Anything doubtful is False, that is, an ordinary DB.
    """
    if size == 0:
        return True
    # First: a commit after this check is noticed once the DB is locked.
    if _wal_may_hold_data(live):
        return False
    try:
        with open(live, "rb") as f:
            page = f.read(65537)  # one more than the largest page
    except OSError:
        return False
    page_size = int.from_bytes(page[16:18], "big")
    return (
        page[:16] == _MAGIC
        and len(page) == (65536 if page_size == 1 else page_size)
        and page[28:32] == b"\0\0\0\1"  # the DB is one page long
        and page[100:101] == b"\x0d"  # which is the whole schema table
        and page[103:105] == b"\0\0"  # with no rows
    )


def _check_still_no_tables(live: str) -> None:
    """Raise if ``live``, which had no tables at the start, may have some now."""
    # First, because SQLite writes to the main file before it writes to a -wal.
    # So a -wal seen here beside a file that is empty below was left behind.
    wal_left = _wal_may_hold_data(live)
    size = os.path.getsize(live)
    if size == 0 and wal_left:  # SQLite would delete it on opening the empty file
        raise _sidecar_refusal(
            f"the database in {os.path.dirname(live)} is empty, but a file that "
            f"belongs to one is still there: {os.path.basename(live)}-wal."
        )
    if not _has_no_tables(live, size):
        raise _NotInstalled(_CREATED_MEANWHILE)


@contextmanager
def _exclusive(live: str, had_tables: bool = True) -> Iterator[sqlite3.Connection]:
    """Hold the existing ``live`` locked against every other connection, or raise.

    A checkpoint alone cannot tell that the DB is in use: with an empty -wal it
    reports success while other connections are still open. In exclusive locking
    mode the lock outlives the COMMIT and lasts until the connection closes. The
    lock shuts out this process too, so use the yielded connection for all
    access to the live DB.

    ``had_tables``: if False, ``live`` had none at the start, and must not now.
    """
    if not had_tables:
        # Before opening it, which could already fold or delete a -wal.
        _check_still_no_tables(live)
    # A plain connect would create a missing DB, and SQLite would then delete any
    # -wal beside it.
    uri = read_only_uri(live).replace("?mode=ro", "?mode=rw")
    with closing(
        sqlite3.connect(
            uri, uri=True, timeout=_LOCK_TIMEOUT_S, isolation_level=None
        )
    ) as conn:
        try:
            # Must come before the first read, which would take a shared lock.
            conn.execute("PRAGMA locking_mode=EXCLUSIVE")
            conn.execute("BEGIN EXCLUSIVE")
            # Nobody else can write from here on.
            if not had_tables and conn.execute(
                "SELECT 1 FROM sqlite_master LIMIT 1"
            ).fetchone():
                raise _NotInstalled(_CREATED_MEANWHILE)
            conn.execute("COMMIT")
        except sqlite3.OperationalError as e:
            # The low byte is the primary code; the rest is an extended code.
            if e.sqlite_errorcode & 0xFF in (
                sqlite3.SQLITE_BUSY,
                sqlite3.SQLITE_LOCKED,
            ):
                raise _DatabaseInUse from e
            raise
        # The app always uses WAL, so there is one journal mode to reason about.
        mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if mode != "wal":
            raise sqlite3.OperationalError(f"cannot use WAL mode (got {mode})")
        if os.name == "nt":
            # The whole database passes through the -wal, which exists by now.
            _restrict_db_files(live)
        # The new data must reach the disk before the old is overwritten.
        # Without fullfsync, macOS may leave it in the drive's cache.
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA fullfsync=ON")
        yield conn


def _check_page_size(new: sqlite3.Connection, conn: sqlite3.Connection) -> None:
    """SQLite cannot copy between page sizes into a WAL database.

    WatTracker never changes the page size, so this needs a foreign file.
    """
    theirs, ours = (c.execute("PRAGMA page_size").fetchone()[0] for c in (new, conn))
    if theirs != ours:
        raise sqlite3.DatabaseError(
            f"the backup has a different page size ({theirs}, not {ours}). Move "
            "the current database out of the data folder, then try again"
        )


def _fold_wal(conn: sqlite3.Connection) -> None:
    """Move everything committed in the -wal into the main database file."""
    if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
        raise sqlite3.OperationalError("the -wal file could not be folded in")


def _check_written(conn: sqlite3.Connection) -> None:
    """Fold the -wal into the restored DB and check what is on disk."""
    _fold_wal(conn)
    conn.execute("PRAGMA shrink_memory")  # so the check reads the file, not cache
    _quick_check(conn)


def _unused_wal_left(live: str) -> bool:
    """Whether ``live``, which is gone, left an empty -wal that nobody can use.

    Only if the -shm is absent or an ordinary file too: SQLite could not open
    the restored DB beside anything else.
    """
    if os.name != "nt":
        return False  # a program may still have the deleted DB open
    try:
        wal = os.lstat(live + "-wal")
        if not stat.S_ISREG(wal.st_mode) or wal.st_size:
            return False
        try:
            shm = os.lstat(live + "-shm")
        except FileNotFoundError:
            return True
        return stat.S_ISREG(shm.st_mode)
    except OSError:
        return False


def _check_no_sidecars(live: str) -> None:
    """Raise if any file that SQLite would apply to ``live`` exists."""
    found = []
    problem = None
    suffixes = ("-wal", "-shm", "-journal")
    for suffix in suffixes[2:] if _unused_wal_left(live) else suffixes:
        try:
            os.lstat(live + suffix)  # unlike exists(), sees a broken symlink
        except FileNotFoundError:
            continue
        except OSError as e:
            problem = f"could not check for files left over from a database: {e}"
            break
        found.append(os.path.basename(live + suffix))
    if found and not problem:
        problem = (
            f"there is no database in {os.path.dirname(live)}, but files that "
            f"belong to one are still there: {', '.join(found)}."
        )
    if problem:
        raise _sidecar_refusal(problem)


def _sidecar_refusal(problem: str) -> _NotInstalled:
    return _NotInstalled(
        f"{problem}\n"
        "Such files may still be in use, or hold data that is saved nowhere "
        "else, so do not delete them. Nothing was changed.\n"
        "Quit WatTracker, its server and any other program that uses this "
        "database. Then move these files, and the database if one has "
        "appeared since, together to a new folder. Keep them, and try again."
    )


def _install(staged: str, live: str) -> None:
    """Give ``staged`` the name ``live``, which did not exist, or raise.

    Never overwrites or deletes anything: see "If there is no live DB" above.
    """
    try:
        _check_no_sidecars(live)
        os.link(staged, live)
    except (_NotInstalled, OSError) as e:
        # Only words the refusal: nothing is done on the strength of this check.
        if isinstance(e, FileExistsError) or os.path.lexists(live):
            raise _NotInstalled(_CREATED_MEANWHILE) from e
        if isinstance(e, _NotInstalled):
            raise
        raise _NotInstalled(
            "the backup could not be put in place without risking another "
            f"program's database: {e}\n"
            "This step needs a drive that supports hard links. FAT, exFAT and "
            "some network drives do not. No database was created.\n"
            "Copy the whole data folder to a drive that does, such as this "
            "computer's main drive. Set WATTRACKER_DATA_DIR to the copy (and "
            "WATTRACKER_DB, if you use it), then try again. Keep it set when you "
            "start WatTracker."
        ) from e


def _wal_may_hold_data(live: str) -> bool:
    try:
        return os.path.getsize(live + "-wal") > 0
    except FileNotFoundError:
        return False
    except OSError:
        return True


def restore(index: int, server_check: Optional[ServerCheck] = None) -> int:
    """Restore the 1-based ``index`` backup over the live DB. Returns exit code."""
    # SQLite keeps the sidecars beside the real file, so resolve a symlinked DB.
    live = os.path.realpath(db_path())
    # Decided first and only here. A DB that appears later is not ours to replace.
    try:
        size = _size(live)
        had_tables = size is not None and not _has_no_tables(live, size)
    except OSError as e:
        print(
            f"Refusing to restore: could not check for a current database: {e}\n"
            "Nothing was changed.",
            file=sys.stderr,
        )
        return 1

    check = server_check or _server_running
    running, why = check()
    if running:
        print(
            f"Refusing to restore: {why}.\n"
            "Stop the wattracker server first, then re-run this command.",
            file=sys.stderr,
        )
        return 1

    backups = backup.list_backups()
    if not backups:
        print("No backups found; nothing to restore.", file=sys.stderr)
        return 1
    if index < 1 or index > len(backups):
        print(
            f"Error: backup number {index} is out of range (1-{len(backups)}).",
            file=sys.stderr,
        )
        return 2

    chosen = backups[index - 1]
    staged = None
    pre = None
    written = False
    step = f"backup {chosen['name']} is not usable"
    try:
        backup.remove_stale_temp(os.path.dirname(live), _TEMP_PREFIX, live)
        # Same directory as the live DB: _install cannot cross filesystems.
        fd, staged = tempfile.mkstemp(
            prefix=_TEMP_PREFIX, suffix=".tmp", dir=os.path.dirname(live)
        )
        os.close(fd)
        _restrict(staged, 0o600)
        _stage(chosen["path"], staged)

        if size is not None:
            # A damaged live DB can already fail at the lock.
            step = "pre-restore backup failed"
            with closing(_open_staged(staged)) as new, _exclusive(
                live, had_tables
            ) as conn:
                # Leaves the -wal empty, so anything in it after a failure can
                # only come from the failed write (see the handler below).
                _fold_wal(conn)
                pre = backup.snapshot(
                    conn, live, "pre-restore", progress=_never_wait
                )
                print(f"Saved current database to {os.path.basename(pre)} first.")
                step = "could not replace the current database"
                _check_page_size(new, conn)
                # All pages in one step, so in one transaction: a failure rolls
                # it back, and nobody can see or keep a partial copy.
                new.backup(conn, pages=-1, progress=_never_wait)
                written = True
                _check_written(conn)
        else:
            _install(staged, live)
    except _NotInstalled as e:
        print(f"Refusing to restore: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        if written:
            print(
                f"Error: the backup was written, but the final check failed: {e}\n"
                "The database it replaced is saved in your backups as "
                f"{os.path.basename(pre)}.",
                file=sys.stderr,
            )
            return 1
        # If the disk fails right after the commit record was written, the -wal may
        # hold the complete new database, and the next open would apply it.
        if pre and _wal_may_hold_data(live):
            print(
                f"Error: the restore failed, and may or may not have taken effect: {e}\n"
                "The previous database is saved in your backups as "
                f"{os.path.basename(pre)}.\n"
                "Do not open WatTracker yet. Check the disk and its free space, "
                "then list the backups and run the restore again.",
                file=sys.stderr,
            )
            return 1
        if pre:
            try:
                os.remove(pre)
                print(f"Removed {os.path.basename(pre)} again; it is not needed.")
            except OSError:
                pass
        if isinstance(e, _DatabaseInUse):
            print(
                "Refusing to restore: the database is in use by another program.\n"
                "Quit WatTracker and stop any running WatTracker server, then try "
                "again.\nThe current database was not changed.",
                file=sys.stderr,
            )
        else:
            print(
                f"Refusing to restore: {step}: {e}\n"
                "The current database was not changed.",
                file=sys.stderr,
            )
        return 1
    finally:
        if staged and os.path.exists(staged):
            try:
                os.remove(staged)
            except OSError:
                pass

    backup.prune(chosen["path"], pre, live)
    print(f"Restored {chosen['name']} -> {os.path.basename(live)}.")
    print(
        "On next server start the schema will be migrated forward if the backup "
        "is older. If it is NEWER than this code, init_db will refuse to start "
        "until you update wattracker."
    )
    return 0


def main(argv: "Optional[List[str]]" = None,
         server_check: Optional[ServerCheck] = None) -> int:
    args = sys.argv[1:] if argv is None else argv

    if not args:
        _print_list(backup.list_backups())
        _usage()
        return 0
    if args[0] in ("-h", "--help"):
        _usage()
        return 0

    if args[0] == "--restore":
        if len(args) != 2:
            print("Error: --restore needs a backup number.", file=sys.stderr)
            _usage()
            return 2
        num_s = args[1]
    elif len(args) == 1:
        num_s = args[0]
    else:
        _usage()
        return 2

    try:
        index = int(num_s)
    except ValueError:
        print(f"Error: {num_s!r} is not a number.", file=sys.stderr)
        _usage()
        return 2

    return restore(index, server_check=server_check)


if __name__ == "__main__":
    sys.exit(main())
