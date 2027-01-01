"""Tests for the offline restore CLI (wattracker.restore_backup)."""
import datetime as dt
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import closing, contextmanager

import pytest

from wattracker import backup, db, restore_backup
from wattracker.config import db_path


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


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


def _assert_sound(path):
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]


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


def test_restore_ignores_stale_wal_shm():
    db.init_db()
    db.create_user("original", "hash")
    backup.create_backup("manual")
    live = db_path()
    # Simulate leftover WAL sidecars from the running DB.
    for suffix in ("-wal", "-shm"):
        with open(live + suffix, "wb") as f:
            f.write(b"stale")
    rc = restore_backup.main(["--restore", "1"], server_check=_server_down)
    assert rc == 0
    # SQLite rebuilds a leftover -shm, so only a -wal could still do harm.
    assert not os.path.exists(live + "-wal")
    db.create_user("next_start", "hash")
    assert _usernames(live) == {"original", "next_start"}
    _assert_sound(live)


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


def test_restore_spares_its_own_snapshot_beyond_retention(monkeypatch, capsys):
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("pre-restore")
    for i in range(backup.RETENTION["pre-restore"]):
        _old_backup("pre-restore", hours=i + 1)
    db.create_user("added_later", "hash")
    with open(chosen, "rb") as f:
        chosen_bytes = f.read()
    before = {b["path"] for b in backup.list_backups()}
    monkeypatch.setattr(
        backup, "utc_now", lambda: dt.datetime(2019, 12, 31, 23, 59, 59)
    )

    assert _restore(chosen) == 0

    assert _usernames(db_path()) == {"original"}
    with open(chosen, "rb") as f:
        assert f.read() == chosen_bytes
    (pre,) = {b["path"] for b in backup.list_backups()} - before
    name = os.path.basename(pre)
    assert name == "wattracker-20191231-235959-pre-restore.db"
    assert f"Saved current database to {name} first.\n" in capsys.readouterr().out
    _assert_sound(pre)
    assert _usernames(pre) == {"original", "added_later"}
    # The protection is for this restore only.
    assert set(backup.prune()) == {chosen, pre}
    assert len(backup.list_backups()) == backup.RETENTION["pre-restore"]


@pytest.mark.parametrize(
    "folder", ["same", "other case", "symlinked", "link to the db"]
)
def test_restore_spares_a_live_db_in_the_backup_folder(folder, tmp_path, monkeypatch):
    """However its path is spelled, and also if only a link to it is there."""
    live = os.path.join(
        backup.backups_dir(), "wattracker-20190101-000000-manual.db"
    )
    monkeypatch.setenv("WATTRACKER_DB", live)
    data_dir = os.environ["WATTRACKER_DATA_DIR"]
    if folder == "other case":
        other = os.path.join(os.path.dirname(data_dir), "DATA")
        if not os.path.exists(other):
            pytest.skip("the filesystem is case-sensitive")
        monkeypatch.setenv("WATTRACKER_DATA_DIR", other)
    elif folder == "symlinked":
        if os.name == "nt":
            pytest.skip("symlinks need privileges")
        os.symlink(data_dir, tmp_path / "way round")
        monkeypatch.setenv("WATTRACKER_DATA_DIR", str(tmp_path / "way round"))
    elif folder == "link to the db":
        if os.name == "nt":
            pytest.skip("symlinks need privileges")
        os.symlink(tmp_path / "real.db", live)
    db.init_db()
    db.create_user("original", "hash")
    *_, chosen = history = [
        _old_backup("manual", hours=i)
        for i in range(backup.RETENTION["manual"] + 1)
    ]
    db.create_user("added_later", "hash")
    with open(chosen, "rb") as f:
        chosen_bytes = f.read()
    assert _index_of(chosen) == 1

    assert _restore(chosen) == 0

    assert os.path.exists(live)
    assert _usernames(live) == {"original"}
    _assert_sound(live)
    with open(chosen, "rb") as f:
        assert f.read() == chosen_bytes
    (pre,) = [b["path"] for b in backup.list_backups() if b["reason"] == "pre-restore"]
    assert _usernames(pre) == {"original", "added_later"}
    # The cap still applies to the others.
    assert [os.path.exists(p) for p in history] == [False] + [True] * 5
    # The protection is for this restore only.
    assert [os.path.basename(p) for p in backup.prune()] == [os.path.basename(live)]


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


def _python(code, *args):
    """Start ``code`` in another process, with the live DB path as argv[1]."""
    return subprocess.Popen(
        [sys.executable, "-c", code, db_path(), *args],
        cwd=REPO,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )


_ADD_USER = (
    "conn.execute('INSERT INTO users (username, password_hash, created) '"
    " 'VALUES (?, ?, ?)', ({name!r}, 'hash', '2026-01-01')); conn.commit()\n"
)


def _crash_with_user_in_wal(name):
    """Commit a user from a process that dies before folding its -wal."""
    child = _python(
        "import os, sqlite3, sys\n"
        "conn = sqlite3.connect(sys.argv[1])\n"
        + _ADD_USER.format(name=name)
        + "os._exit(0)\n"
    )
    child.communicate(timeout=30)
    assert child.returncode == 0
    # immutable=1 ignores the -wal, so this reads the main file alone.
    uri = db.read_only_uri(db_path()) + "&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        users = {r[0] for r in conn.execute("SELECT username FROM users")}
    assert name not in users


def _pad(rows=300):
    """Grow the live DB, so that writing it takes many pages."""
    with closing(sqlite3.connect(db_path())) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS pad (x BLOB)")
        conn.executemany(
            "INSERT INTO pad VALUES (?)", [(os.urandom(3000),) for _ in range(rows)]
        )
        conn.commit()


def _unpad():
    with closing(sqlite3.connect(db_path())) as conn:
        conn.execute("DROP TABLE pad")
        conn.commit()
        conn.execute("VACUUM")


def _restore_in_child(path, setup):
    """Run the restore in another process, after ``setup``; returns (rc, stderr)."""
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, signal, sys\n"
            "from wattracker import backup, restore_backup\n"
            + setup
            + "\nsys.exit(restore_backup.main(['--restore', sys.argv[1]],"
            " server_check=lambda: (False, '')))\n",
            str(_index_of(path)),
        ],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return child.returncode, child.stderr


# From the end of the snapshot on, no file may grow beyond {limit} bytes. With
# SIG_IGN the write fails with an I/O error; with SIG_DFL the process dies there.
_LIMIT_WRITES = """
import resource
real = backup.snapshot
def snapshot(*args, **kwargs):
    path = real(*args, **kwargs)
    signal.signal(signal.SIGXFSZ, signal.{action})
    hard = resource.getrlimit(resource.RLIMIT_FSIZE)[1]
    resource.setrlimit(resource.RLIMIT_FSIZE, ({limit}, hard))
    return path
backup.snapshot = snapshot
"""

posix_only = pytest.mark.skipif(os.name == "nt", reason="needs RLIMIT_FSIZE")


def test_full_disk_mid_write_keeps_live_db_including_wal_data(monkeypatch, capsys):
    db.init_db()
    db.create_user("original", "hash")
    _pad()
    chosen = _old_backup("daily")
    _unpad()
    _crash_with_user_in_wal("in_wal")
    real_exclusive = restore_backup._exclusive

    @contextmanager
    def exclusive(live, *args):
        with real_exclusive(live, *args) as conn:
            # As large as the DB is now: SQLite reports "full" part way through.
            conn.execute("PRAGMA max_page_count=1").fetchall()
            yield conn

    monkeypatch.setattr(restore_backup, "_exclusive", exclusive)
    files_before = _data_dir_files()
    assert _restore(chosen) == 1
    err = capsys.readouterr().err
    assert "could not replace the current database" in err
    assert "full" in err
    assert "was not changed" in err
    assert _usernames(db_path()) == {"original", "in_wal"}
    _assert_sound(db_path())
    assert _data_dir_files() <= files_before
    assert [b["path"] for b in backup.list_backups()] == [chosen]


@posix_only
@pytest.mark.parametrize("limit", [20_000, 500_000, 900_000])
def test_io_error_mid_write_keeps_live_db_including_wal_data(limit):
    db.init_db()
    db.create_user("original", "hash")
    _pad()
    chosen = _old_backup("daily")
    _crash_with_user_in_wal("in_wal")

    rc, err = _restore_in_child(
        chosen, _LIMIT_WRITES.format(action="SIG_IGN", limit=limit)
    )

    assert rc == 1
    assert "could not replace the current database: disk I/O error" in err
    assert "was not changed" in err
    assert _usernames(db_path()) == {"original", "in_wal"}
    _assert_sound(db_path())
    assert [b["path"] for b in backup.list_backups()] == [chosen]
    assert _restore(chosen) == 0
    assert _usernames(db_path()) == {"original"}


@posix_only
@pytest.mark.parametrize("limit", [20_000, 500_000, 900_000])
def test_killed_mid_write_keeps_the_old_db_including_wal_data(limit):
    db.init_db()
    db.create_user("original", "hash")
    _pad()
    chosen = _old_backup("daily")
    _crash_with_user_in_wal("in_wal")

    rc, _ = _restore_in_child(
        chosen, _LIMIT_WRITES.format(action="SIG_DFL", limit=limit)
    )

    assert rc < 0  # killed by the signal
    assert os.path.getsize(db_path() + "-wal") == limit  # partly written
    assert _usernames(db_path()) == {"original", "in_wal"}
    _assert_sound(db_path())
    newest = backup.list_backups()[0]
    assert newest["reason"] == "pre-restore"
    assert _usernames(newest["path"]) == {"original", "in_wal"}


@posix_only
def test_killed_after_the_commit_leaves_the_new_db():
    db.init_db()
    db.create_user("original", "hash")
    _pad()
    chosen = _old_backup("daily")
    db.create_user("added_later", "hash")
    rc, _ = _restore_in_child(
        chosen,
        "restore_backup._check_written ="
        " lambda conn: os.kill(os.getpid(), signal.SIGKILL)",
    )
    assert rc < 0
    assert os.path.getsize(db_path() + "-wal") > 0  # not folded in yet
    assert _usernames(db_path()) == {"original"}
    _assert_sound(db_path())


def test_failed_final_check_is_not_reported_as_unchanged(monkeypatch, capsys):
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    db.create_user("added_later", "hash")

    def fail(conn):
        raise sqlite3.DatabaseError("quick_check failed: simulated")

    monkeypatch.setattr(restore_backup, "_check_written", fail)
    assert _restore(chosen) == 1
    out, err = capsys.readouterr()
    pre = backup.list_backups()[0]
    assert "the final check failed: quick_check failed: simulated" in err
    assert pre["name"] in err
    assert "was not changed" not in err
    assert "Restored" not in out
    assert _usernames(pre["path"]) == {"original", "added_later"}


def test_final_check_reads_the_restored_file():
    """Damage on disk must not be hidden by pages still in the cache."""
    db.init_db()
    with restore_backup._exclusive(db_path()) as conn:
        conn.execute("CREATE TABLE extra (x)")
        restore_backup._check_written(conn)
        assert os.path.getsize(db_path() + "-wal") == 0  # folded in
        _scramble_pages(db_path())
        with pytest.raises(sqlite3.DatabaseError):
            restore_backup._check_written(conn)


def _fail_write(monkeypatch):
    def fail(*args):
        raise OSError("simulated")

    monkeypatch.setattr(restore_backup, "_check_page_size", fail)


def test_failed_restores_keep_the_pre_restore_history(monkeypatch):
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    history = [
        _old_backup("pre-restore", hours=i)
        for i in range(backup.RETENTION["pre-restore"])
    ]
    before = backup.list_backups()
    with monkeypatch.context() as m:
        _fail_write(m)
        for _ in range(backup.RETENTION["pre-restore"] + 1):
            assert _restore(chosen) == 1
            assert backup.list_backups() == before
    # A success still applies the cap.
    assert _restore(chosen) == 0
    assert [os.path.exists(p) for p in history] == [False, True, True, True, True]


def test_leftover_wal_is_reported_as_uncertain_and_keeps_the_snapshot(
    monkeypatch, capsys
):
    """After a disk failure the -wal may hold the complete restored DB."""
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    real_exclusive = restore_backup._exclusive

    @contextmanager
    def exclusive(live, *args):
        try:
            with real_exclusive(live, *args) as conn:
                yield conn
        finally:
            with open(live + "-wal", "wb") as f:
                f.write(b"left behind")

    monkeypatch.setattr(restore_backup, "_exclusive", exclusive)
    _fail_write(monkeypatch)
    assert _restore(chosen) == 1
    pre, daily = backup.list_backups()
    assert (pre["reason"], daily["path"]) == ("pre-restore", chosen)
    out, err = capsys.readouterr()
    assert err == (
        "Error: the restore failed, and may or may not have taken effect: simulated\n"
        f"The previous database is saved in your backups as {pre['name']}.\n"
        "Do not open WatTracker yet. Check the disk and its free space, "
        "then list the backups and run the restore again.\n"
    )
    assert "Removed" not in out


@posix_only
def test_kill_during_the_snapshot_leaves_no_listed_backup():
    db.init_db()
    db.create_user("original", "hash")
    _pad()
    chosen = _old_backup("daily")
    _crash_with_user_in_wal("in_wal")
    # The snapshot is the first file to grow after the lock is taken.
    rc, _ = _restore_in_child(
        chosen,
        "import resource\n"
        "real = backup.snapshot\n"
        "def snapshot(*args, **kwargs):\n"
        "    signal.signal(signal.SIGXFSZ, signal.SIG_DFL)\n"
        "    hard = resource.getrlimit(resource.RLIMIT_FSIZE)[1]\n"
        "    resource.setrlimit(resource.RLIMIT_FSIZE, (500_000, hard))\n"
        "    return real(*args, **kwargs)\n"
        "backup.snapshot = snapshot\n",
    )
    assert rc < 0
    assert [b["path"] for b in backup.list_backups()] == [chosen]
    assert _usernames(db_path()) == {"original", "in_wal"}

    folders = [backup.backups_dir(), os.path.dirname(os.path.realpath(db_path()))]

    def temp_files():
        return [
            os.path.join(folder, name)
            for folder in folders
            for name in os.listdir(folder)
            if name.startswith((".wattracker-backup-", ".wattracker-restore-"))
        ]

    left = temp_files()
    assert {os.path.dirname(path) for path in left} == set(folders)
    # They could belong to a run that is still going, so they stay for an hour.
    assert _restore(chosen) == 0
    assert set(temp_files()) == set(left)
    for path in left:
        os.utime(path, (time.time() - 3700,) * 2)
    assert _restore(chosen) == 0
    assert temp_files() == []


def test_failed_snapshot_leaves_nothing_behind(monkeypatch):
    db.init_db()

    def fail(*args):
        raise OSError("simulated")

    monkeypatch.setattr(backup, "_restrict", lambda path, mode, **kwargs: None)
    monkeypatch.setattr(backup.os, "rename", fail)
    with pytest.raises(OSError, match="simulated"):
        backup.create_backup("manual")
    assert os.listdir(backup.backups_dir()) == []


# ---------------------------------------------------- a live DB that is in use
IN_USE = (
    "Refusing to restore: the database is in use by another program.\n"
    "Quit WatTracker and stop any running WatTracker server, then try again.\n"
    "The current database was not changed.\n"
)


@pytest.fixture
def short_lock_wait(monkeypatch):
    monkeypatch.setattr(restore_backup, "_LOCK_TIMEOUT_S", 0.1)


@contextmanager
def _other_process(active):
    """Another process that has read the live DB and still has it open.

    ``active`` leaves its read transaction open. Yields a function that makes it
    commit the user "late" on that same connection.
    """
    child = _python(
        "import sqlite3, sys\n"
        "conn = sqlite3.connect(sys.argv[1])\n"
        + ("conn.execute('BEGIN')\n" if active else "")
        + "conn.execute('SELECT count(*) FROM users').fetchone()\n"
        "print('ready', flush=True)\n"
        "sys.stdin.readline()\n"
        "conn.rollback()\n"
        + _ADD_USER.format(name="late")
        + "print('committed', flush=True)\n"
    )

    def commit_late():
        out, _ = child.communicate("go\n", timeout=30)
        assert out == "committed\n"

    try:
        assert child.stdout.readline() == "ready\n"
        yield commit_late
    finally:
        child.kill()
        child.communicate()


@pytest.mark.parametrize(
    "active, newer_wal",
    [(True, False), (False, False), (True, True)],
    ids=["active-reader-empty-wal", "idle-reader", "active-reader-newer-wal"],
)
def test_restore_refuses_while_another_process_has_the_db_open(
    active, newer_wal, short_lock_wait, capsys
):
    """An empty -wal checkpoints cleanly even with readers, so a restore that
    trusted the checkpoint alone lost whatever they committed next."""
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    db.create_user("added_later", "hash")
    expected = {"original", "added_later", "late"}
    wal = db_path() + "-wal"
    with _other_process(active) as commit_late:
        if newer_wal:
            db.create_user("in_wal", "hash")
            expected.add("in_wal")
        assert (os.path.exists(wal) and os.path.getsize(wal) > 0) is newer_wal

        assert _restore(chosen) == 1
        assert capsys.readouterr().err == IN_USE
        commit_late()
    assert _usernames(db_path()) == expected


def test_restore_refuses_while_an_unused_app_connection_is_open(
    short_lock_wait, capsys
):
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    with closing(db.connect()):
        assert _restore(chosen) == 1
    assert capsys.readouterr().err == IN_USE
    # Once it is closed, the same restore goes through.
    assert _restore(chosen) == 0


def test_failed_lock_touches_nothing(short_lock_wait, monkeypatch, capsys):
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    touched = []
    real_remove, real_replace = os.remove, os.replace

    def remove(path):
        touched.append(path)
        real_remove(path)

    def replace(src, dst):
        touched.append(dst)
        real_replace(src, dst)

    with _other_process(active=True):
        db.create_user("in_wal", "hash")
        live = os.path.realpath(db_path())
        contents = {}
        for path in (live, live + "-wal"):
            with open(path, "rb") as f:
                contents[path] = f.read()
        files_before = _data_dir_files()
        monkeypatch.setattr(restore_backup.os, "remove", remove)
        monkeypatch.setattr(restore_backup.os, "replace", replace)

        assert _restore(chosen) == 1

        assert capsys.readouterr().err == IN_USE
        # Only the temp copy of the backup was cleaned up.
        assert [os.path.basename(p)[:20] for p in touched] == [
            ".wattracker-restore-"
        ]
        assert _data_dir_files() == files_before
        for path, before in contents.items():
            with open(path, "rb") as f:
                assert f.read() == before
        # Not even a pre-restore backup, which would shift the numbers.
        assert [b["path"] for b in backup.list_backups()] == [chosen]


@pytest.mark.parametrize(
    "code, in_use",
    [
        (sqlite3.SQLITE_BUSY, True),
        (sqlite3.SQLITE_BUSY_RECOVERY, True),
        (sqlite3.SQLITE_LOCKED, True),
        (sqlite3.SQLITE_LOCKED_SHAREDCACHE, True),
        (sqlite3.SQLITE_IOERR, False),
    ],
)
def test_only_busy_and_locked_are_reported_as_in_use(
    code, in_use, monkeypatch, capsys
):
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    db.create_user("added_later", "hash")
    real_connect = sqlite3.connect

    class FailsToLock(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql == "BEGIN EXCLUSIVE":
                error = sqlite3.OperationalError("simulated")
                error.sqlite_errorcode = code
                raise error
            return super().execute(sql, *args)

    with monkeypatch.context() as m:
        m.setattr(
            restore_backup.sqlite3,
            "connect",
            lambda *a, **k: real_connect(*a, factory=FailsToLock, **k),
        )
        assert _restore(chosen) == 1
    err = capsys.readouterr().err
    assert (err == IN_USE) is in_use
    assert ("pre-restore backup failed: simulated" in err) is not in_use
    assert _usernames(db_path()) == {"original", "added_later"}


def test_no_other_connection_can_write_during_the_restore(monkeypatch):
    """A commit after the pre-restore snapshot would be in neither file."""
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    blocked = []

    def guarded(real):
        def call(*args, **kwargs):
            for _ in range(2):
                with closing(sqlite3.connect(db_path(), timeout=0)) as conn:
                    with pytest.raises(sqlite3.OperationalError, match="locked"):
                        conn.execute("DELETE FROM users")
                blocked.append(real)
                if len(blocked) % 2:
                    result = real(*args, **kwargs)
            return result

        return call

    for owner, name in (
        (backup, "snapshot"),
        (restore_backup, "_check_page_size"),
        (restore_backup, "_check_written"),
    ):
        monkeypatch.setattr(owner, name, guarded(getattr(owner, name)))
    assert _restore(chosen) == 0
    assert len(blocked) == 6


# What another process does once it gets hold of the DB. "conn" is open already.
_WAITERS = {
    "writes": "for i in range(40):\n"
    "    conn.execute('INSERT INTO pad VALUES (randomblob(900))'); conn.commit()\n"
    + _ADD_USER.format(name="waiter"),
    "starts the app": "conn.close(); db.init_db(); db.create_user('waiter', 'hash')\n",
}


def _start_waiter(then, start_at=0.0):
    return _python(
        "import sys, time\n"
        "from wattracker import db\n"
        "time.sleep(max(0, float(sys.argv[2]) - time.time()))\n"
        "print('opening', flush=True)\n"
        "conn = db.connect(sys.argv[1])\n" + then + "print('done', flush=True)\n",
        str(start_at),
    )


@pytest.mark.parametrize("then", _WAITERS.values(), ids=_WAITERS)
@pytest.mark.parametrize("phase", ["snapshot", "_check_page_size", "_check_written"])
def test_process_that_waited_for_the_lock_gets_the_restored_db(
    phase, then, monkeypatch
):
    """It has the live file open already, so replacing the file corrupted the DB."""
    db.init_db()
    db.create_user("original", "hash")
    _pad()
    chosen = _old_backup("daily")
    with closing(sqlite3.connect(chosen)) as conn:
        # An older backup, which the app migrates on opening it.
        conn.execute(f"PRAGMA user_version={db.SCHEMA_VERSION - 1}")
    db.create_user("added_later", "hash")
    _pad(200)
    owner = backup if phase == "snapshot" else restore_backup
    real = getattr(owner, phase)
    waiters = []

    def start_then_run(*args, **kwargs):
        waiter = _start_waiter(then)
        waiters.append(waiter)
        assert waiter.stdout.readline() == "opening\n"
        time.sleep(0.2)  # let it reach the lock
        assert waiter.poll() is None
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, phase, start_then_run)
    try:
        assert _restore(chosen) == 0
        out, _ = waiters[0].communicate(timeout=30)
    finally:
        for waiter in waiters:
            waiter.kill()
            waiter.communicate()
    assert out == "done\n"
    _assert_sound(db_path())
    assert _usernames(db_path()) == {"original", "waiter"}
    with closing(sqlite3.connect(db_path())) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        rows = conn.execute("SELECT count(*) FROM pad").fetchone()[0]
    migrated = then == _WAITERS["starts the app"]
    assert version == db.SCHEMA_VERSION - (not migrated)
    assert rows == 300 + (0 if migrated else 40)


def test_process_opening_the_db_at_any_time_loses_nothing(monkeypatch):
    """Whatever it commits is in the restored DB or in the pre-restore backup."""
    db.init_db()
    db.create_user("original", "hash")
    _pad(1500)
    chosen = _old_backup("daily")
    db.create_user("added_later", "hash")
    for attempt in range(8):
        start = time.time() + 0.4
        # A new name each time: a refused restore leaves the last one in place.
        name = f"waiter{attempt}"
        waiter = _start_waiter(
            "for i in range(40):\n"
            "    conn.execute('INSERT INTO pad VALUES (randomblob(900))')\n"
            "    conn.commit()\n" + _ADD_USER.format(name=name),
            start + attempt * 0.02,
        )
        try:
            time.sleep(max(0, start - time.time()))
            rc = _restore(chosen)
            out, _ = waiter.communicate(timeout=30)
        finally:
            waiter.kill()
            waiter.communicate()
        assert out.endswith("done\n")
        _assert_sound(db_path())
        saved = _usernames(db_path())
        if rc == 0:
            assert "original" in saved
            saved |= _usernames(backup.list_backups()[0]["path"])
        assert name in saved


@pytest.mark.parametrize("stage", ["snapshot", "write"])
def test_locked_db_is_never_waited_for_without_limit(stage, short_lock_wait):
    """Connection.backup() retries a locked DB forever unless told not to."""
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    # Run without the lock that normally makes this impossible.
    setup = (
        "import sqlite3\nfrom contextlib import contextmanager\n"
        "@contextmanager\n"
        "def exclusive(live, *args):\n"
        "    yield sqlite3.connect(live, timeout=0.1)\n"
        "restore_backup._exclusive = exclusive\n"
        "restore_backup._fold_wal = lambda conn: None\n"
    )
    if stage == "write":
        setup += (
            "backup.snapshot = lambda *a, **k: 'none'\n"
            "restore_backup._check_page_size = lambda *a: None\n"
        )
    with restore_backup._exclusive(db_path()):
        try:
            rc, err = _restore_in_child(chosen, setup)
        except subprocess.TimeoutExpired:
            pytest.fail("the restore waited forever")
    assert rc == 1
    assert err == IN_USE


def _change(path, *statements):
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE").fetchall()
        for statement in statements:
            conn.execute(statement).fetchall()


@pytest.mark.parametrize(
    "backup_changes, live_changes",
    [
        (["PRAGMA auto_vacuum=FULL", "VACUUM"], []),
        ([], ["PRAGMA auto_vacuum=INCREMENTAL", "VACUUM"]),
        (["PRAGMA user_version=30"], []),
        (["CREATE TABLE extra (x)", "INSERT INTO extra VALUES (zeroblob(900000))"], []),
        ([], ["CREATE TABLE extra (x)", "INSERT INTO extra VALUES (zeroblob(900000))"]),
    ],
    ids=["auto-vacuum", "live-auto-vacuum", "old-schema", "larger", "smaller"],
)
def test_restore_matches_the_backup_whatever_was_there(backup_changes, live_changes):
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    db.create_user("added_later", "hash")
    _change(chosen, *backup_changes)
    _change(db_path(), *live_changes)

    def describe(path):
        with closing(sqlite3.connect(path)) as conn:
            pragmas = ("user_version", "auto_vacuum", "page_count", "freelist_count")
            return list(conn.iterdump()), [
                conn.execute(f"PRAGMA {name}").fetchone() for name in pragmas
            ]

    expected = describe(chosen)
    inode = os.stat(db_path()).st_ino
    # Open, but holds no lock because it has read nothing yet.
    with closing(sqlite3.connect(db_path())) as unused:
        assert _restore(chosen) == 0
        assert describe(db_path()) == expected
        assert os.stat(db_path()).st_ino == inode
        assert unused.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        unused.execute(
            "INSERT INTO users (username, password_hash, created) "
            "VALUES ('late', 'hash', '2026-01-01')"
        )
        unused.commit()
    assert _usernames(db_path()) == {"original", "late"}
    _assert_sound(db_path())


def test_other_page_size_is_refused_with_a_way_round(capsys):
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    db.create_user("added_later", "hash")
    _change(chosen, "PRAGMA page_size=8192", "VACUUM")
    assert _restore(chosen) == 1
    err = capsys.readouterr().err
    assert "different page size (8192, not 4096)" in err
    assert "was not changed" in err
    assert _usernames(db_path()) == {"original", "added_later"}
    os.remove(db_path())
    assert _restore(chosen) == 0
    assert _usernames(db_path()) == {"original"}


def test_restore_connection_forces_data_to_disk():
    db.init_db()
    with restore_backup._exclusive(db_path()) as conn:
        assert conn.execute("PRAGMA synchronous").fetchone() == (2,)  # FULL
        assert conn.execute("PRAGMA fullfsync").fetchone() == (1,)


@pytest.mark.parametrize("damage", [_truncate, _not_sqlite])
def test_damaged_live_db_is_not_reported_as_in_use(damage, capsys):
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    damage(db_path())
    with open(db_path(), "rb") as f:
        before = f.read()

    assert _restore(chosen) == 1

    # docs/disaster-recovery.md tells riders what to do about this message.
    err = capsys.readouterr().err
    assert "pre-restore backup failed" in err
    assert "in use" not in err
    with open(db_path(), "rb") as f:
        assert f.read() == before
    # The way round it: move the damaged file away, then restore again.
    os.remove(db_path())
    assert _restore(chosen) == 0
    assert _usernames(db_path()) == {"original"}


def test_restore_over_a_live_db_that_is_not_in_wal_mode():
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    db.create_user("added_later", "hash")
    with closing(sqlite3.connect(db_path())) as conn:
        mode = conn.execute("PRAGMA journal_mode=DELETE").fetchone()
        assert mode == ("delete",)
    assert _restore(chosen) == 0
    assert _usernames(db_path()) == {"original"}


# ------------------------------------------------ the live DB under other names
def _name_live_db(monkeypatch, name):
    path = os.path.join(os.path.dirname(db_path()), name)
    monkeypatch.setenv("WATTRACKER_DB", path)


def _age(path):
    os.utime(path, (time.time() - 3700,) * 2)


@pytest.mark.parametrize(
    "name", [".wattracker-restore-previous.db", ".wattracker-restore-abcdefgh.tmp"]
)
def test_live_db_is_kept_whatever_its_name(name, monkeypatch, capsys):
    _name_live_db(monkeypatch, name)
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    db.create_user("added_later", "hash")
    _age(db_path())
    with open(db_path(), "rb") as f:
        live_before = f.read()
    backups_before = _contents(backup.backups_dir())

    def fail(*args):
        raise OSError("simulated")

    with monkeypatch.context() as patch:
        patch.setattr(restore_backup, "_stage", fail)
        touched = _watch_removals(patch)
        assert _restore(chosen) == 1

    assert "is not usable: simulated" in capsys.readouterr().err
    assert touched == []
    with open(db_path(), "rb") as f:
        assert f.read() == live_before
    assert _usernames(db_path()) == {"original", "added_later"}
    assert _contents(backup.backups_dir()) == backups_before
    # Without the failure it is an ordinary restore.
    _age(db_path())
    assert _restore(chosen) == 0
    assert _usernames(db_path()) == {"original"}


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges")
@pytest.mark.parametrize(
    "name",
    [
        ".wattracker-restore-abcdefgh.tmp",
        ".wattracker-backup-abcdefgh.tmp",
        "wattracker-20190101-000000-manual.db",
    ],
)
def test_db_found_at_the_start_is_kept_when_its_link_changes(name, monkeypatch):
    """The restore goes on with the DB it found at the start."""
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    for i in range(backup.RETENTION["manual"]):
        _old_backup("manual", hours=i)
    real = os.path.join(backup.backups_dir(), name)
    os.rename(db_path(), real)
    index = _index_of(chosen)
    os.symlink(real, db_path())
    _age(real)

    def move_link():
        os.remove(db_path())
        os.symlink(real + ".other", db_path())

    _during(monkeypatch, backup, "remove_stale_temp", "before", move_link)
    assert restore_backup.restore(index, server_check=_server_down) == 0
    assert _usernames(real) == {"original"}


# ------------------------------------------------------------- no live DB at all
def _remove_live_db():
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    os.remove(db_path())
    return chosen


SIDECARS = ("-wal", "-shm", "-journal")

CREATED_MEANWHILE = (
    "Refusing to restore: another program created a database during the restore.\n"
    "Quit that program and check its database before trying again. This restore "
    "did not change it.\n"
)


def _sidecar_refusal(problem):
    return (
        f"Refusing to restore: {problem}\n"
        "Such files may still be in use, or hold data that is saved nowhere "
        "else, so do not delete them. Nothing was changed.\n"
        "Quit WatTracker, its server and any other program that uses this "
        "database. Then move these files, and the database if one has appeared "
        "since, together to a new folder. Keep them, and try again.\n"
    )


def _sidecars_found(*names):
    folder = os.path.dirname(os.path.realpath(db_path()))
    return _sidecar_refusal(
        f"there is no database in {folder}, but files that belong to one are "
        f"still there: {', '.join(names)}."
    )


def _no_safe_publish(reason):
    return (
        "Refusing to restore: the backup could not be put in place without "
        f"risking another program's database: {reason}\n"
        "This step needs a drive that supports hard links. FAT, exFAT and some "
        "network drives do not. No database was created.\n"
        "Copy the whole data folder to a drive that does, such as this computer's "
        "main drive. Set WATTRACKER_DATA_DIR to the copy (and WATTRACKER_DB, if "
        "you use it), then try again. Keep it set when you start WatTracker.\n"
    )


def _contents(folder):
    """Every entry's bytes, or a link's target, by name."""
    found = {}
    for entry in os.scandir(folder):
        if entry.is_symlink():
            found[entry.name] = os.readlink(entry.path)
        elif entry.is_file():
            with open(entry.path, "rb") as f:
                found[entry.name] = f.read()
    return found


def _temp_names():
    return [n for n in _data_dir_files() if n.startswith(".wattracker-restore")]


def _overfill_retention(chosen):
    """Add newer backups, so that any prune would delete one."""
    for i in range(backup.RETENTION["daily"] + 1):
        shutil.copy(
            chosen,
            os.path.join(
                backup.backups_dir(), f"wattracker-20210101-0000{i:02}-daily.db"
            ),
        )


def _start_creator(paused=False):
    """Another process creates the live DB and leaves a commit in its -wal.

    Returns once the commit is done. The process keeps the DB open until a line
    arrives on stdin, then closes it. With ``paused``, returns once the app has
    opened the DB, before it creates any tables: see ``_let_it_commit``.
    """
    pause = (
        "connect = db.connect\n"
        "def connect_and_wait(*args, **kwargs):\n"
        "    conn = connect(*args, **kwargs)\n"
        "    db.connect = connect\n"
        "    print('opened', flush=True)\n"
        "    sys.stdin.readline()\n"
        "    return conn\n"
        "db.connect = connect_and_wait\n"
    )
    child = _python(
        "import sys\n"
        "from wattracker import db\n"
        + (pause if paused else "")
        + "db.init_db()\n"
        "conn = db.connect(sys.argv[1])\n"
        "conn.execute('PRAGMA wal_autocheckpoint=0')\n"
        + _ADD_USER.format(name="newcomer")
        + "print('committed', flush=True)\n"
        "sys.stdin.readline()\n"
        "conn.close()\n"
        "print('closed', flush=True)\n"
    )
    if paused:
        assert child.stdout.readline() == "opened\n"
        assert _tables_in_main_file(db_path()) == 0
        assert os.path.getsize(db_path()) == 4096
    else:
        _wait_for_commit(child)
    return child


def _let_it_commit(child):
    child.stdin.write("go\n")
    child.stdin.flush()
    _wait_for_commit(child)


def _wait_for_commit(child):
    assert child.stdout.readline() == "committed\n"
    assert os.path.getsize(db_path() + "-wal") > 0
    assert _usernames(db_path()) == {"newcomer"}


def _tables_in_main_file(path):
    """How many tables the main file has, without what is in the -wal."""
    uri = db.read_only_uri(path) + "&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        return conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]


def _end_creator(child, how):
    if how == "closes":
        out, _ = child.communicate("go\n", timeout=30)
        assert out == "closed\n"
    else:
        child.kill()
        child.communicate()


def _watch_removals(monkeypatch, refuse=False):
    """Record attempts to delete, rename or replace a live DB file."""
    live = os.path.realpath(db_path())
    guarded = [live, *(live + s for s in SIDECARS)]
    touched = []

    def watch(name):
        real = getattr(os, name)

        def call(path, *args, **kwargs):
            if path in guarded or (args and args[0] in guarded):
                touched.append((name, path))
                if refuse:
                    raise PermissionError("in use")
            return real(path, *args, **kwargs)

        monkeypatch.setattr(restore_backup.os, name, call)

    for name in ("remove", "unlink", "rename", "replace"):
        watch(name)
    return touched


def test_restore_into_a_missing_live_db():
    chosen = _remove_live_db()
    before = _data_dir_files()
    with open(chosen, "rb") as f:
        chosen_bytes = f.read()
    assert _restore(chosen) == 0
    assert _data_dir_files() == before | {os.path.basename(db_path())}
    _assert_sound(db_path())
    assert _usernames(db_path()) == {"original"}
    with open(chosen, "rb") as f:
        assert f.read() == chosen_bytes


@pytest.mark.parametrize("deletable", [True, False])
@pytest.mark.parametrize("suffix", SIDECARS)
def test_orphan_sidecar_stops_the_restore_and_is_kept(
    suffix, deletable, tmp_path, monkeypatch, capsys
):
    """It may be the only copy of what someone committed."""
    chosen = _remove_live_db()
    _overfill_retention(chosen)
    side = db_path() + suffix
    with open(side, "wb") as f:
        f.write(b"orphan")
    data_before = _contents(os.path.dirname(db_path()))
    backups_before = _contents(backup.backups_dir())

    with monkeypatch.context() as patch:
        touched = _watch_removals(patch, refuse=not deletable)
        assert _restore(chosen) == 1

    out, err = capsys.readouterr()
    assert err == _sidecars_found(os.path.basename(side))
    assert out == ""
    assert touched == []
    assert _contents(os.path.dirname(db_path())) == data_before
    assert _contents(backup.backups_dir()) == backups_before
    # The way round it that the message gives.
    (tmp_path / "kept").mkdir()
    os.rename(side, tmp_path / "kept" / os.path.basename(side))
    assert _restore(chosen) == 0
    assert _usernames(db_path()) == {"original"}


@pytest.mark.parametrize("suffix", SIDECARS)
@pytest.mark.parametrize(
    "name",
    ["test.db", ".wattracker-restore-previous.db", ".wattracker-restore-abcdefgh.tmp"],
)
def test_orphan_sidecar_is_kept_whatever_the_db_name(
    name, suffix, monkeypatch, capsys
):
    _name_live_db(monkeypatch, name)
    chosen = _remove_live_db()
    _overfill_retention(chosen)
    side = db_path() + suffix
    with open(side, "wb") as f:
        f.write(b"orphan")
    _age(side)
    data_before = _contents(os.path.dirname(db_path()))
    backups_before = _contents(backup.backups_dir())
    touched = _watch_removals(monkeypatch)
    assert _restore(chosen) == 1
    assert capsys.readouterr() == ("", _sidecars_found(os.path.basename(side)))
    assert touched == []
    assert _contents(os.path.dirname(db_path())) == data_before
    assert _contents(backup.backups_dir()) == backups_before


def _leave_empty_wal(names):
    """What a closed DB in a folder of its own can leave behind on Windows."""
    chosen = _remove_live_db()
    for suffix in names:
        with open(db_path() + suffix, "wb") as f:
            f.write(b"" if suffix == "-wal" else bytes(32768))
    return chosen


EMPTY_WAL = pytest.mark.parametrize("names", [("-wal",), ("-wal", "-shm")])


@pytest.mark.skipif(os.name == "nt", reason="Windows keeps an open DB in place")
@EMPTY_WAL
def test_an_empty_wal_without_a_db_stops_the_restore(names, capsys):
    """A program may still have the deleted DB open."""
    chosen = _leave_empty_wal(names)
    assert _restore(chosen) == 1
    assert capsys.readouterr().err == _sidecars_found(
        *(os.path.basename(db_path() + suffix) for suffix in names)
    )


@EMPTY_WAL
def test_windows_an_empty_wal_without_a_db_does_not_stop_the_restore(
    names, monkeypatch
):
    """Windows keeps a DB that is open in place, so nobody can be using these."""
    monkeypatch.setattr(os, "name", "nt")
    chosen = _leave_empty_wal(names)
    assert _restore(chosen) == 0
    _assert_sound(db_path())
    assert _usernames(db_path()) == {"original"}


@pytest.mark.parametrize(
    "names, wal", [(("-shm",), b""), (("-wal", "-journal"), b""), (("-wal",), b"x")]
)
def test_windows_any_other_leftover_still_stops_the_restore(
    names, wal, monkeypatch, capsys
):
    monkeypatch.setattr(os, "name", "nt")
    chosen = _remove_live_db()
    for suffix in names:
        with open(db_path() + suffix, "wb") as f:
            f.write(wal)
    assert _restore(chosen) == 1
    assert capsys.readouterr().err == _sidecars_found(
        os.path.basename(db_path() + names[-1])
    )


def _make_folder(path):
    os.mkdir(path)  # on Windows its size is 0


def _make_fifo(path):
    if not hasattr(os, "mkfifo"):
        pytest.skip("needs a FIFO")
    os.mkfifo(path)  # its size is 0 everywhere


def _make_broken_link(path):
    if sys.platform == "win32":
        pytest.skip("symlinks need privileges")
    os.symlink(path + ".missing", path)


@pytest.mark.parametrize("make", [_make_folder, _make_fifo, _make_broken_link])
@pytest.mark.parametrize("suffix", ["-wal", "-shm"])
def test_windows_an_empty_wal_and_its_shm_must_be_regular_files(
    suffix, make, monkeypatch, capsys
):
    monkeypatch.setattr(os, "name", "nt")
    chosen = _leave_empty_wal(("-wal",) if suffix == "-shm" else ())
    side = db_path() + suffix
    make(side)
    kind = os.lstat(side).st_mode
    names = _data_dir_files()
    backups = _contents(backup.backups_dir())
    assert _restore(chosen) == 1
    found = ["-wal"] if suffix == "-wal" else ["-wal", "-shm"]
    assert capsys.readouterr().err == _sidecars_found(
        *(os.path.basename(db_path() + name) for name in found)
    )
    assert _data_dir_files() == names
    assert os.lstat(side).st_mode == kind
    assert _contents(backup.backups_dir()) == backups


@pytest.mark.parametrize("failures", [1, 9], ids=["once", "always"])
def test_windows_an_shm_that_cannot_be_inspected_stops_the_restore(
    failures, monkeypatch, capsys
):
    """Also when a second look succeeds: the first one decided."""
    monkeypatch.setattr(os, "name", "nt")
    chosen = _leave_empty_wal(("-wal", "-shm"))
    live = os.path.realpath(db_path())
    before = _contents(os.path.dirname(live))
    real_lstat, left = os.lstat, [failures]

    def lstat(path, *args, **kwargs):
        if path == live + "-shm" and left[0]:
            left[0] -= 1
            raise PermissionError("simulated")
        return real_lstat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(restore_backup.os, "lstat", lstat)
        assert _restore(chosen) == 1
    err = capsys.readouterr().err
    if failures > 1:
        assert err == _sidecar_refusal(
            "could not check for files left over from a database: simulated"
        )
    else:
        name = os.path.basename(live)
        assert err == _sidecars_found(f"{name}-wal", f"{name}-shm")
    assert _contents(os.path.dirname(live)) == before


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges")
def test_broken_symlink_sidecar_stops_the_restore_and_is_kept(tmp_path, capsys):
    chosen = _remove_live_db()
    side = db_path() + "-wal"
    os.symlink(tmp_path / "unmounted" / "real-wal", side)
    before = _contents(os.path.dirname(db_path()))
    assert _restore(chosen) == 1
    assert capsys.readouterr().err == _sidecars_found(os.path.basename(side))
    assert _contents(os.path.dirname(db_path())) == before


def test_sidecar_that_cannot_be_inspected_stops_the_restore(monkeypatch, capsys):
    chosen = _remove_live_db()
    side = os.path.realpath(db_path()) + "-shm"
    before = _data_dir_files()
    real_lstat = os.lstat

    def lstat(path, *args, **kwargs):
        if path == side:
            raise PermissionError("simulated")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(restore_backup.os, "lstat", lstat)
    assert _restore(chosen) == 1
    assert capsys.readouterr().err == _sidecar_refusal(
        "could not check for files left over from a database: simulated"
    )
    assert _data_dir_files() == before


@pytest.mark.parametrize("creator", ["closes", "is killed"])
@pytest.mark.parametrize("deletable", [True, False])
def test_active_wal_of_a_db_created_meanwhile_is_kept(
    deletable, creator, monkeypatch, capsys
):
    """The DB appears once the restore has found none, before it looks for a -wal."""
    chosen = _remove_live_db()
    _overfill_retention(chosen)
    backups_before = _contents(backup.backups_dir())
    real_install = restore_backup._install
    creators = []

    def install(staged, live):
        creators.append(_start_creator())
        return real_install(staged, live)

    monkeypatch.setattr(restore_backup, "_install", install)
    touched = _watch_removals(monkeypatch, refuse=not deletable)
    try:
        rc = _restore(chosen)
        err = capsys.readouterr().err
        assert _usernames(db_path()) == {"newcomer"}
        assert touched == []
    finally:
        for child in creators:
            _end_creator(child, creator)
    assert _usernames(db_path()) == {"newcomer"}
    _assert_sound(db_path())
    assert (rc, err) == (1, CREATED_MEANWHILE)
    assert _contents(backup.backups_dir()) == backups_before


@pytest.mark.parametrize("creator", ["closes", "is killed"])
@pytest.mark.parametrize("hard_links", [True, False])
def test_db_created_just_before_publication_is_not_overwritten(
    hard_links, creator, monkeypatch, capsys
):
    """The DB appears after every check, so only the link itself can notice."""
    chosen = _remove_live_db()
    _overfill_retention(chosen)
    backups_before = _contents(backup.backups_dir())
    real_link = os.link
    creators = []

    def link(src, dst):
        creators.append(_start_creator())
        if not hard_links:
            raise OSError("not supported")
        real_link(src, dst)

    monkeypatch.setattr(restore_backup.os, "link", link)
    touched = _watch_removals(monkeypatch)
    try:
        rc = _restore(chosen)
        out, err = capsys.readouterr()
        assert _usernames(db_path()) == {"newcomer"}
        assert touched == []
    finally:
        for child in creators:
            _end_creator(child, creator)
    assert _usernames(db_path()) == {"newcomer"}
    _assert_sound(db_path())
    assert (rc, out, err) == (1, "", CREATED_MEANWHILE)
    assert _contents(backup.backups_dir()) == backups_before
    assert _temp_names() == []


def _during(monkeypatch, owner, name, when, action):
    """Run ``action`` once, just before or after the first ``owner.name`` call."""
    real = getattr(owner, name)
    pending = [action]

    def call(*args, **kwargs):
        if when == "before" and pending:
            pending.pop()()
        result = real(*args, **kwargs)
        if when == "after" and pending:
            pending.pop()()
        return result

    monkeypatch.setattr(owner, name, call)


@pytest.mark.parametrize("creator", ["closes", "is killed", "stays open"])
@pytest.mark.parametrize(
    "owner, name, when",
    [
        (backup, "list_backups", "after"),
        (backup, "remove_stale_temp", "before"),
        (restore_backup, "_stage", "before"),
        (restore_backup, "_stage", "after"),
    ],
    ids=["listing", "before-temp", "before-copy", "after-copy"],
)
def test_db_created_while_the_copy_is_prepared_is_kept(
    owner, name, when, creator, monkeypatch, capsys
):
    """There was no DB at the start, so none may be overwritten later."""
    chosen = _remove_live_db()
    _overfill_retention(chosen)
    index = _index_of(chosen)
    backups_before = _contents(backup.backups_dir())
    data_before = _data_dir_files()
    creators = []

    def create():
        child = _start_creator()
        creators.append(child)
        if creator != "stays open":
            _end_creator(child, creator)
        if creator == "closes":
            name = os.path.basename(db_path())
            expected = {name, *_temp_names()}
            if os.name == "nt" and os.path.exists(db_path() + "-wal"):
                assert os.path.getsize(db_path() + "-wal") == 0
                expected |= {name + "-wal", name + "-shm"}
            assert _data_dir_files() - data_before <= expected

    with monkeypatch.context() as patch:
        _during(patch, owner, name, when, create)
        touched = _watch_removals(patch)
        try:
            rc = restore_backup.restore(index, server_check=_server_down)
            out, err = capsys.readouterr()
            assert len(creators) == 1
            # The live DB itself, not a copy of it in a backup.
            assert _usernames(db_path()) == {"newcomer"}
            assert touched == []
        finally:
            for child in creators:
                if child.poll() is None:
                    _end_creator(child, "closes")
    assert _usernames(db_path()) == {"newcomer"}
    _assert_sound(db_path())
    assert (rc, out, err) == (1, "", CREATED_MEANWHILE)
    assert _contents(backup.backups_dir()) == backups_before
    assert _temp_names() == []


def test_db_created_during_the_server_check_is_kept(capsys):
    chosen = _remove_live_db()
    index = _index_of(chosen)

    def server_check():
        _end_creator(_start_creator(), "closes")
        return _server_down()

    assert restore_backup.restore(index, server_check=server_check) == 1
    assert capsys.readouterr() == ("", CREATED_MEANWHILE)
    assert _usernames(db_path()) == {"newcomer"}
    assert [b["path"] for b in backup.list_backups()] == [chosen]


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges")
def test_target_of_a_symlinked_db_created_meanwhile_is_kept(
    tmp_path, monkeypatch, capsys
):
    chosen = _remove_live_db()
    real = tmp_path / "elsewhere" / "real.db"
    real.parent.mkdir()
    os.symlink(real, db_path())

    def create():
        db.init_db()
        db.create_user("newcomer", "hash")

    _during(monkeypatch, restore_backup, "_stage", "after", create)
    assert _restore(chosen) == 1
    assert capsys.readouterr() == ("", CREATED_MEANWHILE)
    assert os.readlink(db_path()) == str(real)
    assert os.listdir(real.parent) == ["real.db"]
    assert _usernames(real) == {"newcomer"}
    assert [b["path"] for b in backup.list_backups()] == [chosen]


@pytest.mark.parametrize("wal_left", [True, False])
def test_db_that_goes_away_meanwhile_is_not_made_up(wal_left, monkeypatch, capsys):
    """Opening it must not create an empty DB, nor drop a -wal left behind."""
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    live = os.path.realpath(db_path())
    data_before = _data_dir_files()

    def take_away():
        os.remove(live)
        if wal_left:
            with open(live + "-wal", "wb") as f:
                f.write(b"orphan")

    with monkeypatch.context() as patch:
        _during(patch, restore_backup, "_stage", "after", take_away)
        assert _restore(chosen) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith("Refusing to restore: pre-restore backup failed: ")
    left = {os.path.basename(live) + "-wal"} if wal_left else set()
    assert _data_dir_files() == data_before - {os.path.basename(live)} | left
    if wal_left:
        with open(live + "-wal", "rb") as f:
            assert f.read() == b"orphan"
    assert [b["path"] for b in backup.list_backups()] == [chosen]


def _just_before_the_lock(monkeypatch, action):
    """Run ``action`` once, when the restore is about to open the live DB."""
    real_connect = sqlite3.connect
    pending = [action]

    def connect(database, *args, **kwargs):
        if "mode=rw" in str(database) and pending:
            pending.pop()()
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(restore_backup.sqlite3, "connect", connect)


def _empty_live_db():
    """SQLite has created the file, but nothing is committed yet."""
    chosen = _remove_live_db()
    sqlite3.connect(db_path()).close()
    assert os.path.getsize(db_path()) == 0
    return chosen


@pytest.mark.parametrize("creator", ["closes", "is killed", "stays open"])
@pytest.mark.parametrize("when", ["after the copy", "just before the lock"])
@pytest.mark.parametrize("start", ["empty file", "header page"])
def test_db_without_tables_at_the_start_is_kept_once_it_has_some(
    start, when, creator, monkeypatch, capsys
):
    creators = []
    if start == "empty file":
        chosen = _empty_live_db()
    else:
        chosen = _remove_live_db()
    _overfill_retention(chosen)
    backups_before = _contents(backup.backups_dir())
    if start == "header page":
        creators.append(_start_creator(paused=True))

    def create():
        if creators:
            _let_it_commit(creators[0])
        else:
            creators.append(_start_creator())
        if creator != "stays open":
            _end_creator(creators[0], creator)

    with monkeypatch.context() as patch:
        if when == "after the copy":
            _during(patch, restore_backup, "_stage", "after", create)
        else:
            _just_before_the_lock(patch, create)
        touched = _watch_removals(patch)
        try:
            rc = _restore(chosen)
            out, err = capsys.readouterr()
            assert len(creators) == 1
            assert _usernames(db_path()) == {"newcomer"}
            assert touched == []
        finally:
            for child in creators:
                if child.poll() is None:
                    _end_creator(child, "closes")
    locked_out = (when, creator) == ("just before the lock", "stays open")
    assert (rc, out, err) == (1, "", IN_USE if locked_out else CREATED_MEANWHILE)
    assert _usernames(db_path()) == {"newcomer"}
    _assert_sound(db_path())
    assert _contents(backup.backups_dir()) == backups_before
    assert _temp_names() == []


@pytest.mark.parametrize("creator", ["closes", "is killed"])
@pytest.mark.parametrize("start", ["empty file", "header page"])
def test_db_that_got_tables_meanwhile_is_not_even_opened(
    start, creator, monkeypatch, capsys
):
    """Opening it could fold the -wal, though the refusal says "not changed"."""
    chosen = _empty_live_db() if start == "empty file" else _remove_live_db()
    child = _start_creator(paused=True) if start == "header page" else None
    created = {}

    def create():
        if child:
            _let_it_commit(child)
        _end_creator(child or _start_creator(), creator)
        for name, data in _contents(os.path.dirname(db_path())).items():
            if name not in _temp_names():
                created[name] = data

    _during(monkeypatch, restore_backup, "_stage", "after", create)
    assert _restore(chosen) == 1
    assert capsys.readouterr() == ("", CREATED_MEANWHILE)
    assert _contents(os.path.dirname(db_path())) == created


def _header_page(page_size, journal_mode):
    with closing(sqlite3.connect(db_path(), isolation_level=None)) as conn:
        conn.execute(f"PRAGMA page_size={page_size}")
        if journal_mode == "wal":
            conn.execute("PRAGMA journal_mode=WAL").fetchall()
        else:
            conn.execute("BEGIN EXCLUSIVE")
            conn.execute("COMMIT")
    assert os.path.getsize(db_path()) == page_size
    assert _tables_in_main_file(db_path()) == 0


@pytest.mark.parametrize("journal_mode", ["wal", "delete"])
@pytest.mark.parametrize("page_size", [512, 4096, 65536])
def test_header_page_of_any_kind_is_a_db_being_created(
    page_size, journal_mode, monkeypatch, capsys
):
    chosen = _remove_live_db()
    _header_page(page_size, journal_mode)

    def create():
        with closing(sqlite3.connect(db_path())) as conn:
            conn.execute("CREATE TABLE users (username)")
            conn.execute("INSERT INTO users VALUES ('newcomer')")
            conn.commit()

    with monkeypatch.context() as patch:
        _during(patch, restore_backup, "_stage", "after", create)
        assert _restore(chosen) == 1
    assert capsys.readouterr() == ("", CREATED_MEANWHILE)
    assert _usernames(db_path()) == {"newcomer"}
    assert [b["path"] for b in backup.list_backups()] == [chosen]


@pytest.mark.parametrize("journal_mode", ["wal", "delete"])
def test_restore_over_a_header_page_that_gets_no_tables(journal_mode):
    chosen = _remove_live_db()
    _header_page(4096, journal_mode)
    assert _restore(chosen) == 0
    _assert_sound(db_path())
    assert _usernames(db_path()) == {"original"}


def _assert_restored_with_snapshot(chosen, describe, expected):
    assert _restore(chosen) == 0
    assert _usernames(db_path()) == {"original"}
    pre = backup.list_backups()[0]
    assert pre["reason"] == "pre-restore"
    assert describe(pre["path"]) == expected


def test_tables_only_in_the_wal_make_an_ordinary_db():
    """A crash can leave them beside a main file with just a header page."""
    chosen = _remove_live_db()
    child = _python(
        "import os, sys\n"
        "from wattracker import db\n"
        "conn = db.connect(sys.argv[1])\n"
        "conn.execute('PRAGMA wal_autocheckpoint=0')\n"
        "conn.execute('CREATE TABLE users (username)')\n"
        "conn.execute(\"INSERT INTO users VALUES ('in_wal')\")\n"
        "conn.commit()\n"
        "os._exit(0)\n"
    )
    child.communicate(timeout=30)
    assert _tables_in_main_file(db_path()) == 0
    _assert_restored_with_snapshot(chosen, _usernames, {"in_wal"})


def test_one_page_db_with_a_schema_is_an_ordinary_db():
    chosen = _remove_live_db()
    with closing(sqlite3.connect(db_path())) as conn:
        conn.execute("CREATE VIEW mine AS SELECT 1")
    assert os.path.getsize(db_path()) == 4096
    _assert_restored_with_snapshot(chosen, _tables_in_main_file, 1)


def test_db_whose_bytes_cannot_be_read_is_an_ordinary_db(monkeypatch):
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    db.create_user("added_later", "hash")
    live = os.path.realpath(db_path())

    def refuse(path, *args, **kwargs):
        if path == live:
            raise PermissionError("simulated")
        return open(path, *args, **kwargs)

    monkeypatch.setattr(restore_backup, "open", refuse, raising=False)
    _assert_restored_with_snapshot(chosen, _usernames, {"original", "added_later"})


@pytest.mark.parametrize(
    "content",
    [
        b"SQLite format 3\0",
        b"not a database".ljust(4096, b"\0"),
        b"SQLite format 3\0".ljust(4096, b"\0"),
    ],
    ids=["magic only", "other file", "blank header"],
)
def test_file_that_is_not_quite_a_header_page_is_an_ordinary_db(content, capsys):
    chosen = _remove_live_db()
    with open(db_path(), "wb") as f:
        f.write(content)
    live = os.path.realpath(db_path())
    assert not restore_backup._has_no_tables(live, len(content))
    assert _restore(chosen) == 1
    assert "pre-restore backup failed" in capsys.readouterr().err
    with open(db_path(), "rb") as f:
        assert f.read() == content


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges")
def test_empty_target_of_a_symlinked_db_is_kept_once_it_has_content(
    tmp_path, monkeypatch, capsys
):
    chosen = _remove_live_db()
    real = tmp_path / "elsewhere" / "real.db"
    real.parent.mkdir()
    real.touch()
    os.symlink(real, db_path())

    def create():
        db.init_db()
        db.create_user("newcomer", "hash")

    _during(monkeypatch, restore_backup, "_stage", "after", create)
    assert _restore(chosen) == 1
    assert capsys.readouterr() == ("", CREATED_MEANWHILE)
    assert _usernames(real) == {"newcomer"}
    assert [b["path"] for b in backup.list_backups()] == [chosen]


@pytest.mark.parametrize("still_open", [True, False])
def test_restore_over_a_db_that_stays_empty(still_open):
    chosen = _empty_live_db()
    with closing(sqlite3.connect(db_path())) as other:
        if not still_open:
            other.close()
        assert _restore(chosen) == 0
    _assert_sound(db_path())
    assert _usernames(db_path()) == {"original"}
    assert _temp_names() == []


def test_wal_beside_an_empty_db_stops_the_restore_and_is_kept(tmp_path, capsys):
    """SQLite deletes it on opening the DB."""
    chosen = _empty_live_db()
    wal = db_path() + "-wal"
    with open(wal, "wb") as f:
        f.write(b"orphan")
    before = _contents(os.path.dirname(db_path()))
    assert _restore(chosen) == 1
    name = os.path.basename(wal)
    folder = os.path.dirname(os.path.realpath(db_path()))
    assert capsys.readouterr() == ("", _sidecar_refusal(
        f"the database in {folder} is empty, but a file that belongs to one is "
        f"still there: {name}."
    ))
    assert _contents(os.path.dirname(db_path())) == before
    assert [b["path"] for b in backup.list_backups()] == [chosen]
    # The way round it that the message gives.
    os.rename(wal, tmp_path / "kept-wal")
    assert _restore(chosen) == 0
    assert _usernames(db_path()) == {"original"}


def test_db_that_cannot_be_looked_for_stops_the_restore(monkeypatch, capsys):
    """Not being able to tell is not the same as there being no DB."""
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    db.create_user("added_later", "hash")
    index = _index_of(chosen)
    live = os.path.realpath(db_path())
    before = _contents(os.path.dirname(live))
    real_lstat = os.lstat

    def lstat(path, *args, **kwargs):
        if path == live:
            raise PermissionError("simulated")
        return real_lstat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(restore_backup.os, "lstat", lstat)
        assert restore_backup.restore(index, server_check=_server_down) == 1
    assert capsys.readouterr() == (
        "",
        "Refusing to restore: could not check for a current database: simulated\n"
        "Nothing was changed.\n",
    )
    assert _contents(os.path.dirname(live)) == before
    assert [b["path"] for b in backup.list_backups()] == [chosen]


def test_no_overwriting_fallback_without_hard_links(monkeypatch, capsys):
    """A replace after a last check lost the DB created between the two."""
    chosen = _remove_live_db()
    _overfill_retention(chosen)
    live = os.path.realpath(db_path())
    data_before = _contents(os.path.dirname(live))
    backups_before = _contents(backup.backups_dir())
    left_after_overwriting = []

    def link(src, dst):
        raise OSError("not supported")

    def after_a_newcomer(real):
        def call(src, dst, **kwargs):
            if dst != live:
                return real(src, dst, **kwargs)
            db.init_db()
            db.create_user("newcomer", "hash")
            assert _usernames(live) == {"newcomer"}
            real(src, dst, **kwargs)
            left_after_overwriting.append(_usernames(live))

        return call

    monkeypatch.setattr(restore_backup.os, "link", link)
    for name in ("replace", "rename"):
        monkeypatch.setattr(
            restore_backup.os, name, after_a_newcomer(getattr(os, name))
        )
    rc = _restore(chosen)
    assert left_after_overwriting == []
    out, err = capsys.readouterr()
    assert (rc, out, err) == (1, "", _no_safe_publish("not supported"))
    assert _contents(os.path.dirname(live)) == data_before
    assert _contents(backup.backups_dir()) == backups_before


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
@pytest.mark.parametrize("live_exists", [True, False])
def test_restored_db_is_owner_only(live_exists):
    db.init_db()
    db.create_user("original", "hash")
    chosen = _old_backup("daily")
    os.chmod(chosen, 0o644)
    if not live_exists:
        os.remove(db_path())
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


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges")
def test_restore_creates_the_missing_target_of_a_symlinked_db(tmp_path, capsys):
    chosen = _remove_live_db()
    real = tmp_path / "elsewhere" / "real.db"
    real.parent.mkdir()
    os.symlink(real, db_path())
    # Files beside the target count, and stay. SQLite ignores ones beside the link.
    wal = tmp_path / "elsewhere" / "real.db-wal"
    wal.write_bytes(b"orphan")
    assert _restore(chosen) == 1
    assert capsys.readouterr().err == _sidecars_found("real.db-wal")
    assert os.readlink(db_path()) == str(real)
    assert _contents(real.parent) == {"real.db-wal": b"orphan"}

    os.rename(wal, tmp_path / "kept-wal")
    assert _restore(chosen) == 0
    assert os.readlink(db_path()) == str(real)
    assert os.listdir(real.parent) == ["real.db"]
    assert _usernames(real) == {"original"}
