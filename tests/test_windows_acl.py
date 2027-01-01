r"""Windows owner-only ACL enforcement in ``config._restrict``.

POSIX ``chmod`` is inert on Windows (it only flips the read-only bit and sets no
ACL), so a data dir relocated onto a volume whose inherited ACL grants other
local accounts read access would leak the session secret and password hashes.
``config._restrict`` therefore applies an owner-only ACL via ``icacls`` on
Windows. These tests are platform-neutral: the Windows branch is exercised on
macOS/Linux by monkeypatching ``os.name`` and the ``icacls`` subprocess call.

The argv[0] assertions below are a security control, not a formatting
preference. ``subprocess.run`` with a list and no ``shell=True`` reaches
``CreateProcessW`` with ``lpApplicationName=NULL``, and Windows then resolves a
bare program name starting from the calling executable's own directory and the
current working directory - BOTH ahead of System32. The connector is a portable
.exe, and ``_restrict`` runs on its very first code path, so a bare "icacls"
would execute an ``icacls.exe`` planted beside that download, silently
(CREATE_NO_WINDOW + capture_output), on every launch and every config save. The
absolute ``%SystemRoot%\System32\icacls.exe`` skips the search entirely. If a
future edit reverts to the bare name these tests must fail, which is what
``test_windows_icacls_is_never_a_bare_or_relative_name`` exists to guarantee
even if the exact-argv assertions are ever loosened.
"""
import gc
import getpass
import logging
import ntpath
import os
import sqlite3
import subprocess
import threading
import time
import types
import weakref
from contextlib import closing

import pytest

from wattracker import config
from wattracker import db as _db  # here, so not first while os.name is patched

_read_only_uri = _db.read_only_uri  # one test replaces it

#: Stand-in for a real Windows %SystemRoot%. Set explicitly in the tests rather
#: than relied on from the environment, because the machines this suite runs on
#: do not have one.
FAKE_SYSTEM_ROOT = r"C:\Windows"


def _expected_icacls() -> str:
    """The absolute path _restrict_windows_acl must invoke.

    Built with the same os.path.join the implementation uses, so this stays
    honest on POSIX (where the separator differs) without hardcoding a
    platform-specific literal.
    """
    return os.path.join(FAKE_SYSTEM_ROOT, "System32", "icacls.exe")


#: What icacls prints for a /findsid that matched nothing. CAPTURED from
#: Windows 11 build 26100, not reasoned: the miss carries its own line ABOVE
#: the summary, so a miss is TWO lines and not one. Reading it as one is what
#: left the gate in ``config._acl_needs_reset`` resetting every path.
FINDSID_NO_MATCH = (
    "No files with a matching SID was found\n"
    "Successfully processed 1 files; Failed processing 0 files\n"
)


def _findsid_match(path):
    """What icacls prints for a /findsid that DID match. Captured, as above.

    The path is echoed behind a "SID Found: " label and carries a trailing
    period, so a substring test reads it and an equality test would not.
    """
    return (
        f"SID Found: {path}.\n"
        "Successfully processed 1 files; Failed processing 0 files\n"
    )


def _capture_run(monkeypatch, stdout=None, stderr=None):
    """Patch getpass + subprocess.run + %SystemRoot%; return the recorded argv.

    ``stdout`` is what the fake icacls writes; pass a callable to vary it per
    argv. It defaults to None - i.e. output that the /findsid probe cannot read
    - which is deliberately the INCONCLUSIVE case, so every test that does not
    care about the probe still exercises the reset-then-grant path it was
    written for. Tests that care pass FINDSID_NO_MATCH or _findsid_match().
    """
    calls = []

    def fake_run(argv, *args, **kwargs):
        calls.append((argv, args, kwargs))
        out = stdout(argv) if callable(stdout) else stdout
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr=stderr)

    monkeypatch.setattr(getpass, "getuser", lambda: "alice")
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setenv("SystemRoot", FAKE_SYSTEM_ROOT)
    return calls


def _grants(calls):
    """Just the owner-only grant calls.

    Each _restrict spawns a /findsid probe (possibly several), then - only if
    the probe says the path already carries a foreign ace, or could not say -
    a /reset, then the grant. Tests about WHAT is granted want the grant;
    picking it by flag rather than by index keeps them readable and
    order-independent.
    """
    return [c for c in calls if "/grant:r" in c[0]]


def _resets(calls):
    return [c for c in calls if c[0][-1] == "/reset"]


def _probes(calls):
    return [c for c in calls if "/findsid" in c[0]]


# ----------------------------------------------------------------- POSIX branch
def test_posix_uses_chmod_and_never_touches_acl(tmp_path, monkeypatch):
    """On non-Windows, _restrict chmods and never spawns icacls / the ACL helper."""
    monkeypatch.setattr(os, "name", "posix")

    chmods = []
    monkeypatch.setattr(os, "chmod", lambda p, m: chmods.append((p, m)))

    acl_calls = []
    monkeypatch.setattr(
        config, "_restrict_windows_acl", lambda p, d: acl_calls.append((p, d))
    )
    run_calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: run_calls.append(a))

    f = tmp_path / "config.json"
    f.write_text("{}")
    config._restrict(str(f), 0o600)

    assert chmods == [(str(f), 0o600)]
    assert acl_calls == []  # ACL helper untouched
    assert run_calls == []  # no subprocess spawned


# --------------------------------------------------------------- Windows branch
def test_windows_file_builds_owner_only_icacls_argv(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "name", "nt")
    calls = _capture_run(monkeypatch)

    f = tmp_path / "wattracker.db"
    f.write_text("x")
    config._restrict(str(f), 0o600, is_dir=False)

    # probe (inconclusive under the default fake -> reset), /reset, grant
    assert len(calls) == 3
    assert calls[0][0] == [
        _expected_icacls(), str(f), "/findsid", "*S-1-5-32-545"
    ]
    assert calls[1][0] == [_expected_icacls(), str(f), "/reset"]
    assert calls[2][0] == [
        _expected_icacls(), str(f), "/inheritance:r", "/grant:r", "alice:F"
    ]
    # never shell=True, on any call
    assert all(c[2].get("shell", False) is False for c in calls)


def test_windows_icacls_gets_no_console_of_its_own(tmp_path, monkeypatch):
    """The connector's frozen build is windowed, so an icacls child would flash.

    A GUI process has no console to lend, so Windows gives each console child a
    brand new one. _restrict runs on every config_dir() call, so the rider sees
    a burst of console windows open and shut on each launch - which reads as a
    crash, and is how a silently-exiting connector was misdiagnosed for a
    session. CREATE_NO_WINDOW is the whole fix.
    """
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    calls = _capture_run(monkeypatch)

    f = tmp_path / "connector.json"
    f.write_text("{}")
    config._restrict(str(f), 0o600, is_dir=False)

    # EVERY spawn, or whichever one was missed is the one that flashes.
    assert calls  # not vacuous
    assert [c[2].get("creationflags") for c in calls] == [0x08000000] * len(calls)


def test_windows_icacls_creationflags_survive_a_missing_flag(tmp_path, monkeypatch):
    """The flag is Windows-only, and these tests fake Windows on POSIX.

    Reading it off the module with getattr rather than naming it directly is
    what keeps this file runnable on the machines most of the suite runs on.
    """
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.delattr(subprocess, "CREATE_NO_WINDOW", raising=False)
    calls = _capture_run(monkeypatch)

    f = tmp_path / "connector.json"
    f.write_text("{}")
    config._restrict(str(f), 0o600, is_dir=False)

    assert calls  # not vacuous
    assert [c[2].get("creationflags") for c in calls] == [0] * len(calls)


def test_windows_dir_gets_inheritable_owner_only_grant(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "name", "nt")
    calls = _capture_run(monkeypatch)

    d = tmp_path / "datadir"
    d.mkdir()
    config._restrict(str(d), 0o700, is_dir=True)

    argv = _grants(calls)[0][0]
    assert argv == [
        _expected_icacls(),
        str(d),
        "/inheritance:r",
        "/grant:r",
        "alice:(OI)(CI)F",
    ]


def test_windows_infers_dir_vs_file_from_path(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "name", "nt")
    calls = _capture_run(monkeypatch)

    d = tmp_path / "inferdir"
    d.mkdir()
    f = tmp_path / "infer.db"
    f.write_text("x")

    config._restrict(str(d), 0o700)  # is_dir omitted -> inferred True
    config._restrict(str(f), 0o600)  # is_dir omitted -> inferred False

    grants = _grants(calls)
    assert grants[0][0][-1] == "alice:(OI)(CI)F"
    assert grants[1][0][-1] == "alice:F"


def test_windows_path_with_spaces_stays_one_argv_element(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "name", "nt")
    calls = _capture_run(monkeypatch)

    f = tmp_path / "my data dir" / "config.json"
    f.parent.mkdir()
    f.write_text("{}")
    config._restrict(str(f), 0o600, is_dir=False)

    # The path must be a single argument, not shell-split on the spaces - on
    # every spawn, since any one taking it as two would touch the wrong file
    # (or fail and leave the real one untouched). For the probe that would be
    # a silent false negative: no match found on a path that was never looked
    # at, and the reset skipped on a path that needed it.
    for argv, _a, _k in calls:
        assert argv[1] == str(f)
        assert " " in argv[1]
    assert len(_grants(calls)[0][0]) == 5
    assert len(_resets(calls)[0][0]) == 3
    assert len(_probes(calls)[0][0]) == 4


# ------------------------------------------ argv[0] must not be searched for
def test_windows_icacls_is_never_a_bare_or_relative_name(tmp_path, monkeypatch):
    """The binary-planting regression guard, stated as a property.

    With ``lpApplicationName=NULL`` - which is what passing a list to
    subprocess.run gives you - CreateProcessW searches the calling
    executable's directory and the current working directory BEFORE System32.
    The connector is a portable .exe and _restrict is the first thing its
    __main__ reaches, so a bare "icacls" means an attacker-supplied
    ``icacls.exe`` dropped next to the download runs as the rider on every
    launch, every config save and every log rotation - invisibly, because the
    call is CREATE_NO_WINDOW with capture_output.

    Asserted as a property rather than an exact string so that ANY relative
    form (``icacls``, ``icacls.exe``, ``.\\icacls.exe``, ``System32\\icacls.exe``)
    fails, not only the one that was there before.
    """
    monkeypatch.setattr(os, "name", "nt")
    calls = _capture_run(monkeypatch)

    d = tmp_path / "datadir"
    d.mkdir()
    f = tmp_path / "wattracker.db"
    f.write_text("x")
    config._restrict(str(d), 0o700, is_dir=True)
    config._restrict(str(f), 0o600, is_dir=False)

    # a probe, a /reset and a grant for each of the two paths
    assert len(calls) == 6
    for argv, _args, _kwargs in calls:
        program = argv[0]
        # Not the bare name, under any spelling.
        assert os.path.basename(program) == "icacls.exe"
        assert program != "icacls"
        assert program != "icacls.exe"
        # Absolute, so no search happens at all. ntpath is used explicitly:
        # this asserts what WINDOWS would consider absolute, and these tests
        # run on POSIX where "C:\\Windows\\..." is just a relative filename.
        assert ntpath.isabs(program.replace("/", "\\")), program
        # And rooted in the system directory, not in whatever the process's
        # own directory or CWD happens to be.
        assert program.startswith(FAKE_SYSTEM_ROOT)


def test_windows_icacls_path_follows_systemroot(tmp_path, monkeypatch):
    """A relocated Windows install (%SystemRoot% is not always C:\\Windows).

    Reading the environment rather than hardcoding C:\\Windows keeps the fix
    from becoming a broken no-op on such a machine, which would silently
    reinstate the unrestricted-ACL finding the whole function exists to close.
    """
    monkeypatch.setattr(os, "name", "nt")
    calls = _capture_run(monkeypatch)
    monkeypatch.setenv("SystemRoot", r"D:\WinNT")

    f = tmp_path / "wattracker.db"
    f.write_text("x")
    config._restrict(str(f), 0o600, is_dir=False)

    expected = os.path.join(r"D:\WinNT", "System32", "icacls.exe")
    assert calls  # not vacuous
    assert [c[0][0] for c in calls] == [expected] * len(calls)


def test_windows_icacls_path_falls_back_when_systemroot_is_missing(monkeypatch):
    """Windows always sets %SystemRoot%; be defined anyway if it is absent.

    An empty or missing value must still produce an ABSOLUTE path. Guessing
    C:\\Windows wrongly degrades to the same best-effort no-op a missing
    icacls already gives (the caller swallows it); falling back to the bare
    name would degrade to running the planted binary.
    """
    monkeypatch.delenv("SystemRoot", raising=False)
    assert config._icacls_path() == os.path.join(
        r"C:\Windows", "System32", "icacls.exe"
    )

    monkeypatch.setenv("SystemRoot", "")
    assert config._icacls_path() == os.path.join(
        r"C:\Windows", "System32", "icacls.exe"
    )


# -------------------------------------------------------- failure is swallowed
def test_windows_icacls_nonzero_exit_swallowed(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(getpass, "getuser", lambda: "alice")

    def boom(argv, *a, **k):
        raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(subprocess, "run", boom)

    f = tmp_path / "wattracker.db"
    f.write_text("x")
    config._restrict(str(f), 0o600, is_dir=False)  # must not raise


def test_windows_icacls_missing_swallowed(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(getpass, "getuser", lambda: "alice")

    def missing(argv, *a, **k):
        raise FileNotFoundError("icacls not found")

    monkeypatch.setattr(subprocess, "run", missing)

    f = tmp_path / "wattracker.db"
    f.write_text("x")
    config._restrict(str(f), 0o600, is_dir=False)  # must not raise


def test_windows_clears_explicit_aces_before_granting(tmp_path, monkeypatch):
    r"""/inheritance:r and /grant:r together cannot produce an owner-only acl.

    ``/inheritance:r`` removes only INHERITED aces, and ``/grant:r`` replaces
    aces only for the user it names, so an explicit ace belonging to anyone
    else survives both. Confirmed on Windows 11: a directory carrying an
    explicit ``BUILTIN\Users:(OI)(CI)(R)`` still carried it afterwards, and
    the ``wattracker.db`` created inside then inherited it as
    ``Users:(I)(R)`` - every local standard account able to read the session
    secret, LLM api key and password hashes, which is the exact exposure this
    function exists to close.

    ``/reset`` drops the explicit aces, and it has to be its own spawn:
    icacls rejects it alongside ``/inheritance:r`` ("Invalid parameter").
    Order is the property under test - a reset AFTER the grant undoes it.
    """
    monkeypatch.setattr(os, "name", "nt")
    d = tmp_path / "datadir"
    d.mkdir()
    # A path that already carries BUILTIN\Users, so the probe says "reset".
    calls = _capture_run(monkeypatch, stdout=_findsid_match(str(d)))

    config._restrict(str(d), 0o700, is_dir=True)

    assert [c[0][2:] for c in calls] == [
        ["/findsid", "*S-1-5-32-545"],
        ["/reset"],
        ["/inheritance:r", "/grant:r", "alice:(OI)(CI)F"],
    ]


def test_windows_grant_still_runs_when_the_reset_fails(tmp_path, monkeypatch):
    """A failed reset must not cost us the grant.

    Without the reset this function is exactly what it was before, and that
    was not nothing: inherited aces still get severed and the owner still
    gets full control. Skipping the grant because the reset failed would
    trade a partial fix for no fix.
    """
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(getpass, "getuser", lambda: "alice")
    monkeypatch.setenv("SystemRoot", FAKE_SYSTEM_ROOT)

    seen = []

    f = tmp_path / "wattracker.db"
    f.write_text("x")

    def fake_run(argv, *a, **k):
        seen.append(argv)
        if argv[-1] == "/reset":
            raise subprocess.CalledProcessError(1, argv)
        return subprocess.CompletedProcess(argv, 0, stdout=_findsid_match(str(f)))

    monkeypatch.setattr(subprocess, "run", fake_run)

    config._restrict(str(f), 0o600, is_dir=False)  # must not raise

    assert [argv[2:] for argv in seen] == [
        ["/findsid", "*S-1-5-32-545"],
        ["/reset"],
        ["/inheritance:r", "/grant:r", "alice:F"],
    ]


def test_windows_warns_when_the_reset_outlives_the_grant(
    tmp_path, monkeypatch, caplog
):
    """The one ordering that ends WIDER than it started.

    /reset restores the inherited default and the grant is what narrows it
    again, so a reset that lands followed by a grant that does not leaves the
    path carrying whatever its parent grants - worse than never having been
    touched. So it has words of its own: a silent no-op is precisely how the original unrestricted-acl
    finding survived long enough to need a security review.
    """
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(getpass, "getuser", lambda: "alice")
    monkeypatch.setenv("SystemRoot", FAKE_SYSTEM_ROOT)

    d = tmp_path / "datadir"
    d.mkdir()

    def fake_run(argv, *a, **k):
        if "/findsid" in argv:
            return subprocess.CompletedProcess(
                argv, 0, stdout=_findsid_match(str(d))
            )
        if argv[-1] == "/reset":
            return subprocess.CompletedProcess(argv, 0)
        raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(subprocess, "run", fake_run)

    with caplog.at_level(logging.WARNING, logger=config._log.name):
        for _ in range(3):
            config._restrict(str(d), 0o700, is_dir=True)  # must not raise

    assert [r.levelname for r in caplog.records] == ["WARNING"]
    assert str(d) in caplog.records[0].getMessage()
    assert "now has the permissions of the folder" in caplog.records[0].getMessage()


def test_windows_a_refusal_is_reported_once_per_file(tmp_path, monkeypatch, caplog):
    """In plain words, and not on every attempt: some volumes always refuse."""
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(getpass, "getuser", lambda: "alice")
    _refuse_everything(monkeypatch)
    f = tmp_path / "config.json"
    f.write_text("x")
    with caplog.at_level(logging.WARNING, logger=config._log.name):
        for _ in range(3):
            config._restrict(str(f), 0o600, once=True)
            config._restrict(str(f), 0o600)
        (record,) = caplog.records
        assert record.levelname == "WARNING" and record.exc_info is None
        assert record.getMessage() == (
            f"Could not limit {f} to your Windows account. Other people who use "
            "this computer may be able to read it. If it is on a drive that does "
            "not support Windows file permissions, move it to one that does."
        )
        _swap_in(f)
        for _ in range(3):
            config._restrict(str(f), 0o600)
    assert len(caplog.records) == 2


def test_windows_a_refusal_without_a_file_id_is_reported_once(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(config, "_file_identity", lambda path: None)
    _refuse_everything(monkeypatch)
    f = tmp_path / "config.json"
    f.write_text("x")
    with caplog.at_level(logging.WARNING, logger=config._log.name):
        for _ in range(3):
            config._restrict(str(f), 0o600, once=True)
    assert len(caplog.records) == 1


def test_windows_a_widened_acl_is_reported_after_an_ordinary_refusal(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(os, "name", "nt")
    f = tmp_path / "config.json"
    f.write_text("x")
    with caplog.at_level(logging.WARNING, logger=config._log.name):
        _refuse_everything(monkeypatch)
        config._restrict(str(f), 0o600)

        def out(argv):
            if "/grant:r" in argv:
                raise subprocess.CalledProcessError(5, argv)
            return _findsid_match(str(f))

        _capture_run(monkeypatch, stdout=out)
        config._restrict(str(f), 0o600)
        _refuse_everything(monkeypatch)
        config._restrict(str(f), 0o600)
    first, second = (r.getMessage() for r in caplog.records)
    assert "permissions of the folder" not in first
    assert "permissions of the folder" in second


def test_windows_a_file_that_is_gone_is_not_reported(tmp_path, monkeypatch, caplog):
    """SQLite deletes its sidecars, which can be while icacls looks at one."""
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(getpass, "getuser", lambda: "alice")
    monkeypatch.setenv("SystemRoot", FAKE_SYSTEM_ROOT)

    f = tmp_path / "wt.db-wal"
    f.write_text("x")

    def gone(argv, *a, **k):
        f.unlink(missing_ok=True)
        raise subprocess.CalledProcessError(2, argv)

    monkeypatch.setattr(subprocess, "run", gone)
    with caplog.at_level(logging.WARNING, logger=config._log.name):
        config._restrict(str(f), 0o600)  # must not raise

    assert caplog.records == []


def test_windows_no_username_skips_icacls(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(getpass, "getuser", lambda: "")
    monkeypatch.delenv("USERNAME", raising=False)

    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(a))

    f = tmp_path / "wattracker.db"
    f.write_text("x")
    config._restrict(str(f), 0o600, is_dir=False)

    assert calls == []  # no user resolvable -> nothing spawned, no crash


def test_windows_db_sidecars_all_locked_via_restrict_db_files(tmp_path, monkeypatch):
    """db._restrict_db_files delegates to config._restrict for db + wal + shm."""
    from wattracker import db

    monkeypatch.setattr(os, "name", "nt")
    calls = _capture_run(monkeypatch)

    base = tmp_path / "wattracker.db"
    for suffix in ("", "-wal", "-shm"):
        p = tmp_path / ("wattracker.db" + suffix)
        p.write_text("x")

    db._restrict_db_files(str(base))

    locked = {c[0][1] for c in calls}
    assert locked == {
        str(base),
        str(base) + "-wal",
        str(base) + "-shm",
    }
    # sidecars are files -> plain full-control grant, not the dir (OI)(CI) form
    assert all(c[0][-1] == "alice:F" for c in _grants(calls))
    # and each of the three got its explicit aces cleared first
    assert {c[0][1] for c in _resets(calls)} == locked


# ---------------------------------------------- the /reset is gated on a probe
#
# WHY the gate is itself a security control, and not a spawn-count optimisation:
# /reset restores the PARENT's inheritable ACL, and Windows evaluates a DACL at
# CreateFile time, so a handle another local account opens between the reset and
# the grant keeps its access indefinitely. That window is harmless under an
# already-locked parent, but db_path() hands back a WATTRACKER_DB override
# verbatim and nothing restricts ITS parent - so an unconditional reset would
# widen D:\shared\wt.db (+ -wal, -shm) to that volume's default at every app
# start, on files no earlier version ever widened. Probing first means the reset
# only ever runs on a path that is ALREADY exposed, where the window grants
# nothing that was not already granted.
#
# The probe reads STDOUT, not the return code: /findsid is a reporting verb and
# exits 0 whether or not it matched, so a returncode-only check would make the
# reset either never or always run. The shapes asserted here were captured on
# Windows 11 build 26100; the earlier reasoned ones were wrong.


def test_windows_probe_finding_a_foreign_ace_runs_the_reset(tmp_path, monkeypatch):
    """A path that already names BUILTIN\\Users must still get its /reset."""
    monkeypatch.setattr(os, "name", "nt")
    f = tmp_path / "wattracker.db"
    f.write_text("x")
    calls = _capture_run(monkeypatch, stdout=_findsid_match(str(f)))

    config._restrict(str(f), 0o600, is_dir=False)

    assert len(_resets(calls)) == 1
    assert len(_grants(calls)) == 1


def test_windows_probe_finding_nothing_skips_the_reset_and_still_grants(
    tmp_path, monkeypatch
):
    """The regression this gate exists to prevent, stated directly.

    An already-clean path must NOT be reset: the reset would hand it its
    parent's ACL for the length of one spawn, and on a relocated WATTRACKER_DB
    nothing restricts that parent. The grant is not optional though - severing
    inheritance and narrowing to the owner is the whole job.
    """
    monkeypatch.setattr(os, "name", "nt")
    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)

    f = tmp_path / "wattracker.db"
    f.write_text("x")
    config._restrict(str(f), 0o600, is_dir=False)

    assert _resets(calls) == []  # nothing foreign found -> no window opened
    assert [c[0][2:] for c in _grants(calls)] == [
        ["/inheritance:r", "/grant:r", "alice:F"]
    ]


def test_windows_probe_covers_users_everyone_and_authenticated_users(
    tmp_path, monkeypatch
):
    r"""All three principals that make a path readable by another account.

    Numerical ``*``-prefixed SIDs, never friendly names: ``BUILTIN\Users`` is
    ``VORDEFINIERT\Benutzer`` on a German Windows, and a name that does not
    resolve makes the probe silently find nothing - which skips the reset on a
    path that needed it, i.e. reinstates the exposure this PR closes.
    """
    monkeypatch.setattr(os, "name", "nt")
    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)

    f = tmp_path / "wattracker.db"
    f.write_text("x")
    config._restrict(str(f), 0o600, is_dir=False)

    assert [c[0][3] for c in _probes(calls)] == [
        "*S-1-5-32-545",  # BUILTIN\Users
        "*S-1-1-0",  # Everyone
        "*S-1-5-11",  # NT AUTHORITY\Authenticated Users
    ]


def test_windows_probe_stops_at_the_first_sid_it_finds(tmp_path, monkeypatch):
    """One hit is enough to decide; the remaining SIDs are not worth a spawn."""
    monkeypatch.setattr(os, "name", "nt")
    f = tmp_path / "wattracker.db"
    f.write_text("x")

    def out(argv):
        if argv[-1] == "*S-1-1-0":  # Everyone: the second SID probed
            return _findsid_match(str(f))
        return FINDSID_NO_MATCH

    calls = _capture_run(monkeypatch, stdout=out)
    config._restrict(str(f), 0o600, is_dir=False)

    assert [c[0][3] for c in _probes(calls)] == ["*S-1-5-32-545", "*S-1-1-0"]
    assert len(_resets(calls)) == 1


def test_windows_probe_never_recurses_into_the_tree(tmp_path, monkeypatch):
    """/T would walk a whole data dir on every config save. The probe is per-path."""
    monkeypatch.setattr(os, "name", "nt")
    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)

    d = tmp_path / "datadir"
    d.mkdir()
    config._restrict(str(d), 0o700, is_dir=True)

    for argv, _a, _k in _probes(calls):
        assert "/T" not in argv and "/t" not in argv
        assert argv[2:] == ["/findsid", argv[3]]


# ------------------------------------------- a probe that cannot answer resets
#
# FAIL TOWARD RESETTING. Skipping the reset because the probe broke would leave
# the explicit foreign ace in place - the exact bug this branch exists to fix -
# and would do it silently. Resetting is what the code did before the probe, so
# it can never be worse than the status quo.


def _resets_despite(monkeypatch, tmp_path, **capture_kwargs):
    """Run _restrict with a misbehaving probe; return the recorded calls."""
    monkeypatch.setattr(os, "name", "nt")
    calls = _capture_run(monkeypatch, **capture_kwargs)
    f = tmp_path / "wattracker.db"
    f.write_text("x")
    config._restrict(str(f), 0o600, is_dir=False)  # must not raise
    return calls


def test_windows_probe_that_writes_to_stderr_resets_anyway(tmp_path, monkeypatch):
    calls = _resets_despite(
        monkeypatch, tmp_path, stdout=FINDSID_NO_MATCH, stderr="Access is denied.\n"
    )
    assert len(_resets(calls)) == 1
    assert len(_probes(calls)) == 1  # inconclusive short-circuits


@pytest.mark.parametrize(
    "stdout",
    [
        pytest.param(None, id="not-captured"),
        pytest.param(b"bytes", id="not-text"),
        pytest.param("", id="empty"),
        pytest.param("   \n\n", id="blank-only"),
        pytest.param("a\nb\nc\n", id="more-than-one-line"),
    ],
)
def test_windows_probe_output_of_an_unexpected_shape_resets_anyway(
    tmp_path, monkeypatch, stdout
):
    """Only "exactly one non-blank line that does not name the path" is a miss.

    Anything else is output this code does not understand - a different icacls,
    a localisation that wraps, a decode that mangled the path - and guessing
    "clean" from output we cannot read is how the reset silently stops running.
    """
    calls = _resets_despite(monkeypatch, tmp_path, stdout=stdout)
    assert len(_resets(calls)) == 1
    assert len(_probes(calls)) == 1


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(subprocess.CalledProcessError(1, ["icacls"]), id="nonzero-exit"),
        pytest.param(subprocess.TimeoutExpired(["icacls"], 15), id="timeout"),
        pytest.param(FileNotFoundError("icacls not found"), id="missing-icacls"),
        pytest.param(PermissionError("access denied"), id="access-denied"),
    ],
)
def test_windows_probe_that_raises_resets_anyway(tmp_path, monkeypatch, exc):
    """Every way the probe can blow up, including the OSError family.

    TimeoutExpired is included on purpose: it is a SubprocessError, so it lands
    in the same handler a non-zero exit does, and a probe hung on a stalled
    network mount must not be the reason a foreign ace survives.
    """
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(getpass, "getuser", lambda: "alice")
    monkeypatch.setenv("SystemRoot", FAKE_SYSTEM_ROOT)

    seen = []

    def fake_run(argv, *a, **k):
        seen.append(argv)
        if "/findsid" in argv:
            raise exc
        return subprocess.CompletedProcess(argv, 0, stdout="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    f = tmp_path / "wattracker.db"
    f.write_text("x")
    config._restrict(str(f), 0o600, is_dir=False)  # must not raise

    assert [argv[2:] for argv in seen] == [
        ["/findsid", "*S-1-5-32-545"],
        ["/reset"],
        ["/inheritance:r", "/grant:r", "alice:F"],
    ]


# --------------------------------- the kwargs every spawn is required to carry


def test_windows_every_icacls_spawn_checks_its_exit_code(tmp_path, monkeypatch):
    """check=True is load-bearing, not a default worth keeping tidy.

    Without it a non-zero grant raises nothing, so a path whose /reset landed
    and whose grant did not is left carrying its parent's ACL and NO warning
    fires at all - the warning lives in an except branch that a returncode
    alone never reaches. On the probe, check=False turns a failed /findsid into
    an empty-stdout "clean" answer and skips the reset.
    """
    monkeypatch.setattr(os, "name", "nt")
    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)

    d = tmp_path / "datadir"
    d.mkdir()
    config._restrict(str(d), 0o700, is_dir=True)

    assert calls  # not vacuous
    assert [c[2].get("check") for c in calls] == [True] * len(calls)


def test_windows_every_icacls_spawn_carries_a_timeout(tmp_path, monkeypatch):
    """db.py supports a WATTRACKER_DB on a network mount; icacls there can hang.

    A hang in the GRANT is the dangerous one: the path stays at whatever the
    reset left it - the parent's inherited ACL - permanently, and the warning
    that would have said so is in an except branch a hang never reaches.
    TimeoutExpired is a SubprocessError, so timeout= alone routes it there.
    """
    monkeypatch.setattr(os, "name", "nt")
    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)

    d = tmp_path / "datadir"
    d.mkdir()
    config._restrict(str(d), 0o700, is_dir=True)

    assert calls  # not vacuous
    for _argv, _a, kwargs in calls:
        timeout = kwargs.get("timeout")
        assert isinstance(timeout, (int, float)) and timeout > 0
        assert timeout == config._ACL_SPAWN_TIMEOUT
    assert issubclass(subprocess.TimeoutExpired, subprocess.SubprocessError)


def test_windows_every_icacls_spawn_captures_its_output(tmp_path, monkeypatch):
    """Two reasons, and the second one is new.

    icacls writes to the console, and the connector's frozen build has none -
    uncaptured output is what CREATE_NO_WINDOW is hiding. And the /findsid
    probe READS stdout: without capture_output there is nothing to read, and
    the probe answers "inconclusive" forever, which quietly re-widens every
    relocated WATTRACKER_DB the gate exists to protect.
    """
    monkeypatch.setattr(os, "name", "nt")
    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)

    d = tmp_path / "datadir"
    d.mkdir()
    config._restrict(str(d), 0o700, is_dir=True)

    assert calls  # not vacuous
    assert [c[2].get("capture_output") for c in calls] == [True] * len(calls)
    # and decoded, since the probe compares the path against stdout as text.
    # errors="replace" because a non-ASCII path under a console codepage that
    # does not match the ANSI one must degrade to replacement characters - a
    # UnicodeDecodeError here would surface as "probe failed" for a reason that
    # has nothing to do with the ACL.
    assert all(c[2].get("text") is True for c in calls)
    assert all(c[2].get("errors") == "replace" for c in calls)


def test_windows_grant_still_runs_when_the_reset_raises_oserror(
    tmp_path, monkeypatch
):
    """The reset's handler must catch OSError, not only SubprocessError.

    The likeliest real failures - icacls missing, the path gone, access denied -
    are OSErrors. If the reset's except were narrowed to SubprocessError the
    OSError would propagate to _restrict's own `except OSError`, which swallows
    it and skips the GRANT entirely: no inheritance severed, no owner-only ace,
    silently. Asserting "must not raise" would not notice, because _restrict
    swallows it either way - so this asserts the grant argv was still spawned.
    """
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(getpass, "getuser", lambda: "alice")
    monkeypatch.setenv("SystemRoot", FAKE_SYSTEM_ROOT)

    f = tmp_path / "wattracker.db"
    f.write_text("x")
    seen = []

    def fake_run(argv, *a, **k):
        seen.append(argv)
        if argv[-1] == "/reset":
            raise PermissionError("access is denied")
        return subprocess.CompletedProcess(argv, 0, stdout=_findsid_match(str(f)))

    monkeypatch.setattr(subprocess, "run", fake_run)

    config._restrict(str(f), 0o600, is_dir=False)  # must not raise

    assert [argv[2:] for argv in seen] == [
        ["/findsid", "*S-1-5-32-545"],
        ["/reset"],
        ["/inheritance:r", "/grant:r", "alice:F"],
    ]


def test_windows_probe_reads_a_path_echoed_without_a_summary(tmp_path, monkeypatch):
    """The path echo and the line count are two guards, not one.

    Every other match case here prints path + summary, which the "exactly one
    non-blank line" shape check already catches - so the path comparison sits
    behind it and a mutation deleting the comparison survives unnoticed. This
    is the case only the comparison can answer: one line, and that line is the
    matched path (a suppressed or absent summary). Reading it as a clean miss
    would skip the reset on a path that demonstrably carries a foreign ace.
    """
    monkeypatch.setattr(os, "name", "nt")
    f = tmp_path / "wattracker.db"
    f.write_text("x")
    calls = _capture_run(monkeypatch, stdout=f"{f}\n")

    config._restrict(str(f), 0o600, is_dir=False)

    assert len(_probes(calls)) == 1  # decided on the first sid
    assert len(_resets(calls)) == 1


def test_windows_probe_path_echo_is_matched_case_insensitively(
    tmp_path, monkeypatch
):
    """NTFS is case-insensitive and icacls may echo a differently-cased path.

    A case-sensitive compare would read a real match as a miss and skip the
    reset - a silent false negative, the one direction this must never fail in.
    """
    monkeypatch.setattr(os, "name", "nt")
    f = tmp_path / "wattracker.db"
    f.write_text("x")
    calls = _capture_run(monkeypatch, stdout=f"{str(f).upper()}\n")

    config._restrict(str(f), 0o600, is_dir=False)

    assert len(_resets(calls)) == 1


def test_windows_warns_when_an_oserror_kills_the_grant_after_a_reset(
    tmp_path, monkeypatch, caplog
):
    """The reset-outlives-the-grant warning must survive an OSError too.

    ``test_windows_warns_when_the_reset_outlives_the_grant`` only ever raises
    CalledProcessError, so narrowing the grant's except to SubprocessError
    leaves it green: the OSError would instead propagate into _restrict's own
    ``except OSError``, which swallows it at DEBUG. The path is then sitting on
    its parent's inherited ACL - the widest state this function can produce -
    and nobody is told. Missing icacls, a vanished path and access-denied are
    all OSErrors, so this is the likelier half of the failure, not the exotic
    one.
    """
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(getpass, "getuser", lambda: "alice")
    monkeypatch.setenv("SystemRoot", FAKE_SYSTEM_ROOT)

    d = tmp_path / "datadir"
    d.mkdir()

    def fake_run(argv, *a, **k):
        if "/findsid" in argv:
            return subprocess.CompletedProcess(
                argv, 0, stdout=_findsid_match(str(d))
            )
        if argv[-1] == "/reset":
            return subprocess.CompletedProcess(argv, 0, stdout="")
        raise PermissionError("access is denied")

    monkeypatch.setattr(subprocess, "run", fake_run)

    with caplog.at_level(logging.WARNING, logger=config._log.name):
        config._restrict(str(d), 0o700, is_dir=True)  # must not raise

    assert [r.levelname for r in caplog.records] == ["WARNING"]
    assert str(d) in caplog.records[0].getMessage()


def test_windows_probe_reads_the_real_two_line_miss_as_clean(
    tmp_path, monkeypatch
):
    """The defect the captured fixtures caught, pinned as its own test.

    Both answers are two lines, so a reader that requires exactly one calls
    every path inconclusive and resets unconditionally - reinstating the
    window this gate exists to close, on every app start.
    """
    monkeypatch.setattr(os, "name", "nt")
    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    f = tmp_path / "wattracker.db"
    f.write_text("x")

    assert config._acl_needs_reset(_expected_icacls(), str(f), {}) is False
    assert len(_probes(calls)) == 3  # all three sids walked, none matched


def test_windows_probe_resets_a_non_ascii_path_without_probing(
    tmp_path, monkeypatch
):
    """Outside ASCII the echo cannot be trusted, so the path resets.

    icacls writes the OEM codepage and text mode decodes the ANSI one. A
    mangled echo would read as a clean miss, which is the one direction this
    must not fail in.
    """
    monkeypatch.setattr(os, "name", "nt")
    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    f = tmp_path / "ライド.db"
    f.write_text("x")

    config._restrict(str(f), 0o600, is_dir=False)

    assert _probes(calls) == []  # not probed: the answer could not be read
    assert len(_resets(calls)) == 1


# ------------------------------------------------- once per file per process
#
# One /races page used to start 1024 icacls processes, because every connection
# and config load restricted the same paths again. ``once=True`` skips a path
# only while it still names the file that was fully restricted. Everything else
# must restrict again: a new file, a failed attempt, a path it cannot identify.


@pytest.fixture()
def wait(monkeypatch):
    """Call it to let that many seconds pass for the retry after a failure."""
    now = [1000.0]
    monkeypatch.setattr(config, "_now", lambda: now[0])

    def advance(seconds=config._ACL_RETRY_AFTER):
        now[0] += seconds

    return advance


@pytest.fixture()
def nt_data_dir(tmp_path, monkeypatch):
    """The default layout on "Windows": everything inside one data dir."""
    monkeypatch.delenv("WATTRACKER_DB")
    monkeypatch.setattr(os, "name", "nt")
    return tmp_path / "data"


def _targets(calls):
    """The paths granted, in order; clears the record for the next step."""
    out = [c[0][1] for c in _grants(calls)]
    del calls[:]
    return out


def _raise_refused(argv):
    raise subprocess.CalledProcessError(5, argv)


def _swap_in(path, text="{}"):
    """Put a different file at ``path``. The old one stays on disk under another
    name, so that a filesystem that reuses inodes cannot hand its number out."""
    new = path.with_name("swapped-in.tmp")
    new.write_text(text)
    if path.exists():
        os.rename(path, path.with_name(path.name + ".old"))
    os.rename(new, path)


def test_windows_repeated_connects_and_config_loads_spawn_nothing(
    nt_data_dir, monkeypatch
):
    from wattracker import db

    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    (nt_data_dir / "config.json").write_text("{}")
    db.connect().close()
    config.load_config()
    assert _targets(calls) == [
        str(nt_data_dir),
        str(nt_data_dir / "wattracker.db"),
        str(nt_data_dir / "config.json"),
    ]

    for _ in range(3):
        db.connect().close()
        config.load_config()
        db.init_db()

    assert calls == []


# WATTRACKER_DB names a database in a folder the app does not restrict, so
# nothing is inherited and each file is restricted on its own. conftest sets it.


@pytest.fixture()
def nt_relocated(tmp_path, monkeypatch):
    """The path of a relocated database on "Windows", which does not exist yet."""
    monkeypatch.setattr(os, "name", "nt")
    folder = tmp_path / "elsewhere"
    folder.mkdir()
    monkeypatch.setenv("WATTRACKER_DB", str(folder / "wt.db"))
    return folder / "wt.db"


def _files(path):
    return [str(path), f"{path}-wal", f"{path}-shm"]


def _keep_sidecar_inodes(path):
    """Call before something deletes the sidecars.

    Linux gives a freed inode number to the next file at once, and Python 3.12
    reports no creation time there, so the recreated file would pass for the old
    one. NTFS file IDs are not reused like that (see test_windows_real.py).
    """
    for suffix in ("-wal", "-shm"):
        os.link(f"{path}{suffix}", f"{path}{suffix}.kept")


def _add_user(conn):
    conn.execute(
        "INSERT INTO users (username, password_hash, created, onboarding_complete)"
        " VALUES (hex(randomblob(8)), 'x', 'x', 1)"
    )


def _write(conn):
    _add_user(conn)
    conn.commit()


def test_windows_a_relocated_database_is_restricted_before_it_has_content(
    nt_relocated, monkeypatch
):
    """First creation: each file is still empty when its grant runs, and the
    folder around them is left alone."""
    from wattracker import db

    sizes = []

    def out(argv):
        if "/grant:r" in argv and not argv[1].endswith("-shm"):
            sizes.append(os.path.getsize(argv[1]))
        return FINDSID_NO_MATCH

    calls = _capture_run(monkeypatch, stdout=out)
    conn = db.connect()
    try:
        assert sizes == [0, 0]
        assert _targets(calls) == _files(nt_relocated)
    finally:
        conn.close()


def test_windows_an_unchanged_relocated_database_spawns_nothing(
    nt_relocated, monkeypatch
):
    """Also when every connection is the last one, and when it has written."""
    from wattracker import db

    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    db.init_db()
    assert _targets(calls) == _files(nt_relocated)

    for path in (None, str(nt_relocated)) * 2:
        conn = db.connect(path)
        _write(conn)
        conn.close()
        db.connect(path, read_only=True).close()
        db.init_db()

    assert calls == []


def test_windows_a_replaced_relocated_database_is_restricted_on_connect(
    nt_relocated, monkeypatch
):
    from wattracker import db

    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    other = str(nt_relocated.with_name("other.db"))
    db.init_db(other)
    db.init_db()
    _targets(calls)
    # The closed connection left nothing that SQLite would apply to a new file.
    assert os.path.getsize(f"{nt_relocated}-wal") == 0

    for suffix in ("", "-wal", "-shm"):  # the old inodes stay in use
        os.rename(f"{nt_relocated}{suffix}", f"{nt_relocated}{suffix}.old")
    os.rename(other, nt_relocated)
    conn = db.connect()
    try:
        assert _targets(calls) == _files(nt_relocated)
        _write(conn)
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def test_windows_recreated_sidecars_are_restricted_on_connect(
    nt_relocated, monkeypatch
):
    """Another program can still be the last to close, and delete them."""
    from wattracker import db

    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    db.init_db()
    for turn in range(2):
        _targets(calls)
        for suffix in ("-wal", "-shm"):
            os.rename(f"{nt_relocated}{suffix}", f"{nt_relocated}{suffix}.{turn}")
        conn = db.connect()
        try:
            assert os.path.getsize(f"{nt_relocated}-wal") == 0
            assert _targets(calls) == _files(nt_relocated)[1:]
        finally:
            conn.close()


@pytest.mark.parametrize("refused", ["", "-wal", "-shm"])
def test_windows_a_refused_relocated_file_is_retried_on_connect(
    nt_relocated, monkeypatch, wait, refused
):
    """Only that one: the other two are restricted once, at the first connect."""
    from wattracker import db

    path = f"{nt_relocated}{refused}"
    failing = [True]

    def out(argv):
        if failing[0] and argv[1] == path:
            raise subprocess.CalledProcessError(5, argv)
        return FINDSID_NO_MATCH

    calls = _capture_run(monkeypatch, stdout=out)
    db.connect().close()
    assert _targets(calls) == _files(nt_relocated)
    db.connect().close()
    assert _targets(calls) == [path]
    for _ in range(3):
        db.connect().close()
    assert calls == []
    wait()
    db.connect().close()
    assert _targets(calls) == [path]

    failing[0] = False
    wait()
    db.connect().close()
    assert _targets(calls) == [path]
    db.connect().close()
    assert calls == []


def test_windows_sidecars_are_restricted_although_the_database_is_refused(
    nt_relocated, monkeypatch, wait
):
    """Before they have content, and again when they are new, even while the
    database waits for its next attempt. The folder is left alone."""
    from wattracker import db

    sizes = []

    def out(argv):
        if argv[1] == str(nt_relocated):
            raise subprocess.CalledProcessError(5, argv)
        if "/grant:r" in argv and argv[1].endswith("-wal"):
            sizes.append(os.path.getsize(argv[1]))
        return FINDSID_NO_MATCH

    calls = _capture_run(monkeypatch, stdout=out)
    db.init_db()
    assert _targets(calls) == [*_files(nt_relocated), str(nt_relocated)]
    for _ in range(3):
        conn = db.connect()
        try:
            assert calls == []
            _write(conn)
            assert os.path.getsize(f"{nt_relocated}-wal") > 0
        finally:
            conn.close()
    assert sizes == [0]

    for turn in range(2):
        for suffix in ("-wal", "-shm"):  # the old inodes stay in use
            os.rename(f"{nt_relocated}{suffix}", f"{nt_relocated}{suffix}.{turn}")
        conn = db.connect()
        try:
            assert _targets(calls) == _files(nt_relocated)[1:]
            _write(conn)
        finally:
            conn.close()
        db.connect().close()
        assert calls == []
    assert sizes == [0, 0, 0]


def test_windows_a_volume_that_refuses_everything_is_tried_twice_per_file(
    nt_relocated, monkeypatch, wait
):
    from wattracker import db

    calls = _capture_run(monkeypatch, stdout=_raise_refused)
    for _ in range(2):
        db.connect().close()
        assert _targets(calls) == _files(nt_relocated)
    for _ in range(3):
        db.connect().close()
        db.init_db()
    assert calls == []


def test_windows_an_unrelated_path_is_not_restricted_on_connect(
    nt_relocated, monkeypatch
):
    from wattracker import db

    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    db.connect(str(nt_relocated.with_name("other.db"))).close()
    assert calls == []
    assert os.listdir(nt_relocated.parent) == ["other.db"]  # closed as usual


def test_windows_another_spelling_of_the_database_counts_as_the_database(
    nt_relocated, monkeypatch
):
    from wattracker import db

    monkeypatch.chdir(nt_relocated.parent)
    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    db.connect("wt.db").close()
    assert _targets(calls) == _files("wt.db")
    db.connect().close()
    assert calls == []

    os.link(nt_relocated, "link.db")
    db.connect("link.db").close()
    assert _targets(calls) == _files("link.db")


def test_windows_reading_neither_creates_nor_needs_the_sidecar_check(
    nt_relocated, monkeypatch
):
    from wattracker import db

    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    with pytest.raises(sqlite3.OperationalError):
        db.connect(read_only=True)
    assert os.listdir(nt_relocated.parent) == []

    nt_relocated.write_bytes(b"")
    db.connect(read_only=True).close()
    assert _targets(calls) == [str(nt_relocated)]


def test_windows_closing_folds_committed_data_into_the_database(
    nt_relocated, monkeypatch
):
    """A -wal that stays must be empty, or it would be applied to whatever
    database is put in place of this one. Uncommitted work is dropped."""
    from wattracker import db

    _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    db.init_db()
    conn = db.connect()
    _write(conn)
    _add_user(conn)
    assert os.path.getsize(f"{nt_relocated}-wal") > 0
    conn.close()
    conn.close()  # harmless, as for any connection

    assert os.path.getsize(f"{nt_relocated}-wal") == 0
    copy = nt_relocated.with_name("copy.db")
    copy.write_bytes(nt_relocated.read_bytes())
    with closing(sqlite3.connect(copy)) as alone:
        assert alone.execute("SELECT count(*) FROM users").fetchone() == (1,)


@pytest.mark.parametrize("own", [True, False], ids=["own", "other-program"])
def test_windows_closing_leaves_the_wal_to_a_connection_that_reads_it(
    nt_relocated, monkeypatch, own
):
    from wattracker import db

    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    db.init_db()
    _targets(calls)
    writer = db.connect()
    reader = db.connect() if own else sqlite3.connect(nt_relocated)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM users").fetchall()
    _write(writer)
    began = time.monotonic()
    writer.close()
    assert time.monotonic() - began < 5  # no wait for the reader
    assert os.path.getsize(f"{nt_relocated}-wal") > 0

    _keep_sidecar_inodes(nt_relocated)
    reader.close()  # another program deletes it, as SQLite always does
    assert os.path.exists(f"{nt_relocated}-wal") is own
    assert not own or os.path.getsize(f"{nt_relocated}-wal") == 0
    with closing(db.connect()) as conn:
        assert conn.execute("SELECT count(*) FROM users").fetchone()[0] == 1
    assert _targets(calls) == ([] if own else _files(nt_relocated)[1:])


def _users(path):
    """How many users the database file holds on its own."""
    uri = _read_only_uri(str(path)) + "&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        return conn.execute("SELECT count(*) FROM users").fetchone()[0]


def test_windows_a_busy_wal_is_left_to_sqlite_even_if_it_is_freed_at_once(
    nt_relocated, monkeypatch
):
    """Another program reads during the attempt to fold, and is gone before the
    close. That is an ordinary last close."""
    from wattracker import db

    _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    db.init_db()
    writer, reader = db.connect(), sqlite3.connect(nt_relocated)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM users").fetchall()
    _write(writer)
    outcomes, late = [], []

    def execute(self, sql, *args):
        cursor = sqlite3.Connection.execute(self, sql, *args)
        if "wal_checkpoint" not in sql:
            return cursor
        row = cursor.fetchone()
        outcomes.append(row[0])
        reader.close()
        return types.SimpleNamespace(fetchone=lambda: row)

    monkeypatch.setattr(db._SidecarKeepingConnection, "execute", execute)
    monkeypatch.setattr(db, "_fold_late_commit", lambda *args: late.append(args))
    writer.close()

    assert outcomes == [1] and late == []
    assert not os.path.exists(f"{nt_relocated}-wal")
    assert _users(nt_relocated) == 1


def test_windows_sidecars_are_not_kept_where_files_cannot_be_identified(
    nt_relocated, monkeypatch
):
    from wattracker import db

    _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    for module in (config, db):
        monkeypatch.setattr(module, "_file_identity", lambda path: None)
    db.init_db()
    assert os.listdir(nt_relocated.parent) == ["wt.db"]


@pytest.fixture()
def late_commit(nt_relocated, monkeypatch):
    """Another program commits and closes between our checkpoint and our close,
    and leaves the -wal to us."""
    from wattracker import db

    _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    db.init_db()
    conn, other = db.connect(), sqlite3.connect(nt_relocated)
    _write(conn)

    def setconfig(self, *args):
        _write(other)
        other.close()
        return sqlite3.Connection.setconfig(self, *args)

    monkeypatch.setattr(db._SidecarKeepingConnection, "setconfig", setconfig)
    return conn


def test_windows_a_late_commit_is_folded_after_the_close(nt_relocated, late_commit):
    late_commit.close()
    assert not os.path.exists(f"{nt_relocated}-wal")
    assert _users(nt_relocated) == 2


def test_windows_a_database_replaced_after_the_close_is_not_touched(
    nt_relocated, late_commit, monkeypatch
):
    from wattracker import db

    other = nt_relocated.with_name("other.db")
    db.init_db(str(other))
    original = other.read_bytes()
    fold, seen = db._fold_late_commit, []

    def replaced_first(path, identity):
        seen.append(os.path.getsize(path + "-wal"))
        os.replace(other, path)
        fold(path, identity)

    monkeypatch.setattr(db, "_fold_late_commit", replaced_first)
    late_commit.close()

    assert nt_relocated.read_bytes() == original
    assert seen[0] > 0 and os.path.getsize(f"{nt_relocated}-wal") == seen[0]


@pytest.mark.parametrize("error", [sqlite3.OperationalError, OSError])
def test_windows_a_late_commit_that_cannot_be_folded_does_not_fail_the_close(
    nt_relocated, late_commit, monkeypatch, error
):
    from wattracker import db

    def fail(*args, **kwargs):
        raise error("simulated")

    monkeypatch.setattr(db, "read_only_uri", fail)
    late_commit.close()
    assert _users(nt_relocated) == 1  # ours; the other is still in the -wal
    assert os.path.getsize(f"{nt_relocated}-wal") > 0


def test_windows_a_missing_database_is_not_created_to_fold_a_wal(tmp_path):
    from wattracker import db

    path, wal = str(tmp_path / "wt.db"), tmp_path / "wt.db-wal"
    wal.write_bytes(b"x" * 100)
    db._fold_late_commit(path, config._file_identity(str(wal)))
    assert not os.path.exists(path)
    assert wal.read_bytes() == b"x" * 100


def test_windows_folding_a_late_commit_does_not_wait_for_a_lock(tmp_path):
    from wattracker import db

    path = str(tmp_path / "wt.db")
    with closing(sqlite3.connect(path, isolation_level=None)) as other:
        other.execute("PRAGMA locking_mode=EXCLUSIVE")
        other.execute("PRAGMA journal_mode=WAL")
        other.execute("CREATE TABLE t (x)")  # and keeps its lock
        assert os.path.getsize(path + "-wal") > 0
        started = time.monotonic()
        db._fold_late_commit(path, config._file_identity(path))
        assert time.monotonic() - started < 2  # sqlite3 waits 5 s by default


@pytest.mark.parametrize("when", ["before", "after"])
def test_windows_a_close_may_be_interrupted_by_another_on_the_same_thread(
    nt_relocated, monkeypatch, when
):
    """A garbage collection can finalise a generator, such as
    iter_full_activities_desc, in the middle of a close. ``when`` is relative to
    the moment the outer close looks for other connections."""
    from wattracker import db

    _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    db.init_db()
    closed = []

    def rows():
        conn = db.connect()
        try:
            _write(conn)
            yield
        finally:
            conn.close()
            closed.append(conn)

    class Interrupted(weakref.WeakSet):
        pending = None

        def _collect(self):
            if self.pending:
                self.pending = None
                gc.collect()

        def __iter__(self):
            if when == "before":
                self._collect()
            yield from super().__iter__()
            self._collect()

    def run():
        opened = Interrupted()
        monkeypatch.setattr(db._SidecarKeepingConnection, "_open", opened)
        conn = db.connect()
        cycle = [rows()]
        next(cycle[0])
        cycle.append(cycle)
        del cycle
        opened.pending = True
        conn.close()
        assert closed and not len(opened)
        closed.append("outer")

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(20)
    assert closed[1:] == ["outer"]
    assert _users(nt_relocated) == 1
    # Kept when the outer one saw that it was last, else deleted by SQLite.
    assert os.path.exists(f"{nt_relocated}-wal") is (when == "before")


def test_windows_connections_closing_at_once_agree_on_the_last_one(
    nt_relocated, monkeypatch
):
    """The first is held up between its close and leaving the list."""
    from wattracker import db

    _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    db.init_db()
    both_open, first_closed = threading.Barrier(2), threading.Event()
    second_done = threading.Event()

    class Slow(weakref.WeakSet):
        def discard(self, item):
            if not first_closed.is_set():
                first_closed.set()
                second_done.wait(0.5)
            super().discard(item)

    monkeypatch.setattr(db._SidecarKeepingConnection, "_open", Slow())

    def first():
        conn = db.connect()
        both_open.wait(10)
        conn.close()

    def second():
        conn = db.connect()
        both_open.wait(10)
        first_closed.wait(10)
        conn.close()
        second_done.set()

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert os.path.getsize(f"{nt_relocated}-wal") == 0  # kept


def test_windows_an_abandoned_connection_does_not_count_as_open(
    nt_relocated, monkeypatch
):
    from wattracker import db

    _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    db.init_db()
    abandoned = db.connect()
    conn = db.connect()
    _write(conn)
    del abandoned
    gc.collect()
    conn.close()
    assert os.path.getsize(f"{nt_relocated}-wal") == 0


def test_windows_only_the_last_connection_to_close_folds_the_wal(
    nt_relocated, monkeypatch
):
    """As with SQLite itself: folding waits for the disk."""
    from wattracker import db

    _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    db.init_db()
    first, last = db.connect(), db.connect()
    _write(first)
    first.close()
    assert os.path.getsize(f"{nt_relocated}-wal") > 0
    last.close()
    assert os.path.getsize(f"{nt_relocated}-wal") == 0


def test_windows_threads_do_not_restrict_one_database_at_once(
    nt_relocated, monkeypatch
):
    """A reset in one thread would undo the grant another one relies on."""
    from wattracker import db

    with closing(sqlite3.connect(nt_relocated)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
    active, overlaps = [], []

    def out(argv):
        active.append(argv)
        overlaps.append(len(active) > 1)
        time.sleep(0.01)
        active.pop()
        return FINDSID_NO_MATCH

    calls = _capture_run(monkeypatch, stdout=out)
    threads = [
        threading.Thread(target=lambda: db.connect().close()) for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not any(overlaps)
    assert sorted(_targets(calls)) == sorted(_files(nt_relocated))


def test_windows_a_restore_restricts_the_relocated_database_first(
    nt_relocated, monkeypatch
):
    """The restored data goes through the -wal, which must be restricted while
    it is still empty."""
    from wattracker import backup, db, restore_backup

    sizes = {}

    def out(argv):
        if "/grant:r" in argv:
            sizes.setdefault(argv[1], os.path.getsize(argv[1]))
        return FINDSID_NO_MATCH

    _capture_run(monkeypatch, stdout=out)
    db.init_db()
    _keep_sidecar_inodes(nt_relocated)
    backup.create_backup("manual")  # its own connection deletes the sidecars
    os.rename(nt_relocated, nt_relocated.with_name("old.db"))
    db.init_db(str(nt_relocated.with_name("other.db")))
    os.rename(nt_relocated.with_name("other.db"), nt_relocated)
    sizes.clear()

    assert restore_backup.restore(1, server_check=lambda: (False, "")) == 0

    live = os.path.realpath(nt_relocated)
    assert sizes[live + "-wal"] == 0
    assert live in sizes


def test_windows_connecting_retries_while_the_data_dir_is_refused(
    nt_data_dir, monkeypatch, wait
):
    """Without the data dir's ACL there is nothing to inherit either."""
    from wattracker import db

    failing = [True]

    def out(argv):
        if failing[0]:
            raise subprocess.CalledProcessError(5, argv)
        return FINDSID_NO_MATCH

    calls = _capture_run(monkeypatch, stdout=out)
    everything = [str(nt_data_dir), *_files(nt_data_dir / "wattracker.db")]
    db.connect().close()
    assert _targets(calls) == everything
    for _ in range(2):
        db.connect().close()
        assert _targets(calls) == everything
        db.connect().close()
        assert calls == []
        wait()

    failing[0] = False
    db.connect().close()
    # Restricting the folder reaches the sidecars too (see test_windows_real.py).
    assert _targets(calls) == everything[:2]


def test_windows_data_dir_spelling_does_not_hide_a_replaced_database(
    nt_data_dir, monkeypatch
):
    from wattracker import db

    monkeypatch.setenv("WATTRACKER_DATA_DIR", str(nt_data_dir) + os.sep)
    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    db.connect().close()
    _targets(calls)

    _swap_in(nt_data_dir / "wattracker.db", "")
    db.connect().close()
    assert _targets(calls) == [str(nt_data_dir / "wattracker.db")]


def test_windows_an_exposed_path_is_reset_once(tmp_path, monkeypatch):
    """Skipping also saves the reset, which reopens the path while it runs."""
    monkeypatch.setattr(os, "name", "nt")
    f = tmp_path / "wattracker.db"
    f.write_text("x")
    calls = _capture_run(monkeypatch, stdout=_findsid_match(str(f)))

    config._restrict(str(f), 0o600, once=True)
    config._restrict(str(f), 0o600, once=True)

    assert len(_resets(calls)) == len(_grants(calls)) == 1


def test_windows_replaced_files_are_restricted_again(nt_data_dir, monkeypatch):
    """Same name, different file: a file moved in keeps the ACL it came with."""
    from wattracker import db

    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    cfg, database = nt_data_dir / "config.json", nt_data_dir / "wattracker.db"
    cfg.write_text("{}")
    config.load_config()
    db.init_db()
    _targets(calls)

    _swap_in(cfg)
    config.load_config()
    assert _targets(calls) == [str(cfg)]

    _swap_in(database, "")
    db.connect().close()
    assert _targets(calls) == [str(database)]


def test_windows_a_recreated_data_dir_is_restricted_again(nt_data_dir, monkeypatch):
    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    config.app_data_dir()
    _targets(calls)

    os.rename(nt_data_dir, nt_data_dir.with_name("data.old"))
    config.app_data_dir()
    config.app_data_dir()

    assert _targets(calls) == [str(nt_data_dir)]


def test_windows_every_config_save_restricts(nt_data_dir, monkeypatch):
    """A write is never skipped, even when the file keeps its identity."""
    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    cfg = str(nt_data_dir / "config.json")
    config.set_llm_settings(model="one")
    _targets(calls)

    config.set_llm_settings(model="two")
    assert _targets(calls) == [cfg]
    config.load_config()
    assert calls == []


def test_windows_every_backup_is_restricted(nt_data_dir, monkeypatch):
    from wattracker import backup, db

    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    db.init_db()
    backup.create_backup("manual")
    _targets(calls)

    backup.create_backup("manual")

    (temp,) = _targets(calls)
    assert os.path.basename(temp).startswith(backup._TEMP_PREFIX)


@pytest.mark.parametrize("broken", ["/reset", "/grant:r"])
@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(subprocess.CalledProcessError(5, ["icacls"]), id="nonzero-exit"),
        pytest.param(FileNotFoundError("icacls"), id="missing-icacls"),
    ],
)
def test_windows_a_failed_attempt_is_retried(
    tmp_path, monkeypatch, wait, broken, exc
):
    """A failed reset counts too: the grant alone leaves the explicit aces."""
    monkeypatch.setattr(os, "name", "nt")
    f = tmp_path / "wattracker.db"
    f.write_text("x")
    failing = [True]

    def out(argv):
        if failing[0] and broken in argv:
            raise exc
        return _findsid_match(str(f))

    calls = _capture_run(monkeypatch, stdout=out)
    assert config._restrict(str(f), 0o600, once=True) is False
    assert _targets(calls) == [str(f)]
    for _ in range(2):  # the second in a row starts the wait, as does the third
        assert config._restrict(str(f), 0o600, once=True) is False
        assert _targets(calls) == [str(f)]
        wait(config._ACL_RETRY_AFTER - 1)
        assert config._restrict(str(f), 0o600, once=True) is False
        assert calls == []
        wait(1)

    failing[0] = False
    assert config._restrict(str(f), 0o600, once=True) is True
    assert _targets(calls) == [str(f)]
    config._restrict(str(f), 0o600, once=True)
    assert calls == []


@pytest.mark.parametrize("hangs", [("/reset",), ("/grant:r",), ("/reset", "/grant:r")])
def test_windows_an_attempt_that_hangs_is_retried_after_the_wait(
    tmp_path, monkeypatch, wait, hangs
):
    """It can hold the caller for 45 seconds, so there is no immediate retry.

    Unless the reset went through: then the file has the permissions of its
    folder until the grant succeeds.
    """
    monkeypatch.setattr(os, "name", "nt")
    f = tmp_path / "wattracker.db"
    f.write_text("x")
    hanging = [True]

    def out(argv):
        if hanging[0] and any(step in argv for step in hangs):
            raise subprocess.TimeoutExpired(argv, 15)
        return _findsid_match(str(f))

    calls = _capture_run(monkeypatch, stdout=out)
    attempts = 2 if "/reset" not in hangs else 1
    for _ in range(attempts):
        assert config._restrict(str(f), 0o600, once=True) is False
        assert _targets(calls) == [str(f)]
    assert config._restrict(str(f), 0o600, once=True) is False
    assert calls == []
    wait(config._ACL_RETRY_AFTER - 1)
    assert config._restrict(str(f), 0o600, once=True) is False
    assert calls == []

    hanging[0] = False
    wait(1)
    assert config._restrict(str(f), 0o600, once=True) is True
    assert _targets(calls) == [str(f)]


def test_windows_a_hang_without_a_reset_waits_too(tmp_path, monkeypatch, wait):
    monkeypatch.setattr(os, "name", "nt")
    f = tmp_path / "wattracker.db"
    f.write_text("x")

    def out(argv):
        if "/grant:r" in argv:
            raise subprocess.TimeoutExpired(argv, 15)
        return FINDSID_NO_MATCH

    calls = _capture_run(monkeypatch, stdout=out)
    config._restrict(str(f), 0o600, once=True)
    assert _targets(calls) == [str(f)] and not _resets(calls)
    config._restrict(str(f), 0o600, once=True)
    assert calls == []


def _refuse_everything(monkeypatch):
    def refuse(argv, *a, **k):
        raise subprocess.CalledProcessError(5, argv)

    _capture_run(monkeypatch)
    monkeypatch.setattr(subprocess, "run", refuse)


@pytest.mark.parametrize("between", ["success", "replaced"])
def test_windows_only_failures_in_a_row_start_the_wait(
    tmp_path, monkeypatch, between
):
    monkeypatch.setattr(os, "name", "nt")
    f = tmp_path / "config.json"
    f.write_text("x")
    _refuse_everything(monkeypatch)
    config._restrict(str(f), 0o600, once=True)
    if between == "success":
        _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
        config._restrict(str(f), 0o600, once=True)
        _refuse_everything(monkeypatch)
        config._restrict(str(f), 0o600)
    else:
        _swap_in(f)
        config._restrict(str(f), 0o600, once=True)

    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    assert config._restrict(str(f), 0o600, once=True) is True
    assert _targets(calls) == [str(f)]


def test_windows_a_replaced_file_does_not_wait_for_the_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "name", "nt")
    f = tmp_path / "config.json"
    f.write_text("x")
    _refuse_everything(monkeypatch)
    for _ in range(2):
        config._restrict(str(f), 0o600, once=True)

    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    config._restrict(str(f), 0o600, once=True)
    assert calls == []
    _swap_in(f)
    config._restrict(str(f), 0o600, once=True)
    assert _targets(calls) == [str(f)]


def test_windows_a_write_does_not_wait_and_its_success_ends_the_wait(
    tmp_path, monkeypatch, wait
):
    monkeypatch.setattr(os, "name", "nt")
    f = tmp_path / "config.json"
    f.write_text("x")
    _refuse_everything(monkeypatch)
    for _ in range(2):
        config._restrict(str(f), 0o600, once=True)

    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    config._restrict(str(f), 0o600)
    assert _targets(calls) == [str(f)]
    assert config._restrict(str(f), 0o600, once=True) is True
    assert calls == []
    assert str(f) not in config._acl_refused


def test_windows_a_hanging_icacls_is_tried_once_per_file_for_all_threads(
    nt_relocated, monkeypatch
):
    """The others wait for those attempts, and then do not make their own. The
    sidecars are still tried: they are decided on their own."""
    from wattracker import db

    with closing(sqlite3.connect(nt_relocated)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
    db_calls = []

    def hang(argv, *a, **k):
        db_calls.append(argv[2:])
        time.sleep(0.02)
        raise subprocess.TimeoutExpired(argv, 15)

    _capture_run(monkeypatch)
    monkeypatch.setattr(subprocess, "run", hang)
    threads = [
        threading.Thread(target=lambda: db.connect().close()) for _ in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(db_calls) == 3 * 3  # three files: a probe, a reset and a grant


def test_windows_a_later_failure_forgets_an_earlier_success(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "name", "nt")
    f = tmp_path / "config.json"
    f.write_text("x")
    _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    config._restrict(str(f), 0o600, once=True)

    _refuse_everything(monkeypatch)
    config._restrict(str(f), 0o600)

    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    config._restrict(str(f), 0o600, once=True)
    assert _targets(calls) == [str(f)]


def test_windows_an_unresolved_user_is_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.delenv("USERNAME", raising=False)
    f = tmp_path / "config.json"
    f.write_text("x")
    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    monkeypatch.setattr(getpass, "getuser", lambda: "")
    config._restrict(str(f), 0o600, once=True)
    assert calls == []

    monkeypatch.setattr(getpass, "getuser", lambda: "alice")
    config._restrict(str(f), 0o600, once=True)
    assert _targets(calls) == [str(f)]


def test_windows_a_file_swapped_during_the_grant_is_not_remembered(
    tmp_path, monkeypatch
):
    """The grant reached the second file, so the first is still unrestricted
    when it comes back."""
    monkeypatch.setattr(os, "name", "nt")
    f = tmp_path / "config.json"
    f.write_text("x")
    swaps = [1]

    def out(argv):
        if "/grant:r" in argv and swaps:
            swaps.pop()
            _swap_in(f)
        return FINDSID_NO_MATCH

    calls = _capture_run(monkeypatch, stdout=out)
    config._restrict(str(f), 0o600, once=True)
    _targets(calls)

    os.replace(tmp_path / "config.json.old", f)
    config._restrict(str(f), 0o600, once=True)
    assert _targets(calls) == [str(f)]


@pytest.mark.parametrize("first_ok", [True, False])
def test_windows_overlapping_attempts_never_hide_a_failure(
    tmp_path, monkeypatch, first_ok
):
    """Two threads can restrict one path at once, and one can undo the other.

    The second attempt runs in full while the first is at its grant. Whichever
    of the two fails, its reset may have outlived the other's grant, so the
    path must not be remembered as restricted.
    """
    monkeypatch.setattr(os, "name", "nt")
    f = tmp_path / "wattracker.db"
    f.write_text("x")
    grants = []

    def out(argv):
        if "/grant:r" in argv:
            grants.append(argv)
            if len(grants) == 1:
                config._restrict(str(f), 0o600, once=True)
            if first_ok != (argv is grants[0]):
                raise subprocess.CalledProcessError(5, argv)
        return _findsid_match(str(f))

    _capture_run(monkeypatch, stdout=out)
    config._restrict(str(f), 0o600, once=True)
    assert len(grants) == 2

    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    config._restrict(str(f), 0o600, once=True)
    assert _targets(calls) == [str(f)]


def test_windows_restricting_may_log_through_a_handler_that_restricts(
    tmp_path, monkeypatch, caplog
):
    """The connector's log handler restricts the file it rotates to.

    So a lock held while logging would deadlock against it.
    """
    monkeypatch.setattr(os, "name", "nt")
    f = tmp_path / "connector.json"
    f.write_text("x")
    held = []

    class Handler(logging.Handler):
        def emit(self, record):
            held.append(config._acl_lock.locked())

    def boom(argv, *a, **k):
        raise FileNotFoundError("icacls")

    _capture_run(monkeypatch)
    monkeypatch.setattr(subprocess, "run", boom)
    handler = Handler()
    config._log.addHandler(handler)
    try:
        with caplog.at_level(logging.DEBUG, logger=config._log.name):
            config._restrict(str(f), 0o600, once=True)
    finally:
        config._log.removeHandler(handler)

    assert held and not any(held)


def test_windows_a_file_without_an_id_is_never_taken_as_restricted(
    tmp_path, monkeypatch
):
    """Some network filesystems report no file ID, so a swap would not show."""
    monkeypatch.setattr(os, "name", "nt")
    f = tmp_path / "wattracker.db"
    f.write_text("x")
    monkeypatch.setattr(config, "_file_identity", lambda path: None)
    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    for once in (True, True, False, True):
        config._restrict(str(f), 0o600, once=once)
        assert _targets(calls) == [str(f)]


def test_windows_a_refused_path_without_an_id_waits_as_well(
    tmp_path, monkeypatch, wait
):
    """Even if the file there is another one by now. A write never waits."""
    monkeypatch.setattr(os, "name", "nt")
    f, other = tmp_path / "wattracker.db", tmp_path / "config.json"
    f.write_text("x")
    other.write_text("x")
    monkeypatch.setattr(config, "_file_identity", lambda path: None)
    calls = _capture_run(monkeypatch, stdout=_raise_refused)
    for _ in range(2):
        config._restrict(str(f), 0o600, once=True)
        assert _targets(calls) == [str(f)]
    _swap_in(f)
    config._restrict(str(f), 0o600, once=True)
    assert calls == []
    config._restrict(str(other), 0o600, once=True)
    config._restrict(str(f), 0o600)
    assert _targets(calls) == [str(other), str(f)]
    wait()
    config._restrict(str(f), 0o600, once=True)
    assert _targets(calls) == [str(f)]


def test_windows_a_refusing_volume_without_ids_is_tried_twice_per_path(
    nt_relocated, monkeypatch
):
    from wattracker import db

    for module in (config, db):
        monkeypatch.setattr(module, "_file_identity", lambda path: None)
    calls = _capture_run(monkeypatch, stdout=_raise_refused)
    for _ in range(2):
        db.connect().close()
        assert _targets(calls) == _files(nt_relocated)
    for _ in range(3):
        db.connect().close()
        db.init_db()
    assert calls == []


def test_file_identity_covers_volume_id_and_creation_time(monkeypatch):
    def identity(**changes):
        st = {"st_dev": 1, "st_ino": 2, "st_birthtime_ns": 3, **changes}
        with monkeypatch.context() as patch:
            patch.setattr(os, "stat", lambda path: types.SimpleNamespace(**st))
            return config._file_identity("x")

    assert identity() == identity()
    assert identity(st_ino=0) is None
    for change in ({"st_dev": 9}, {"st_ino": 9}, {"st_birthtime_ns": 9}):
        assert identity(**change) != identity()
    assert config._file_identity("/no/such/file") is None


def test_windows_connector_config_is_restricted_once_per_file(tmp_path, monkeypatch):
    from wattracker_connector import config as connector_config

    monkeypatch.setattr(os, "name", "nt")
    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    connector_config.save({"token": "t"})
    path = tmp_path / "connector-config" / "connector.json"
    assert _targets(calls) == [str(path.parent), str(path)]

    connector_config.load()
    connector_config.load()
    assert calls == []

    _swap_in(path)
    connector_config.load()
    assert _targets(calls) == [str(path)]


def test_windows_every_connector_save_restricts(tmp_path, monkeypatch):
    from wattracker_connector import config as connector_config

    monkeypatch.setattr(os, "name", "nt")
    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    connector_config.save({"token": "one"})
    _targets(calls)

    connector_config.save({"token": "two"})
    assert _targets(calls) == [
        str(tmp_path / "connector-config" / "connector.json")
    ]


def test_windows_credential_key_is_restricted_when_created_and_when_read(
    nt_data_dir, monkeypatch
):
    from wattracker import credstore

    calls = _capture_run(monkeypatch, stdout=FINDSID_NO_MATCH)
    path = nt_data_dir / credstore._KEY_FILE
    key = credstore._install_key()
    assert _targets(calls) == [str(nt_data_dir), str(path)]
    assert credstore._install_key() == key
    assert calls == []

    # A key this process did not create, as on every later start.
    _swap_in(path, "k" * 32)
    for expected in ([str(path)], []):
        assert credstore._install_key() == b"k" * 32
        assert _targets(calls) == expected


def test_posix_once_still_chmods_every_time(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "name", "posix")
    chmods = []
    monkeypatch.setattr(os, "chmod", lambda p, m: chmods.append((p, m)))
    f = tmp_path / "config.json"
    f.write_text("{}")

    config._restrict(str(f), 0o600, once=True)
    config._restrict(str(f), 0o600, once=True)

    assert chmods == [(str(f), 0o600)] * 2
