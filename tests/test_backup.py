"""Tests for backup creation / listing / pruning and the pre-migration hook."""
import datetime as dt
import os
import sqlite3
import time
from contextlib import closing

import pytest

from wattracker import backup, db, restore_backup
from wattracker.config import db_path
from wattracker.timeutil import utc_now


def _make_backup(reason, ts):
    """Write a valid-looking backup file directly, with a chosen timestamp."""
    name = f"wattracker-{ts.strftime('%Y%m%d-%H%M%S')}-{reason}.db"
    path = os.path.join(backup.backups_dir(), name)
    with open(path, "wb") as f:
        f.write(b"x" * 16)
    return path


def test_create_backup_copies_live_data():
    db.init_db()
    uid = db.create_user("alice", "hash")
    path = backup.create_backup("manual")
    assert os.path.exists(path)
    assert os.path.basename(path).startswith("wattracker-")
    assert path.endswith("-manual.db")
    # The snapshot is a real, queryable copy holding the live row.
    conn = sqlite3.connect(path)
    try:
        row = conn.execute(
            "SELECT username FROM users WHERE id=?", (uid,)
        ).fetchone()
    finally:
        conn.close()
    assert row[0] == "alice"


@pytest.mark.parametrize("copy", ["create_backup", "snapshot", "restore"])
def test_backup_source_checkpoints_durably(monkeypatch, copy):
    """Closing the last connection checkpoints the live file; see db.connect."""
    db.init_db()
    chosen = backup.create_backup("daily") if copy == "restore" else None
    connect, seen = sqlite3.connect, []

    class Source(sqlite3.Connection):
        def backup(self, target, **options):
            name = self.execute("PRAGMA database_list").fetchone()[2]
            if os.path.samefile(name, db_path()):
                seen.append(self.execute("PRAGMA checkpoint_fullfsync").fetchone()[0])
            super().backup(target, **options)

    monkeypatch.setattr(
        sqlite3, "connect", lambda *args, **kw: connect(*args, factory=Source, **kw),
    )
    if copy == "create_backup":
        backup.create_backup("manual")
    elif copy == "snapshot":
        with closing(sqlite3.connect(db_path())) as src:
            backup.snapshot(src, db_path(), "manual")
    else:
        index = [b["path"] for b in backup.list_backups()].index(chosen) + 1
        assert restore_backup.main(
            ["--restore", str(index)], server_check=lambda: (False, ""),
        ) == 0
    assert seen == [1]


def test_create_backup_rejects_unknown_reason():
    db.init_db()
    with pytest.raises(ValueError):
        backup.create_backup("whatever")


def test_list_backups_newest_first_and_ignores_junk():
    db.init_db()
    base = dt.datetime(2026, 1, 1, 12, 0, 0)
    _make_backup("manual", base)
    _make_backup("daily", base + dt.timedelta(hours=1))
    # Junk files that must not appear in the listing.
    d = backup.backups_dir()
    open(os.path.join(d, "notes.txt"), "w").close()
    open(os.path.join(d, "wattracker-bad.db"), "w").close()
    listed = backup.list_backups()
    assert len(listed) == 2
    assert listed[0]["reason"] == "daily"  # newest first
    assert listed[1]["reason"] == "manual"
    assert all("size" in b and b["size"] >= 0 for b in listed)


def test_prune_keeps_cap_per_reason():
    db.init_db()
    base = dt.datetime(2026, 1, 1, 0, 0, 0)
    # daily cap is 10, manual cap is 5.
    for i in range(13):
        _make_backup("daily", base + dt.timedelta(minutes=i))
    for i in range(8):
        _make_backup("manual", base + dt.timedelta(hours=i))
    backup.prune()
    listed = backup.list_backups()
    dailies = [b for b in listed if b["reason"] == "daily"]
    manuals = [b for b in listed if b["reason"] == "manual"]
    assert len(dailies) == backup.RETENTION["daily"] == 10
    assert len(manuals) == backup.RETENTION["manual"] == 5
    # The survivors are the newest ones.
    assert dailies[0]["timestamp"] == base + dt.timedelta(minutes=12)


def test_create_backup_runs_prune():
    db.init_db()
    base = dt.datetime(2025, 1, 1, 0, 0, 0)
    for i in range(5):  # manual cap is 5, already full with old files
        _make_backup("manual", base + dt.timedelta(minutes=i))
    # A real create pushes to 6, then prune drops back to 5.
    backup.create_backup("manual")
    manuals = [b for b in backup.list_backups() if b["reason"] == "manual"]
    assert len(manuals) == 5
    # The freshly-created (real, now) one survived; an old placeholder was culled.
    assert manuals[0]["timestamp"].year == utc_now().year


def test_create_daily_if_due_at_most_once_per_day():
    db.init_db()
    first = backup.create_daily_if_due()
    assert first is not None
    # A second call moments later must not create another daily backup.
    assert backup.create_daily_if_due() is None
    dailies = [b for b in backup.list_backups() if b["reason"] == "daily"]
    assert len(dailies) == 1
    # But once the existing one is > 23h old, a new one is due.
    now_later = utc_now() + dt.timedelta(hours=24)
    assert backup.create_daily_if_due(now=now_later) is not None
    dailies = [b for b in backup.list_backups() if b["reason"] == "daily"]
    assert len(dailies) == 2


# ---------------------------------------------------- leftover temporary files
TEMP = ".wattracker-backup-abcdefgh.tmp"


def _write(path, age=3700):
    """A file last changed ``age`` seconds ago."""
    with open(path, "wb") as f:
        f.write(b"kept?")
    os.utime(path, (time.time() - age,) * 2)


def _left(*known):
    """Names in the backup folder, without finished backups and ``known``."""
    listed = {b["name"] for b in backup.list_backups()}
    return set(os.listdir(backup.backups_dir())) - listed - set(known)


def test_cleanup_deletes_only_old_generated_temp_files():
    db.init_db()
    folder = backup.backups_dir()
    for name in (TEMP, TEMP + "-journal", ".wattracker-backup-0_z9y8x7.tmp"):
        _write(os.path.join(folder, name))
    kept = {
        ".wattracker-backup-ijklmnop.tmp": 3500,  # may still be in use
        ".wattracker-backup-ijklmnop.tmp-journal": 3500,
        ".wattracker-backup-recovery.db": 3700,
        ".wattracker-backup-recovery.tmp.db": 3700,
        ".wattracker-backup-old.tmp": 3700,
        ".wattracker-backup-QRSTUVWX.tmp": 3700,
        ".wattracker-backup-qrstuvwx.tmp-wal": 3700,
        ".wattracker-backup-qrstuvwx.tmp.bak": 3700,
        ".wattracker-restore-abcdefgh.tmp": 3700,
        "my.wattracker-backup-abcdefgh.tmp": 3700,
    }
    for name, age in kept.items():
        _write(os.path.join(folder, name), age)
    backup.create_backup("manual")
    assert _left() == set(kept)


def test_cleanup_skips_a_folder_and_a_symlink(tmp_path, monkeypatch):
    db.init_db()
    path = os.path.join(backup.backups_dir(), TEMP)
    tried = []
    real_remove = os.remove

    def remove(path):
        tried.append(path)
        real_remove(path)

    monkeypatch.setattr(backup.os, "remove", remove)
    os.mkdir(path)
    os.utime(path, (time.time() - 3700,) * 2)
    backup.create_backup("manual")
    os.rmdir(path)
    if os.name != "nt":  # symlinks need privileges there
        _write(tmp_path / "elsewhere")
        os.symlink(tmp_path / "elsewhere", path)
        os.utime(path, (time.time() - 3700,) * 2, follow_symlinks=False)
        backup.create_backup("manual")
        assert os.path.islink(path)
    assert tried == []


@pytest.mark.parametrize("configured", [True, False])
def test_cleanup_spares_the_source_db_in_the_backup_folder(configured, monkeypatch):
    path = os.path.join(backup.backups_dir(), TEMP)
    other = ".wattracker-backup-ijklmnop.tmp"
    if configured:
        monkeypatch.setenv("WATTRACKER_DB", path)
    db.init_db(path)
    with closing(db.connect(path)) as conn:
        conn.execute(
            "INSERT INTO users (username, password_hash, created) "
            "VALUES ('alice', 'hash', '2026-01-01')"
        )
        conn.commit()
    os.utime(path, (time.time() - 3700,) * 2)
    _write(os.path.join(backup.backups_dir(), other))
    made = backup.create_backup("manual", None if configured else path)
    assert _left(TEMP + "-wal", TEMP + "-shm") == {TEMP}
    for each in (path, made):
        with closing(sqlite3.connect(each)) as conn:
            assert conn.execute("SELECT username FROM users").fetchall() == [
                ("alice",)
            ]


@pytest.mark.parametrize("given", ["configured", "passed in"])
@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
def test_cleanup_spares_a_db_and_its_sidecars_by_any_name(
    suffix, given, tmp_path, monkeypatch
):
    """The names need not look alike: what counts is the file they lead to."""
    known = str(tmp_path / "known.db")
    if given == "configured":
        monkeypatch.setenv("WATTRACKER_DB", known)
    folder = backup.backups_dir()
    _write(os.path.join(folder, TEMP))
    os.link(os.path.join(folder, TEMP), known + suffix)
    _write(os.path.join(folder, ".wattracker-backup-ijklmnop.tmp"))
    databases = [tmp_path / "known.db"] if given == "passed in" else []
    backup.remove_stale_temp(folder, ".wattracker-backup-", *databases)
    assert os.listdir(folder) == [TEMP]


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges")
@pytest.mark.parametrize("beside", ["link", "target"])
@pytest.mark.parametrize("given", ["configured", "passed in"])
def test_cleanup_spares_a_journal_beside_a_symlinked_db(
    given, beside, tmp_path, monkeypatch
):
    """Neither the link nor its target need exist."""
    folder = backup.backups_dir()
    known, target = str(tmp_path / "known.db"), os.path.join(folder, TEMP)
    if beside == "link":
        known, target = target, known
    os.symlink(target, known)
    if given == "configured":
        monkeypatch.setenv("WATTRACKER_DB", known)
    _write(os.path.join(folder, TEMP + "-journal"))
    databases = [known] if given == "passed in" else []
    backup.remove_stale_temp(folder, ".wattracker-backup-", *databases)
    assert TEMP + "-journal" in os.listdir(folder)


@pytest.mark.parametrize("spelling", ["other case", "symlinked folder"])
def test_cleanup_spares_the_db_however_its_path_is_spelled(
    spelling, tmp_path, monkeypatch
):
    folder = backup.backups_dir()
    path = os.path.join(folder, TEMP)
    _write(path)
    if spelling == "other case":
        known = os.path.join(folder, TEMP.upper())
        if not os.path.exists(known):
            pytest.skip("the filesystem is case-sensitive")
    else:
        if os.name == "nt":
            pytest.skip("symlinks need privileges")
        os.symlink(folder, tmp_path / "way round")
        known = str(tmp_path / "way round" / TEMP)
    monkeypatch.setenv("WATTRACKER_DB", known)
    backup.remove_stale_temp(folder, ".wattracker-backup-")
    assert os.path.exists(path)


def test_cleanup_deletes_nothing_when_it_cannot_find_the_db(monkeypatch):
    folder = backup.backups_dir()
    _write(os.path.join(folder, TEMP))
    real_stat = os.stat

    def refuse(path, *args, **kwargs):
        if path == db_path():
            raise PermissionError("simulated")
        return real_stat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(backup.os, "stat", refuse)
        backup.remove_stale_temp(folder, ".wattracker-backup-")
    assert os.listdir(folder) == [TEMP]
    backup.remove_stale_temp(folder, ".wattracker-backup-")
    assert os.listdir(folder) == []


# ------------------------------------------------------- pre-migration hook
def _make_old_db(path, version):
    """A minimal DB stamped at an older, migratable schema version."""
    conn = sqlite3.connect(path)
    try:
        conn.executescript(db._SCHEMA)
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
    finally:
        conn.close()


def test_pre_migration_backup_fires_on_upgrade(monkeypatch):
    path = db_path()
    _make_old_db(path, db.SCHEMA_VERSION - 1)
    db.init_db()
    reasons = [b["reason"] for b in backup.list_backups()]
    assert "pre-migration" in reasons
    # And the DB was actually migrated up to current.
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    finally:
        conn.close()


def test_pre_migration_backup_failure_aborts_migration(monkeypatch):
    path = db_path()
    _make_old_db(path, db.SCHEMA_VERSION - 1)

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(backup, "create_backup", boom)
    with pytest.raises(OSError):
        db.init_db()
    # Migration must NOT have proceeded: version is unchanged.
    conn = sqlite3.connect(path)
    try:
        assert (
            conn.execute("PRAGMA user_version").fetchone()[0]
            == db.SCHEMA_VERSION - 1
        )
    finally:
        conn.close()


def test_fresh_db_skips_pre_migration_backup():
    # No existing DB file -> version 0 -> fresh create, no backup taken.
    db.init_db()
    assert [b for b in backup.list_backups() if b["reason"] == "pre-migration"] == []
