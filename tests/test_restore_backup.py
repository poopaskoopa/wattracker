"""Tests for the offline restore CLI (wattracker.restore_backup)."""
import datetime as dt
import os
import sqlite3
import stat
from contextlib import closing

import pytest

from wattracker import backup, db, restore_backup
from wattracker.config import db_path


def _server_down():
    return (False, "")


def _server_up():
    return (True, "test says a server is running")


def _usernames(path):
    conn = sqlite3.connect(path)
    try:
        return {r[0] for r in conn.execute("SELECT username FROM users")}
    finally:
        conn.close()


def test_restore_round_trip_reverts_data(capsys):
    db.init_db()
    db.create_user("original", "hash")
    # Snapshot the state that has only "original".
    backup.create_backup("manual")
    # Now mutate the live DB.
    db.create_user("added_later", "hash")
    assert _usernames(db_path()) == {"original", "added_later"}

    rc = restore_backup.main(["--restore", "1"], server_check=_server_down)
    assert rc == 0
    # Data actually reverted: the later user is gone.
    assert _usernames(db_path()) == {"original"}


def test_restore_refuses_when_server_running(capsys):
    db.init_db()
    db.create_user("original", "hash")
    backup.create_backup("manual")
    db.create_user("added_later", "hash")

    rc = restore_backup.main(["--restore", "1"], server_check=_server_up)
    assert rc == 1
    # DB untouched because the restore was refused.
    assert _usernames(db_path()) == {"original", "added_later"}
    assert "Refusing to restore" in capsys.readouterr().err


def test_restore_creates_pre_restore_backup():
    db.init_db()
    db.create_user("original", "hash")
    backup.create_backup("manual")
    restore_backup.main(["--restore", "1"], server_check=_server_down)
    pre = [b for b in backup.list_backups() if b["reason"] == "pre-restore"]
    assert len(pre) == 1


def test_restore_removes_stale_wal_shm():
    db.init_db()
    db.create_user("original", "hash")
    backup.create_backup("manual")
    live = db_path()
    # Simulate leftover WAL sidecars from the running DB.
    for suffix in ("-wal", "-shm"):
        with open(live + suffix, "wb") as f:
            f.write(b"stale")
    restore_backup.main(["--restore", "1"], server_check=_server_down)
    assert not os.path.exists(live + "-wal")
    assert not os.path.exists(live + "-shm")


def test_no_args_lists_backups_and_usage(capsys):
    db.init_db()
    db.create_user("original", "hash")
    backup.create_backup("manual")
    rc = restore_backup.main([], server_check=_server_down)
    assert rc == 0
    out = capsys.readouterr()
    assert "Available backups" in out.out
    assert "[1]" in out.out
    assert "Usage" in out.err


def test_frozen_windows_usage_names_console_executable(monkeypatch, capsys):
    monkeypatch.setattr(restore_backup.sys, "platform", "win32")
    monkeypatch.setattr(restore_backup.sys, "frozen", True, raising=False)
    monkeypatch.setattr(
        restore_backup.sys,
        "executable",
        r"C:\Program Files\wattracker\wattracker-restore.exe",
    )
    restore_backup._usage()
    assert "wattracker-restore.exe --restore N" in capsys.readouterr().err


def test_out_of_range_index_errors(capsys):
    db.init_db()
    db.create_user("original", "hash")
    backup.create_backup("manual")
    rc = restore_backup.main(["--restore", "99"], server_check=_server_down)
    assert rc == 2
    assert "out of range" in capsys.readouterr().err


def test_non_numeric_index_errors(capsys):
    db.init_db()
    rc = restore_backup.main(["--restore", "abc"], server_check=_server_down)
    assert rc == 2
    assert "not a number" in capsys.readouterr().err


def test_server_probe_uses_configured_loopback_port(monkeypatch):
    seen = {}
    monkeypatch.setenv("WATTRACKER_HOST", "::1")
    monkeypatch.setenv("WATTRACKER_PORT", "9123")
    monkeypatch.setattr(restore_backup.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": "", "returncode": 1})())
    class Connection:
        def __enter__(self): return self
        def __exit__(self, *args): return None
    def connect(address, timeout):
        seen.update(address=address, timeout=timeout)
        raise OSError
    monkeypatch.setattr(restore_backup.socket, "create_connection", connect)
    assert restore_backup._server_running() == (False, "")
    assert seen["address"] == ("::1", 9123)


# ------------------------------------------------- the chosen backup survives
def _old_backup(reason, hours=0):
    """Snapshot the live DB under an old timestamp (bypassing prune)."""
    ts = dt.datetime(2020, 1, 1) + dt.timedelta(hours=hours)
    path = os.path.join(
        backup.backups_dir(), f"wattracker-{ts:%Y%m%d-%H%M%S}-{reason}.db"
    )
    with closing(sqlite3.connect(db_path())) as src:
        with closing(sqlite3.connect(path)) as dst:
            src.backup(dst)
    return path


def _index_of(path):
    return [b["path"] for b in backup.list_backups()].index(path) + 1


def _restore(path):
    return restore_backup.main(
        ["--restore", str(_index_of(path))], server_check=_server_down
    )


def _data_dir_files():
    return set(os.listdir(os.path.dirname(db_path())))


@pytest.mark.parametrize("reason", sorted(backup.RETENTION))
def test_restore_spares_chosen_backup_beyond_retention(reason):
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup(reason)
    db.create_user("added_later", "hash")
    # Fill the class with newer files, so the chosen one is next to be pruned.
    newer = [
        _old_backup(reason, hours=i + 1) for i in range(backup.RETENTION[reason])
    ]
    with open(chosen, "rb") as f:
        before = f.read()

    assert _restore(chosen) == 0

    assert _usernames(db_path()) == {"original"}
    with open(chosen, "rb") as f:
        assert f.read() == before
    # Retention is otherwise unchanged: only a pre-restore class gains a file,
    # so only there is the oldest unprotected backup pruned.
    assert os.path.exists(newer[0]) is (reason != "pre-restore")
    # The protection is for this restore only.
    assert chosen in backup.prune()


def test_restore_leaves_no_sidecars_beside_backup_or_live():
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    with open(chosen, "rb") as f:
        assert f.read(20)[18:20] == b"\x02\x02"  # the backup is WAL-mode
    before = _data_dir_files()
    assert _restore(chosen) == 0
    assert _data_dir_files() == before
    assert all(n.endswith(".db") for n in os.listdir(backup.backups_dir()))


# ------------------------------------------- a failure leaves the live DB alone
def _truncate(path):
    os.truncate(path, os.path.getsize(path) // 2)


def _scramble_pages(path):
    with open(path, "r+b") as f:
        f.seek(4096)
        f.write(b"\xff" * 4096 * 3)


def _wrong_freelist_count(path):
    """Damage quick_check reports as a result row instead of raising."""
    with open(path, "r+b") as f:
        f.seek(36)
        f.write((7).to_bytes(4, "big"))


def _not_sqlite(path):
    with open(path, "wb") as f:
        f.write(b"this is not a database\n" * 500)


def _empty(path):
    os.truncate(path, 0)


@pytest.mark.parametrize(
    "damage", [_truncate, _scramble_pages, _wrong_freelist_count, _not_sqlite, _empty]
)
def test_restore_rejects_unusable_backup_before_touching_anything(damage, capsys):
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    db.create_user("added_later", "hash")
    damage(chosen)
    with open(db_path(), "rb") as f:
        live_before = f.read()
    files_before = _data_dir_files()

    assert _restore(chosen) == 1

    assert "is not usable" in capsys.readouterr().err
    with open(db_path(), "rb") as f:
        assert f.read() == live_before
    assert _data_dir_files() == files_before
    assert [b["path"] for b in backup.list_backups()] == [chosen]


def test_failed_replace_keeps_live_db_including_wal_data(monkeypatch, capsys):
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    # An idle second connection stops SQLite folding the -wal on last close, so
    # "in_wal" exists only in the sidecar the restore is about to delete.
    holder = sqlite3.connect(db_path())
    try:
        holder.execute("PRAGMA wal_autocheckpoint=0")
        holder.execute("SELECT count(*) FROM users").fetchone()
        db.create_user("in_wal", "hash")
        assert os.path.getsize(db_path() + "-wal") > 0

        def boom(*a, **k):
            raise PermissionError("file is in use")

        monkeypatch.setattr(restore_backup.os, "replace", boom)
        assert _restore(chosen) == 1
        assert _usernames(db_path()) == {"original", "in_wal"}
    finally:
        holder.close()
    assert "was not changed" in capsys.readouterr().err
    assert os.path.exists(chosen)
    assert not [n for n in _data_dir_files() if n.startswith(".wattracker-restore")]


def test_restore_refuses_while_live_db_has_an_open_reader(monkeypatch, capsys):
    real_connect = sqlite3.connect
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    reader = real_connect(db_path())
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM users").fetchone()
        db.create_user("added_later", "hash")
        monkeypatch.setattr(
            restore_backup.sqlite3,
            "connect",
            lambda *a, **k: real_connect(*a, **{**k, "timeout": 0.1}),
        )
        assert _restore(chosen) == 1
        assert _usernames(db_path()) == {"original", "added_later"}
    finally:
        reader.close()
    assert "in use" in capsys.readouterr().err


def test_undeletable_sidecar_stops_the_restore(monkeypatch):
    """Windows refuses to delete an open -wal; restoring over it would corrupt."""
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    db.create_user("added_later", "hash")
    real_fold = restore_backup._fold_wal
    real_remove = os.remove
    wal = os.path.realpath(db_path()) + "-wal"

    def fold(live):
        real_fold(live)
        open(wal, "wb").close()

    def remove(path):
        if path == wal:
            raise PermissionError("in use")
        real_remove(path)

    monkeypatch.setattr(restore_backup, "_fold_wal", fold)
    monkeypatch.setattr(restore_backup.os, "remove", remove)
    assert _restore(chosen) == 1
    assert _usernames(db_path()) == {"original", "added_later"}


def test_live_db_is_only_ever_changed_by_an_atomic_replace(monkeypatch):
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    db.create_user("added_later", "hash")
    seen = {}
    real_replace = os.replace

    def replace(src, dst):
        seen["dirs"] = (os.path.dirname(src), os.path.dirname(dst))
        seen["live"] = _usernames(dst)
        seen["staged"] = _usernames(src)
        real_replace(src, dst)

    monkeypatch.setattr(restore_backup.os, "replace", replace)
    assert _restore(chosen) == 0
    assert seen["dirs"][0] == seen["dirs"][1]
    assert seen["live"] == {"original", "added_later"}
    assert seen["staged"] == {"original"}


def test_restore_into_a_missing_live_db():
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    os.remove(db_path())
    with open(db_path() + "-wal", "wb") as f:
        f.write(b"orphan")
    assert _restore(chosen) == 0
    assert not os.path.exists(db_path() + "-wal")
    assert _usernames(db_path()) == {"original"}


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_restored_db_is_owner_only():
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    os.chmod(chosen, 0o644)
    assert _restore(chosen) == 0
    assert stat.S_IMODE(os.stat(db_path()).st_mode) == 0o600


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges")
def test_restore_writes_through_a_symlinked_db(tmp_path):
    real = tmp_path / "elsewhere" / "real.db"
    real.parent.mkdir()
    link = db_path()
    os.symlink(real, link)
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    db.create_user("added_later", "hash")
    assert _restore(chosen) == 0
    assert os.path.islink(link)
    assert _usernames(real) == {"original"}
