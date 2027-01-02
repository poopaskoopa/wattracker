"""First-class backup of the live SQLite database.

Two real incidents wiped the live DB (stale long-lived server processes re-running
``init_db`` against a future-schema database). Recovery was only possible because
ad-hoc manual copies happened to exist. This module makes copies happen
automatically (before every migration, and once a day) and keeps a bounded
history so restores are always available.

Backups live in ``<data_dir>/backups/`` and are named
``wattracker-YYYYMMDD-HHMMSS-<reason>.db``. Copies are taken with
``sqlite3.Connection.backup()`` -- an online, WAL-safe snapshot that captures
committed data still sitting in the -wal file (a plain file copy would miss it).

Restore is deliberately NOT here (see ``wattracker.restore_backup``): restoring
under a running server corrupts the DB, so it is an offline CLI only.
"""
from __future__ import annotations

import datetime as _dt
import logging
import os
import re
import sqlite3
import stat
import tempfile
import time
from typing import Callable, Dict, List, Optional

from .config import app_data_dir, db_path
from .config import _restrict  # owner-only chmod (POSIX) / ACL (Windows)
from .timeutil import utc_now

_log = logging.getLogger(__name__)

# Recognised backup reasons and how many of each to keep. "daily" and
# "pre-migration" are the safety-critical automatic classes, so they retain a
# deeper history; the user-triggered "manual" and the "pre-restore" snapshots
# taken by the restore CLI keep fewer.
RETENTION: Dict[str, int] = {
    "daily": 10,
    "manual": 5,
    "pre-migration": 10,
    "pre-restore": 5,
}

_FILENAME_RE = re.compile(
    r"^wattracker-(\d{8})-(\d{6})-(daily|manual|pre-migration|pre-restore)\.db$"
)
_TS_FMT = "%Y%m%d-%H%M%S"
_TEMP_PREFIX = ".wattracker-backup-"


def backups_dir() -> str:
    """The directory holding backup files, created on demand."""
    d = os.path.join(app_data_dir(), "backups")
    os.makedirs(d, mode=0o700, exist_ok=True)
    _restrict(d, 0o700, once=True)  # makedirs mode is umask-masked; enforce owner-only.
    return d


def _parse(name: str) -> "Optional[tuple[_dt.datetime, str]]":
    m = _FILENAME_RE.match(name)
    if not m:
        return None
    date_s, time_s, reason = m.groups()
    try:
        ts = _dt.datetime.strptime(f"{date_s}-{time_s}", _TS_FMT)
    except ValueError:
        return None
    return ts, reason


def create_backup(reason: str, src_path: Optional[str] = None) -> str:
    """Take an online snapshot of the live DB, returning the backup file path.

    ``reason`` must be one of ``RETENTION``'s keys. The copy is made with
    SQLite's backup API so WAL-resident committed data is included. ``prune`` is
    run afterward to enforce the per-reason retention caps.
    """
    _check_reason(reason)
    src_path = src_path or db_path()
    src = sqlite3.connect(src_path)
    try:
        dest = snapshot(src, src_path, reason)
    finally:
        src.close()
    prune()
    return dest


def _check_reason(reason: str) -> None:
    if reason not in RETENTION:
        raise ValueError(
            f"unknown backup reason {reason!r}; expected one of "
            f"{sorted(RETENTION)}"
        )


def snapshot(
    src: sqlite3.Connection,
    src_path: str,
    reason: str,
    progress: Optional[Callable[[int, int, int], object]] = None,
) -> str:
    """Copy ``src`` into a new backup file and return its path. Does not prune.

    ``src_path`` is the file that ``src`` has open; the cleanup must not delete it.
    The copy is written under a temporary name that ``list_backups`` ignores and
    renamed once complete, so an interrupted copy is never offered for restore.
    ``progress`` is passed on to ``sqlite3.Connection.backup``.
    """
    _check_reason(reason)
    when = utc_now()
    folder = backups_dir()
    remove_stale_temp(folder, _TEMP_PREFIX, src_path)
    fd, temp = tempfile.mkstemp(prefix=_TEMP_PREFIX, suffix=".tmp", dir=folder)
    os.close(fd)
    try:
        # Closing the last connection checkpoints the live file; see db.connect.
        src.execute("PRAGMA checkpoint_fullfsync=ON")
        dst = sqlite3.connect(temp)
        try:
            src.backup(dst, progress=progress)
        finally:
            dst.close()
        # A backup is a full copy of the DB (password hashes, encrypted creds) -
        # keep it owner-only.
        _restrict(temp, 0o600)
        # A same-second collision (e.g. two backups within one second) would
        # otherwise overwrite; bump the timestamp forward a second until the
        # name is free so every backup stays a distinct, pattern-parseable file.
        while True:
            dest = os.path.join(
                folder, f"wattracker-{when.strftime(_TS_FMT)}-{reason}.db"
            )
            if not os.path.exists(dest):
                break
            when += _dt.timedelta(seconds=1)
        os.rename(temp, dest)
    except BaseException:
        for path in (temp, temp + "-journal"):
            try:
                os.remove(path)
            except OSError:
                pass
        raise
    return dest


def remove_stale_temp(folder: str, prefix: str, *databases: str) -> None:
    """Delete temp files that a killed run left in ``folder``.

    Only regular files named as ``mkstemp`` does with ``prefix`` and ".tmp", and
    the journals SQLite keeps beside them. Only ones untouched for an hour: a
    younger one may belong to a backup or restore that is still running.

    A database can have such a name too. The app's own, those in ``databases``
    and the files SQLite keeps beside them are never deleted.
    """
    temp_name = re.compile(re.escape(prefix) + r"[a-z0-9_]{8}\.tmp(-journal)?")
    keep = [
        base + suffix
        for database in (db_path(), *databases)
        for base in (os.fspath(database), os.path.realpath(database))
        for suffix in ("", "-wal", "-shm", "-journal")
    ]
    for name in os.listdir(folder):
        if not temp_name.fullmatch(name):
            continue
        path = os.path.join(folder, name)
        try:
            found = os.lstat(path)
            if (
                stat.S_ISREG(found.st_mode)
                and time.time() - found.st_mtime > 3600
                and not any(_is_at(found, k) for k in keep)
            ):
                os.remove(path)
        except OSError:
            pass


def _is_at(found: os.stat_result, path: str) -> bool:
    """Whether ``path`` leads to the file ``found``. ``OSError`` if unknown.

    Asks the filesystem, since one file can go by paths that differ in case or
    lead through a symlink.
    """
    try:
        return os.path.samestat(found, os.stat(path))
    except FileNotFoundError:
        return False


def list_backups() -> List[dict]:
    """All recognised backups, newest first.

    Each entry: ``{"path", "name", "timestamp" (datetime), "reason", "size"}``.
    Files that do not match the naming pattern are ignored.
    """
    d = backups_dir()
    out: List[dict] = []
    for name in os.listdir(d):
        parsed = _parse(name)
        if parsed is None:
            continue
        ts, reason = parsed
        path = os.path.join(d, name)
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        out.append(
            {
                "path": path,
                "name": name,
                "timestamp": ts,
                "reason": reason,
                "size": size,
            }
        )
    out.sort(key=lambda b: (b["timestamp"], b["name"]), reverse=True)
    return out


def prune(*protect: Optional[str]) -> List[str]:
    """Enforce per-reason retention caps, deleting the oldest excess backups.

    ``protect`` are files this pass must not delete, whatever their age and
    however their path is spelled. They are only spared, not exempted: a later
    prune may still remove them. None is ignored.
    Returns the list of deleted paths.
    """
    by_reason: Dict[str, List[dict]] = {}
    for b in list_backups():  # already newest-first
        by_reason.setdefault(b["reason"], []).append(b)
    deleted: List[str] = []
    for reason, items in by_reason.items():
        keep = RETENTION.get(reason, 0)
        for b in items[keep:]:
            try:
                if any(p and _is_at(os.stat(b["path"]), p) for p in protect):
                    continue
                os.remove(b["path"])
                deleted.append(b["path"])
            except OSError:
                pass
    return deleted


def newest_backup(reason: str) -> Optional[dict]:
    """The most recent backup of a given reason, or None."""
    for b in list_backups():
        if b["reason"] == reason:
            return b
    return None


def create_daily_if_due(
    now: Optional[_dt.datetime] = None,
    max_age_hours: float = 23.0,
) -> Optional[str]:
    """Create a "daily" backup unless a recent one already exists.

    Returns the new backup path, or None if a daily backup younger than
    ``max_age_hours`` is already present. Called from the daily maintenance
    sweep, which may fire more than once a day.
    """
    now = now or utc_now()
    latest = newest_backup("daily")
    if latest is not None:
        age = now - latest["timestamp"]
        if age < _dt.timedelta(hours=max_age_hours):
            return None
    return create_backup("daily")
