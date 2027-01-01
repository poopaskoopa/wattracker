"""Windows behaviour asserted against the real APIs, not against a mock.

Every other Windows test in this suite describes what the code DECIDES - the
argv it builds, the branch it takes - and those run happily on macOS by
monkeypatching ``os.name``. They are worth keeping. What they cannot do is say
what Windows DOES in response, and the difference is not academic:

* ``test_windows_acl.py`` is entirely mocked, and for weeks it encoded the
  wrong ``/findsid`` output shape. Every test passed while the reset gate it
  covered had never once returned False.
* ``windows_secrets`` is only ever exercised through an injected fake backend,
  so the ctypes DPAPI path that protects the rider's Zwift password has never
  executed under test on any platform.
* ``paths._windows_documents_known_folder`` is monkeypatched everywhere, and
  the one test that reaches the real shell32 call returned early off Windows -
  reporting PASSED on macOS having asserted nothing.

So this file is deliberately small and deliberately real: it runs only on
Windows, it calls no mock, and it exists to catch the class of error a mock
cannot, because a mock is the belief being tested.
"""

import getpass
import os
import shutil
import sqlite3
import subprocess
import sys

import pytest

from wattracker import config, paths, windows_secrets

pytestmark = pytest.mark.skipif(
    os.name != "nt", reason="these assert what Windows does, not what we decide"
)

#: BUILTIN\Users, in the numerical form icacls takes. Numerical because the
#: friendly name is localised.
USERS_SID = "*S-1-5-32-545"


def _icacls(*args):
    """Run the real icacls and return (returncode, stdout)."""
    return subprocess.run(
        [config._icacls_path(), *args],
        capture_output=True, text=True, errors="replace", timeout=30,
    )


def _names_the_path(path):
    """Does a /findsid for BUILTIN\\Users report this path?

    Written out here rather than calling ``_acl_needs_reset``: a test that
    checks the code with the code cannot catch a wrong belief about icacls,
    which is the whole reason this file exists.
    """
    proc = _icacls(path, "/findsid", USERS_SID)
    return path.casefold() in proc.stdout.casefold()


# ------------------------------------------------------------------ the ACL


def test_an_explicit_foreign_ace_is_actually_cleared(tmp_path):
    """The exposure #134 closed, verified by asking Windows rather than a mock.

    ``/inheritance:r`` removes only INHERITED aces and ``/grant:r`` replaces
    aces only for the principal it names, so an explicit ace for anybody else
    survives both. The preceding ``/reset`` is what removes it.
    """
    target = str(tmp_path / "target")
    os.makedirs(target)
    _icacls(target, "/grant", f"{USERS_SID}:(OI)(CI)(R)")
    assert _names_the_path(target), "setup failed: no foreign ace to clear"

    config._restrict(target, 0o700)

    assert not _names_the_path(target)


def test_a_child_created_afterwards_is_owner_only(tmp_path):
    """(OI)(CI) on the directory has to reach the db, the -wal and the -shm."""
    target = str(tmp_path / "target")
    os.makedirs(target)
    _icacls(target, "/grant", f"{USERS_SID}:(OI)(CI)(R)")
    config._restrict(target, 0o700)

    child = os.path.join(target, "wattracker.db")
    open(child, "a").close()

    assert not _names_the_path(child)


def test_restricting_a_folder_reaches_the_files_that_inherit_from_it(tmp_path):
    """-wal and -shm can be there already when the folder's first attempt fails
    and a later one succeeds."""
    target = str(tmp_path / "target")
    os.makedirs(target)
    _icacls(target, "/grant", f"{USERS_SID}:(OI)(CI)(R)")
    child = os.path.join(target, "wattracker.db-wal")
    open(child, "a").close()
    assert _names_the_path(child), "setup failed: nothing was inherited"

    config._restrict(target, 0o700)

    assert not _names_the_path(child)


def test_a_clean_path_is_not_reset(tmp_path):
    """The regression the probe gate exists to prevent.

    A reset hands the path its parent's ACL for the length of one spawn, and
    Windows evaluates a DACL at CreateFile time - so a handle opened in that
    window outlives the re-narrowing. On a relocated WATTRACKER_DB nothing
    restricts that parent. This is the assertion no mock could make honestly:
    it depends on what icacls prints for a miss.
    """
    target = str(tmp_path / "clean")
    os.makedirs(target)
    spawn = {
        "check": True, "capture_output": True, "text": True,
        "errors": "replace", "timeout": config._ACL_SPAWN_TIMEOUT,
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
    }

    assert config._acl_needs_reset(config._icacls_path(), target, spawn) is False


def test_a_path_carrying_a_foreign_ace_is_reset(tmp_path):
    """The other direction, so a gate stuck at False would fail too."""
    target = str(tmp_path / "exposed")
    os.makedirs(target)
    _icacls(target, "/grant", f"{USERS_SID}:(OI)(CI)(R)")
    spawn = {
        "check": True, "capture_output": True, "text": True,
        "errors": "replace", "timeout": config._ACL_SPAWN_TIMEOUT,
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
    }

    assert config._acl_needs_reset(config._icacls_path(), target, spawn) is True


# ----------------------------------------------- restricted once per file (#560)


@pytest.fixture()
def spawned(monkeypatch):
    """Every command config starts, which still runs for real."""
    seen = []
    run = subprocess.run

    def record(argv, *args, **kwargs):
        seen.append(argv)
        return run(argv, *args, **kwargs)

    monkeypatch.setattr(config.subprocess, "run", record)
    return seen


def test_the_file_id_survives_use_and_changes_on_recreation(tmp_path):
    """NTFS hands the old creation time back to a name recreated at once, so
    the file ID is what has to differ."""
    path = str(tmp_path / "config.json")
    open(path, "w").close()
    first = config._file_identity(path)
    assert first is not None
    assert first[2], "no creation time to fall back on where IDs are reused"

    _icacls(path, "/inheritance:r", "/grant:r", f"{getpass.getuser()}:F")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("{}")
    assert config._file_identity(path) == first

    for _ in range(20):
        os.remove(path)
        open(path, "w").close()
        again = config._file_identity(path)
        assert again is not None and again[1] != first[1]
        first = again


@pytest.mark.parametrize("name", ["config.json", "ライド.json"])
def test_the_second_restriction_starts_no_process(tmp_path, spawned, name):
    path = str(tmp_path / name)
    open(path, "w").close()

    config._restrict(path, 0o600, once=True)
    assert spawned
    del spawned[:]
    config._restrict(path, 0o600, once=True)

    assert spawned == []


def test_a_file_moved_in_later_is_restricted_again(tmp_path, spawned):
    """A move keeps the ACL of the place it came from."""
    path = str(tmp_path / "config.json")
    open(path, "w").close()
    config._restrict(path, 0o600, once=True)

    incoming = str(tmp_path / "incoming.json")
    open(incoming, "w").close()
    _icacls(incoming, "/grant", f"{USERS_SID}:(R)")
    os.replace(incoming, path)
    assert _names_the_path(path), "setup failed: the move dropped the ace"

    config._restrict(path, 0o600, once=True)

    assert not _names_the_path(path)


def test_the_database_and_its_sidecars_stay_owner_only(
    tmp_path, monkeypatch, spawned
):
    """-wal and -shm appear after the folder was restricted, and come back new
    on each connection, so the folder's inheritance has to cover them."""
    from wattracker import db

    monkeypatch.delenv("WATTRACKER_DB")
    _icacls(str(tmp_path / "data"), "/grant", f"{USERS_SID}:(OI)(CI)(R)")
    db.init_db()
    db.connect().close()
    live = config.db_path()
    del spawned[:]

    for _ in range(3):
        conn = db.connect()
        try:
            conn.execute("SELECT count(*) FROM users").fetchone()
            conn.execute("PRAGMA user_version = %d" % db.SCHEMA_VERSION)
            for path in (live, live + "-wal", live + "-shm"):
                assert os.path.exists(path)
                assert not _names_the_path(path)
        finally:
            conn.close()

    # The helpers above use icacls too; only config's own argv lists count.
    assert [a for a in spawned if "/grant:r" in a] == []


def _check_live_database(path):
    """Write through an ordinary connection, then look at all three files."""
    from wattracker import db

    conn = db.connect()
    try:
        conn.execute(
            "INSERT INTO users (username, password_hash, created,"
            " onboarding_complete) VALUES (hex(randomblob(8)), 'x', 'x', 1)"
        )
        conn.commit()
        assert os.path.getsize(path + "-wal") > 0
        for suffix in ("", "-wal", "-shm"):
            assert not _names_the_path(path + suffix), suffix or "database"
    finally:
        conn.close()


def test_a_relocated_database_is_restricted_in_a_shared_folder(
    tmp_path, monkeypatch, spawned
):
    """WATTRACKER_DB in a folder that passes Users access on to new files."""
    from wattracker import db

    folder = tmp_path / "shared"
    folder.mkdir()
    _icacls(str(folder), "/grant", f"{USERS_SID}:(OI)(CI)(M)")
    folder_acl = _icacls(str(folder)).stdout
    path = str(folder / "wt.db")
    monkeypatch.setenv("WATTRACKER_DB", path)

    db.init_db()  # first creation
    _check_live_database(path)

    # Unchanged files, with each connection the only one.
    del spawned[:]
    for _ in range(3):
        db.connect().close()
        db.init_db()
    assert spawned == []
    assert os.path.getsize(path + "-wal") == 0

    # A separate valid database takes its place while every handle is closed.
    other = str(folder / "other.db")
    db.init_db(other)
    incoming = str(folder / "incoming.db")
    shutil.copyfile(other, incoming)
    os.replace(incoming, path)
    assert _names_the_path(path), "setup failed: the folder passed nothing on"
    _check_live_database(path)

    # Another program is the last to close, so SQLite deletes both sidecars.
    for _ in range(2):
        plain = sqlite3.connect(path)
        plain.execute("SELECT count(*) FROM users").fetchall()
        plain.close()
        assert not os.path.exists(path + "-wal")
        _check_live_database(path)

    assert _icacls(str(folder)).stdout == folder_acl


def test_the_sidecars_are_restricted_although_the_database_is_refused(
    tmp_path, monkeypatch
):
    """Only the calls for the database fail; the others are real."""
    from wattracker import db

    folder = tmp_path / "shared"
    folder.mkdir()
    _icacls(str(folder), "/grant", f"{USERS_SID}:(OI)(CI)(M)")
    folder_acl = _icacls(str(folder)).stdout
    path = str(folder / "wt.db")
    monkeypatch.setenv("WATTRACKER_DB", path)
    run, granted = subprocess.run, []

    def refuse_the_database(argv, *args, **kwargs):
        if kwargs.get("check") and argv[1] == path:
            raise subprocess.CalledProcessError(5, argv)
        if "/grant:r" in argv:
            granted.append(argv[1])
        return run(argv, *args, **kwargs)

    monkeypatch.setattr(config.subprocess, "run", refuse_the_database)

    def connect_and_look():
        del granted[:]
        conn = db.connect()
        try:
            assert _names_the_path(path), "setup failed: nothing was refused"
            for suffix in ("-wal", "-shm"):
                assert not _names_the_path(path + suffix), suffix
        finally:
            conn.close()
        return list(granted)

    both = [path + "-wal", path + "-shm"]
    assert connect_and_look() == both
    assert connect_and_look() == []
    for _ in range(2):
        for name in both:
            os.remove(name)
        assert connect_and_look() == both
    assert _icacls(str(folder)).stdout == folder_acl


def test_a_restore_accepts_what_a_relocated_database_leaves_behind(
    tmp_path, monkeypatch
):
    """An open database cannot be deleted here, which is why an empty -wal
    without one is known to be unused."""
    from wattracker import backup, db, restore_backup

    path = str(tmp_path / "wt.db")
    monkeypatch.setenv("WATTRACKER_DB", path)
    db.init_db()
    backup.create_backup("manual")
    conn = db.connect()
    with pytest.raises(PermissionError):
        os.remove(path)
    conn.close()
    os.remove(path)
    assert os.path.getsize(path + "-wal") == 0 and os.path.exists(path + "-shm")

    assert restore_backup.restore(1, server_check=lambda: (False, "")) == 0
    _check_live_database(path)


# ----------------------------------------------------------------- the DPAPI


def test_dpapi_round_trip_through_the_real_ctypes_backend():
    """CryptProtectData/CryptUnprotectData, with no backend injected."""
    marker = windows_secrets.protect_password("correct horse", "wattracker-test", 42)

    assert marker.startswith("dpapi1$")
    assert windows_secrets.unprotect_password(marker, "wattracker-test", 42) == (
        "correct horse"
    )


def test_real_dpapi_refuses_another_user_s_entropy():
    """The entropy is what stops one rider's blob decoding for another."""
    marker = windows_secrets.protect_password("correct horse", "wattracker-test", 42)

    with pytest.raises(windows_secrets.DPAPIError):
        windows_secrets.unprotect_password(marker, "wattracker-test", 43)
    with pytest.raises(windows_secrets.DPAPIError):
        windows_secrets.unprotect_password(marker, "other-service", 42)


# ---------------------------------------------------------- the known folder

#: The real profile, captured at IMPORT time - before any fixture runs. See
#: the test below for why a value captured later would be useless.
_REAL_USERPROFILE = os.environ.get("USERPROFILE")

_ASK_SHELL32 = (
    "from wattracker import paths;"
    "print(paths._windows_documents_known_folder() or '')"
)


def test_the_real_known_folder_call_resolves_to_a_real_directory():
    """shell32.SHGetKnownFolderPath, unmocked - and it needs its own process.

    A rider whose Documents folder OneDrive has redirected is what the call
    exists for, and a monkeypatched stub cannot fail on that case. Reaching the
    real call takes more than unpatching, though:

    conftest's autouse ``isolated_env`` moves ``USERPROFILE`` into a sandbox -
    rightly, since without it the suite reads the rider's real folders. The
    known-folder answer is then decided by the FIRST call in the process:
    asked once under the sandbox profile it returns ERROR_FILE_NOT_FOUND
    (0x80070002) and keeps returning None afterwards, even once the real
    profile is restored. So the call is not merely patched here, it is
    poisoned for the life of the process, and no in-process unpatching helps.

    A child process with the real profile is therefore the only honest way to
    ask. That is also what makes this test worth having: the failure it would
    catch - shell32 refusing, or naming somewhere that does not exist - is
    invisible to every mocked test in the suite.
    """
    proc = subprocess.run(
        [sys.executable, "-c", _ASK_SHELL32],
        capture_output=True, text=True, timeout=60,
        env={**os.environ, "USERPROFILE": _REAL_USERPROFILE},
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    )
    known = proc.stdout.strip()

    assert proc.returncode == 0, proc.stderr
    assert known, "shell32 gave no Documents known folder"
    assert os.path.isabs(known)
    assert os.path.isdir(known)
