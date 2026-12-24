"""Offline restore CLI: replace the live DB with one of its backups.

Usage:
    python -m wattracker.restore_backup                # list backups + usage
    python -m wattracker.restore_backup --restore N    # restore backup number N
    python -m wattracker.restore_backup N              # same, positional

Why offline only
----------------
SQLite in WAL mode keeps committed data across ``wattracker.db`` and its
``-wal`` sidecar. Swapping the main file out from under a running server leaves
the old -wal pointing at the wrong database and corrupts it. So this tool
REFUSES to run when a server appears to be up: it checks for a
``python -m wattracker`` process and for something accepting TCP on port 8000.

It also takes SQLite's exclusive lock on the live DB, which any other WAL
connection that has read the DB blocks, even an idle one. That is a second check,
not a replacement for stopping the server: the lock has to be released before the
file is replaced (Windows cannot replace an open file), so a program that opens
the DB in that short interval is not caught. Neither is a connection that was
opened but has never touched the DB, because it holds no lock.

Safety
------
The order below is what keeps the live DB intact if any step fails:

1. Copy the chosen backup to a temp file next to the live DB and check that copy
   (SQLite header + ``PRAGMA quick_check``). The backup itself is never opened.
2. Lock the live DB exclusively, or refuse because it is in use. The lock is held
   through step 3 and the fold in step 4, so no commit can land after the
   snapshot and be lost.
3. Take a ``pre-restore`` backup of the *current* DB, so a mistaken restore is
   itself reversible. Its pruning pass spares the chosen backup.
4. Fold the live ``-wal`` into the live DB, release the lock, then DELETE the
   ``-wal`` / ``-shm`` sidecars (they belong to the database being replaced and
   would otherwise re-apply its data on top of the restored file). Folding first
   means nothing is lost if step 5 never happens.
5. ``os.replace`` the temp file over ``wattracker.db`` in one atomic step.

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
import subprocess
import sys
import tempfile
from contextlib import closing, contextmanager
from typing import Callable, Iterator, List, Optional

from . import backup
from .config import _restrict, db_path, server_host, server_port
from .db import read_only_uri

# A callable returning (running: bool, why: str). Injectable so tests can force
# either verdict without a real server or process table.
ServerCheck = Callable[[], "tuple[bool, str]"]

# How long to wait for another connection to let go of the live DB. Long enough
# for a write in flight; an open app never lets go, so waiting longer is no help.
_LOCK_TIMEOUT_S = 5.0


class _DatabaseInUse(Exception):
    """Another connection has the live DB open."""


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
        if f.read(16) != b"SQLite format 3\0":
            raise sqlite3.DatabaseError("file is not a SQLite database")
    # Backups carry the WAL flag, and even a mode=ro open of one creates -wal
    # and -shm files. immutable=1 does not.
    uri = read_only_uri(dest) + "&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        rows = conn.execute("PRAGMA quick_check").fetchall()
    if rows != [("ok",)]:
        raise sqlite3.DatabaseError(f"quick_check failed: {rows[0][0]}")


@contextmanager
def _exclusive(live: str) -> Iterator[sqlite3.Connection]:
    """Hold ``live`` locked against every other connection, or raise.

    A checkpoint alone cannot tell that the DB is in use: with an empty -wal it
    reports success while other connections are still open. In exclusive locking
    mode the lock outlives the COMMIT and lasts until the connection closes. The
    lock shuts out this process too, so use the yielded connection for all
    access to the live DB.
    """
    with closing(
        sqlite3.connect(live, timeout=_LOCK_TIMEOUT_S, isolation_level=None)
    ) as conn:
        try:
            # Must come before the first read, which would take a shared lock.
            conn.execute("PRAGMA locking_mode=EXCLUSIVE")
            conn.execute("BEGIN EXCLUSIVE")
            conn.execute("COMMIT")
        except sqlite3.OperationalError as e:
            # The low byte is the primary code; the rest is an extended code.
            if e.sqlite_errorcode & 0xFF in (
                sqlite3.SQLITE_BUSY,
                sqlite3.SQLITE_LOCKED,
            ):
                raise _DatabaseInUse from e
            raise
        yield conn


def _fold_wal(conn: sqlite3.Connection) -> None:
    """Move everything committed in the -wal into the main database file."""
    if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
        raise _DatabaseInUse


def restore(index: int, server_check: Optional[ServerCheck] = None) -> int:
    """Restore the 1-based ``index`` backup over the live DB. Returns exit code."""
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
    # SQLite keeps the sidecars beside the real file, so resolve a symlinked DB
    # (os.replace would otherwise replace the link instead of the database).
    live = os.path.realpath(db_path())

    removed = []
    staged = None
    step = f"backup {chosen['name']} is not usable"
    try:
        # Same directory as the live DB: os.replace cannot cross filesystems.
        fd, staged = tempfile.mkstemp(
            prefix=".wattracker-restore-", suffix=".tmp", dir=os.path.dirname(live)
        )
        os.close(fd)
        _restrict(staged, 0o600)
        _stage(chosen["path"], staged)

        # Snapshot the current DB before clobbering it, so this restore is itself
        # reversible. If the live DB does not exist yet there is nothing to
        # snapshot. A damaged live DB can already fail at the lock.
        if os.path.exists(live):
            step = "pre-restore backup failed"
            with _exclusive(live) as conn:
                pre = backup.create_backup(
                    "pre-restore", protect=chosen["path"], src_conn=conn
                )
                print(f"Saved current database to {os.path.basename(pre)} first.")
                step = "could not replace the current database"
                _fold_wal(conn)
        step = "could not replace the current database"
        # The -wal/-shm sidecars belong to the DB being replaced; leaving them
        # would let SQLite re-apply the old data over the restored file. One that
        # cannot be removed therefore stops the restore.
        for suffix in ("-wal", "-shm"):
            side = live + suffix
            if os.path.exists(side):
                os.remove(side)
                removed.append(os.path.basename(side))
        os.replace(staged, live)
    except _DatabaseInUse:
        print(
            "Refusing to restore: the database is in use by another program.\n"
            "Quit WatTracker and stop any running WatTracker server, then try "
            "again.\nThe current database was not changed.",
            file=sys.stderr,
        )
        return 1
    except Exception as e:
        print(
            f"Refusing to restore: {step}: {e}\nThe current database was not changed.",
            file=sys.stderr,
        )
        return 1
    finally:
        if staged and os.path.exists(staged):
            try:
                os.remove(staged)
            except OSError:
                pass

    print(f"Restored {chosen['name']} -> {os.path.basename(live)}.")
    if removed:
        print(f"Removed stale sidecar file(s): {', '.join(removed)}.")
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
