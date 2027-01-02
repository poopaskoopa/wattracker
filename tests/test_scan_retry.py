"""A scan records only the files it settled, so an interrupted one can resume."""
import asyncio
import errno
import os
import sqlite3
import struct
from contextlib import contextmanager
from pathlib import Path

import fitdecode
import pytest
from fastapi.testclient import TestClient

from wattracker import auth, db
from wattracker import server as servermod
from wattracker.backend.local import LocalBackend
from wattracker.ingest import importer
from wattracker.rpc import (
    ConnectorTimeout, ConnectorUnavailable, ProtocolError, RpcError, RpcPeer,
)
from wattracker.server import create_app

from conftest import redirect_home
from test_fast_rescan import _fake_parsed
from test_rescan import _register, _wait_done


class FlakyBackend(LocalBackend):
    """Raises a chosen error when a chosen file is read."""

    def __init__(self):
        self.fail = {}
        self.reads = []

    @contextmanager
    def readable_activity(self, path):
        name = os.path.basename(path)
        self.reads.append(name)
        if name in self.fail:
            raise self.fail[name]
        yield path


@pytest.fixture()
def uid():
    db.init_db()
    return db.create_user("rider", auth.hash_password("password123"))


@pytest.fixture()
def backend(monkeypatch):
    backend = FlakyBackend()
    monkeypatch.setattr(importer, "get_backend", lambda user_id: backend)
    # ride3.fit started on 3 June, and so on.
    monkeypatch.setattr(importer, "parse_fit", lambda path: _fake_parsed(
        start_time=f"2026-06-0{Path(path).stem[-1]}T10:00:00"))
    return backend


@pytest.fixture()
def rides(tmp_path, monkeypatch):
    home = Path(os.path.realpath(tmp_path))
    redirect_home(monkeypatch, str(home))
    folder = home / "Activities"
    folder.mkdir()
    for i in range(1, 6):
        (folder / f"ride{i}.fit").write_bytes(b"dummy")
    return folder


def _imported(uid):
    return sorted(a["filename"] for a in db.list_activities(uid))


def _cached(uid):
    return sorted(os.path.basename(p) for p in db.seen_files(uid))


ALL = [f"ride{i}.fit" for i in range(1, 6)]


def test_connector_drop_stops_the_scan_and_the_next_one_resumes(
    uid, backend, rides, monkeypatch
):
    followed_up = []
    real = importer.match_plan_completions
    monkeypatch.setattr(importer, "match_plan_completions",
                        lambda u, *a, **k: followed_up.append(u) or real(u, *a, **k))
    gone = ConnectorUnavailable("connector disconnected")
    backend.fail = {name: gone for name in ALL[1:]}

    first = importer.scan_activities(uid, directory=str(rides))
    assert first["incomplete"] is True
    assert (first["found"], first["imported"], first["skipped"]) == (1, 1, 0)
    assert backend.reads == ALL[:2], "kept asking a connector that had gone"
    assert _cached(uid) == ALL[:1]
    assert followed_up == [uid], "the imported ride missed its post-scan work"

    backend.fail = {}
    second = importer.scan_activities(uid, directory=str(rides))
    assert second["incomplete"] is False
    assert second["imported"] == 4
    assert _imported(uid) == ALL


@pytest.mark.parametrize("error", [
    RpcError("file is over the limit"),
    ProtocolError("frame is not valid JSON"),
    OSError(errno.EIO, "read failed"),
    sqlite3.OperationalError("database is locked"),
    ConnectorTimeout("did not answer"),
    RuntimeError("something unforeseen"),
], ids=lambda e: type(e).__name__)
def test_an_unread_file_is_retried_and_does_not_block_the_rest(
    uid, backend, rides, error
):
    backend.fail = {"ride2.fit": error}
    first = importer.scan_activities(uid, directory=str(rides))
    assert first["imported"] == 4
    assert (first["unread"], first["skipped"]) == (1, 0)
    assert first["incomplete"] is False
    assert "ride2.fit" not in _cached(uid)

    backend.fail, backend.reads = {}, []
    second = importer.scan_activities(uid, directory=str(rides))
    assert second["imported"] == 1
    assert backend.reads == ["ride2.fit"]
    assert _imported(uid) == ALL


def test_two_timeouts_in_a_row_stop_the_scan(uid, backend, rides):
    backend.fail = {name: ConnectorTimeout("did not answer")
                    for name in ALL[1:]}
    result = importer.scan_activities(uid, directory=str(rides))
    assert result["incomplete"] is True
    assert backend.reads == ALL[:3]
    assert _cached(uid) == ALL[:1]


def test_separated_timeouts_do_not_stop_the_scan(uid, backend, rides):
    backend.fail = {name: ConnectorTimeout("did not answer")
                    for name in (ALL[0], ALL[2], ALL[4])}
    result = importer.scan_activities(uid, directory=str(rides))
    assert (result["imported"], result["unread"]) == (2, 3)
    assert result["incomplete"] is False


@pytest.mark.parametrize("between", ["corrupt", "RpcError"])
def test_an_answer_between_two_timeouts_resets_the_count(
    uid, backend, rides, monkeypatch, between
):
    timeout = ConnectorTimeout("did not answer")
    backend.fail = {"ride2.fit": timeout, "ride4.fit": timeout}
    if between == "RpcError":
        backend.fail["ride3.fit"] = RpcError("too big")
    good = importer.parse_fit

    def parse(path):
        if between == "corrupt" and path.endswith("ride3.fit"):
            raise ValueError("bad")
        return good(path)

    monkeypatch.setattr(importer, "parse_fit", parse)
    result = importer.scan_activities(uid, directory=str(rides))
    assert result["incomplete"] is False
    assert _imported(uid) == ["ride1.fit", "ride5.fit"]


# --------------------------------- a file that takes the connection with it
GONE = ConnectorUnavailable("connector disconnected")
SLOW = ConnectorTimeout("did not answer")


@pytest.mark.parametrize("fail", [
    {"ride2.fit": GONE},
    {"ride2.fit": SLOW, "ride3.fit": SLOW},
], ids=["drop", "two timeouts"])
def test_a_file_that_always_stalls_does_not_block_the_others(
    uid, backend, rides, fail
):
    backend.fail = fail
    others = [name for name in ALL if name not in fail]
    first = importer.scan_activities(uid, directory=str(rides))
    assert _imported(uid) == ["ride1.fit"]
    assert first["stopped_at"] == list(fail)[-1]

    second = importer.scan_activities(uid, directory=str(rides))
    assert _imported(uid) == others
    assert second["incomplete"] is True, "the stalled file was given up on"

    (rides / "ride6.fit").write_bytes(b"dummy")
    third = importer.scan_activities(uid, directory=str(rides))
    assert _imported(uid) == others + ["ride6.fit"]
    assert third["incomplete"] is True

    backend.fail = {}
    last = importer.scan_activities(uid, directory=str(rides))
    assert (last["imported"], last["incomplete"]) == (len(fail), False)
    assert last["stopped_at"] is None
    assert not importer._stalled_files[uid]


def test_stalled_files_take_turns(uid, backend, rides):
    """ride2 kills the connection for good; ride3 was only unlucky once."""
    backend.fail = {"ride2.fit": GONE, "ride3.fit": GONE}
    importer.scan_activities(uid, directory=str(rides))
    importer.scan_activities(uid, directory=str(rides))
    del backend.fail["ride3.fit"]
    for _ in range(2):
        importer.scan_activities(uid, directory=str(rides))
    assert _imported(uid) == ["ride1.fit", "ride3.fit", "ride4.fit", "ride5.fit"]


@pytest.mark.parametrize("answer", ["RpcError", "corrupt"])
def test_a_stalled_file_that_answers_is_no_longer_deferred(
    uid, backend, rides, monkeypatch, answer
):
    backend.fail = {"ride2.fit": GONE}
    importer.scan_activities(uid, directory=str(rides))
    assert len(importer._stalled_files[uid]) == 1
    backend.fail = {"ride2.fit": RpcError("too big")} if answer == "RpcError" else {}
    if answer == "corrupt":
        def bad(path):
            raise ValueError("bad")
        monkeypatch.setattr(importer, "parse_fit", bad)
    importer.scan_activities(uid, directory=str(rides))
    assert not importer._stalled_files[uid]


def test_stalled_files_are_kept_per_user(uid, backend, rides):
    other = db.create_user("other", auth.hash_password("password123"))
    backend.fail = {"ride2.fit": GONE}
    importer.scan_activities(uid, directory=str(rides))
    backend.reads = []
    importer.scan_activities(other, directory=str(rides))
    assert backend.reads == ["ride1.fit", "ride2.fit"]


def test_stalled_files_are_bounded_and_forgotten_once_unlisted(
    uid, backend, rides, monkeypatch
):
    monkeypatch.setattr(importer, "_MAX_STALLED_FILES", 2)
    for path in "abc":
        importer._note_read(uid, path, stalled=True)
    assert list(importer._stalled_files[uid]) == ["b", "c"]
    importer.scan_activities(uid, directory=str(rides))
    assert not importer._stalled_files[uid]


# ------------------------------- more bad files than the list above can hold
def _bad_first(folder, count):
    names = [f"a{i:03d}.fit" for i in range(count)]
    for name in names:
        (folder / name).write_bytes(b"dummy")
    return names


@pytest.mark.parametrize("cap, bad, scans", [(2, 3, 4), (100, 101, 102)])
def test_more_dead_files_than_the_cap_do_not_starve_the_rest(
    uid, backend, rides, monkeypatch, cap, bad, scans
):
    monkeypatch.setattr(importer, "_MAX_STALLED_FILES", cap)
    names = _bad_first(rides, bad)
    backend.fail = {name: GONE for name in names}
    for _ in range(scans):
        result = importer.scan_activities(uid, directory=str(rides))
        assert len(importer._stalled_files[uid]) <= cap
    assert _imported(uid) == ALL
    assert _cached(uid) == ALL, "an unread file was recorded as settled"
    assert result["incomplete"] is True

    # Each scan reads on from the last, so none is spent on the same file.
    assert backend.reads[:bad] == names

    # The first of them is not in the bounded list by now. One that recovers
    # still gets its turn.
    del backend.fail[names[0]]
    monkeypatch.setattr(importer, "parse_fit", lambda path: _fake_parsed(
        start_time="2026-07-01T10:00:00"))
    for _ in range(bad + cap):
        importer.scan_activities(uid, directory=str(rides))
        if names[0] in _imported(uid):
            break
    assert _imported(uid) == [names[0]] + ALL

    backend.fail = {}
    assert importer.scan_activities(
        uid, directory=str(rides))["incomplete"] is False
    assert not importer._scan_cursors[uid]


def test_dead_files_that_time_out_do_not_starve_the_rest(
    uid, backend, rides, monkeypatch
):
    monkeypatch.setattr(importer, "_MAX_STALLED_FILES", 2)
    backend.fail = {name: SLOW for name in _bad_first(rides, 6)}
    for _ in range(4):
        importer.scan_activities(uid, directory=str(rides))
    assert _imported(uid) == ALL


def test_a_new_file_behind_the_cursor_is_read_before_a_stalled_one(
    uid, backend, rides
):
    backend.fail = {"ride1.fit": GONE, "ride3.fit": GONE}
    importer.scan_activities(uid, directory=str(rides))
    importer.scan_activities(uid, directory=str(rides))
    (rides / "ride16.fit").write_bytes(b"dummy")  # after 1, before 2 and 3
    importer.scan_activities(uid, directory=str(rides))
    assert "ride16.fit" in _imported(uid)


def test_each_user_and_folder_has_its_own_place(uid, backend, rides):
    other = db.create_user("other", auth.hash_password("password123"))
    second = rides.parent / "Second"
    second.mkdir()
    for name in ALL:
        (second / name).write_bytes(b"dummy")
    backend.fail = {"ride2.fit": GONE}

    def first_read(user, folder):
        backend.reads = []
        importer.scan_activities(user, directory=str(folder))
        return backend.reads[0]

    importer.scan_activities(uid, directory=str(rides))
    assert first_read(uid, second) == "ride1.fit"
    assert first_read(other, rides) == "ride1.fit"
    assert first_read(uid, rides) == "ride3.fit"


def test_places_are_remembered_for_a_few_folders_only(uid):
    for i in range(20):
        importer._set_cursor(uid, f"folder{i}", "x.fit")
    assert list(importer._scan_cursors[uid]) == [
        f"folder{i}" for i in range(12, 20)]


def test_deleting_the_file_a_scan_stopped_on_keeps_its_place(
    uid, backend, rides, monkeypatch
):
    monkeypatch.setattr(importer, "_MAX_STALLED_FILES", 2)
    names = _bad_first(rides, 5)
    backend.fail = {name: GONE for name in names}
    for name in names:
        importer.scan_activities(uid, directory=str(rides))
        assert backend.reads[-1] == name
        (rides / name).unlink()
        # And one that arrives behind it waits for the wrap.
        (rides / "a000-new.fit").write_bytes(b"dummy")
        backend.fail["a000-new.fit"] = GONE
    importer.scan_activities(uid, directory=str(rides))
    assert _imported(uid) == ALL


def test_a_failed_duplicate_check_still_counts_as_an_import(
    uid, backend, rides, monkeypatch
):
    followed_up = []
    monkeypatch.setattr(importer, "match_plan_completions",
                        lambda u: followed_up.append(u) or 0)

    def locked(*args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(importer, "link_duplicate_activity", locked)
    result = importer.scan_activities(uid, directory=str(rides))
    assert (result["imported"], result["unread"]) == (5, 0)
    assert followed_up == [uid]
    assert _cached(uid) == ALL


def test_an_assertion_in_our_own_scoring_is_not_a_corrupt_file(
    uid, backend, rides, monkeypatch
):
    def broken(*args):
        raise AssertionError

    monkeypatch.setattr(importer, "_build_record", broken)
    assert importer.scan_activities(uid, directory=str(rides))["unread"] == 5
    assert _cached(uid) == []


def test_database_error_while_storing_a_ride_is_retried(
    uid, backend, rides, monkeypatch
):
    real = db.insert_activity
    failures = [sqlite3.OperationalError("database is locked")]

    def flaky(user_id, record, *args, **kwargs):
        if record["filename"] == "ride3.fit" and failures:
            raise failures.pop()
        return real(user_id, record, *args, **kwargs)

    monkeypatch.setattr(db, "insert_activity", flaky)
    assert importer.scan_activities(uid, directory=str(rides))["imported"] == 4
    assert importer.scan_activities(uid, directory=str(rides))["imported"] == 1
    assert _imported(uid) == ALL


def test_failing_to_record_a_file_does_not_abort_the_scan(
    uid, backend, rides, monkeypatch
):
    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(db, "record_scanned_file", locked)
        assert importer.scan_activities(uid, directory=str(rides))["imported"] == 5
    second = importer.scan_activities(uid, directory=str(rides))
    assert (second["imported"], second["skipped"]) == (0, 5)
    assert _cached(uid) == ALL


@pytest.mark.parametrize("error", [
    fitdecode.FitHeaderError("not a FIT file"),
    ValueError("too many records"),
    TypeError("'<' not supported"),
    KeyError("field"),
    OverflowError("date value out of range"),
    struct.error("unpack requires a buffer"),
    AssertionError(),
], ids=lambda e: type(e).__name__)
def test_a_corrupt_file_is_cached(uid, backend, rides, monkeypatch, error):
    good = importer.parse_fit

    def parse(path):
        if path.endswith("ride2.fit"):
            raise error
        return good(path)

    monkeypatch.setattr(importer, "parse_fit", parse)
    first = importer.scan_activities(uid, directory=str(rides))
    assert (first["imported"], first["skipped"], first["unread"]) == (4, 1, 0)
    backend.reads = []
    importer.scan_activities(uid, directory=str(rides))
    assert backend.reads == []


def test_real_garbage_bytes_are_cached(uid, tmp_path):
    (tmp_path / "bad.fit").write_bytes(b"this is not a FIT file at all")
    assert importer.scan_activities(uid, directory=str(tmp_path))["skipped"] == 1
    assert _cached(uid) == ["bad.fit"]


def test_a_decoded_value_of_the_wrong_type_is_cached(
    uid, backend, rides, monkeypatch
):
    """A corrupt field size makes fitdecode return a tuple for a number."""
    def parse(path):
        parsed = _fake_parsed(start_time=f"2026-06-0{Path(path).stem[-1]}T10:00:00")
        if path.endswith("ride2.fit"):
            parsed["streams"]["power"][3] = (1, 2)
        return parsed

    monkeypatch.setattr(importer, "parse_fit", parse)
    first = importer.scan_activities(uid, directory=str(rides))
    assert (first["imported"], first["skipped"], first["unread"]) == (4, 1, 0)
    assert _cached(uid) == ALL


def test_a_read_error_inside_the_parser_is_retried(
    uid, backend, rides, monkeypatch
):
    """Locally the parser opens the file, so OSError comes from in there."""
    good = importer.parse_fit

    def parse(path):
        if path.endswith("ride2.fit"):
            raise PermissionError(errno.EACCES, "denied")
        return good(path)

    with monkeypatch.context() as patch:
        patch.setattr(importer, "parse_fit", parse)
        first = importer.scan_activities(uid, directory=str(rides))
    assert (first["imported"], first["unread"]) == (4, 1)
    assert importer.scan_activities(uid, directory=str(rides))["imported"] == 1


def test_a_ride_before_the_cutoff_is_cached(uid, backend, rides):
    db.save_user_settings(uid, {"history_start_date": "2026-06-03"})
    first = importer.scan_activities(uid, directory=str(rides))
    assert (first["imported"], first["skipped"]) == (3, 2)
    backend.reads = []
    importer.scan_activities(uid, directory=str(rides))
    assert backend.reads == []


def test_the_sweep_counts_an_interrupted_scan_and_its_imports(
    uid, backend, rides, monkeypatch
):
    monkeypatch.setattr(importer, "_user_activities_dir",
                        lambda *a, **k: str(rides))
    backend.fail = {"ride3.fit": ConnectorUnavailable("connector disconnected")}
    totals = importer.run_auto_scan()
    assert (totals["imported"], totals["unreachable"]) == (2, 1)


# ------------------------------------------------- what the rider is told
@pytest.fixture()
def client():
    with TestClient(create_app()) as c:
        yield c


def test_status_says_the_scan_was_incomplete(client, backend, rides):
    _register(client)
    backend.fail = {"ride3.fit": ConnectorUnavailable("connector disconnected")}
    client.post("/activities/rescan", data={"activities_dir": str(rides)})
    status = _wait_done(client)
    assert status["incomplete"] is True
    assert "reading ride3.fit, after 2 of 5 files (2 imported)" in status["error"]
    assert (status["imported"], status["skipped"]) == (2, 0)
    assert status["ftp_estimate"] is not None

    backend.fail = {}
    client.post("/activities/rescan", data={"activities_dir": str(rides)})
    status = _wait_done(client)
    assert (status["incomplete"], status["error"]) == (False, None)
    assert status["imported"] == 3


def test_status_counts_unread_files_apart_from_skipped(client, backend, rides):
    _register(client)
    backend.fail = {"ride3.fit": RpcError("too big")}
    client.post("/activities/rescan", data={"activities_dir": str(rides)})
    status = _wait_done(client)
    assert (status["imported"], status["skipped"], status["unread"]) == (4, 0, 1)
    assert status["error"] is None


def _interrupted(client, backend, rides, fail):
    _register(client)
    backend.fail = fail
    client.post("/activities/rescan", data={"activities_dir": str(rides)})
    return _wait_done(client)


@pytest.mark.parametrize("error", [GONE, RpcError("too big")],
                         ids=["incomplete", "unread"])
def test_the_sweep_clears_an_earlier_scans_problem(client, backend, rides, error):
    before = _interrupted(client, backend, rides, {"ride3.fit": error})
    assert before["error"] or before["unread"]
    backend.fail = {}
    servermod.run_daily_maintenance()
    after = client.get("/api/scan/status").json()
    assert (after["error"], after["incomplete"], after["unread"]) == (None, False, 0)
    assert after["found"] == 5


def test_an_interrupted_sweep_keeps_the_earlier_message(client, backend, rides):
    before = _interrupted(client, backend, rides, {"ride3.fit": GONE})
    servermod.run_daily_maintenance()
    assert client.get("/api/scan/status").json() == before


def test_a_sweep_that_found_no_folder_keeps_the_earlier_message(
    client, backend, rides, monkeypatch
):
    before = _interrupted(client, backend, rides, {"ride3.fit": GONE})
    monkeypatch.setattr(importer, "_user_activities_dir",
                        lambda *a, **k: str(rides / "gone"))
    servermod.run_daily_maintenance()
    assert client.get("/api/scan/status").json() == before


@pytest.mark.parametrize("running", [False, True])
def test_the_sweep_leaves_a_newer_scans_status_alone(
    client, backend, rides, monkeypatch, running
):
    """``running``: the newer scan was already under way as the sweep began."""
    _interrupted(client, backend, rides, {"ride3.fit": GONE})
    uid = db.get_user_by_username("rider")["id"]
    newer = {"running": running, "error": "newer", "incomplete": True}
    if running:
        servermod._scan_status[uid] = newer

    def sweep():
        newer["running"] = False
        servermod._scan_status[uid] = newer
        return {"completed": 0, "scans": {
            uid: {"incomplete": False, "exists": True}}}

    monkeypatch.setattr(importer, "run_auto_scan", sweep)
    servermod.run_daily_maintenance()
    assert client.get("/api/scan/status").json()["error"] == "newer"


def test_an_unanswered_rpc_call_is_a_connector_timeout():
    class SilentSocket:
        async def send_text(self, text):
            pass

    with pytest.raises(ConnectorTimeout):
        asyncio.run(RpcPeer(SilentSocket(), timeout=0.01).call("activities.read"))
