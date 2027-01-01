"""A ride waits on the connector's disk until the server has it (issue #613).

There used to be one file, and the next ride overwrote it. Here the connector
is the real one, its session included, over the test client's socket. Only the
radio and the transport are simulated. It counts up by a watt a second, so a
ride's own samples say which ones are missing.
"""
import asyncio
import glob
import io
import json
import os
import stat
import subprocess
import sys
import threading
import time
import urllib.error
from types import SimpleNamespace

import pytest

pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

import wattracker_connector  # noqa: E402
from conftest import _receive_until  # noqa: E402
from conftest_connector import FakeRadio  # noqa: E402
from wattracker import connectorauth, connectorhub, db, transfergate  # noqa: E402
from wattracker import server as servermod  # noqa: E402
from wattracker_connector import ble_handlers as blemod  # noqa: E402
from wattracker_connector import buffer as buffermod  # noqa: E402
from wattracker_connector.client import Connector  # noqa: E402
from wattracker_connector.handlers import ConnectorConfig  # noqa: E402

WAIT = 20.0
EARLIER = "2026-09-01T10:00:00"


def _until(ready, what):
    deadline = time.monotonic() + WAIT
    while not ready():
        assert time.monotonic() < deadline, f"never saw {what}"
        time.sleep(0.005)


class CountingRadio(FakeRadio):
    def __init__(self):
        super().__init__(power=0)

    def latest_power(self):
        self.power += 1
        return self.power


class Http:
    """Takes the connector's uploads to the server, or gives another answer."""

    def __init__(self, client):
        self.client = client
        self.answers = []  # for the next uploads: a status, error or body
        self.seen = []     # started_at of each ride offered
        self.held = None   # an Event the uploads wait for

    def open(self, request, timeout=None):
        self.seen.append(json.loads(request.data)["started_at"])
        if self.held is not None:
            assert self.held.wait(WAIT)
        answer = self.answers.pop(0) if self.answers else None
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, bytes):
            return io.BytesIO(answer)
        status, body = answer, b"{}"
        if answer is None:
            response = self.client.post(
                "/api/connector/ride", content=request.data,
                headers=dict(request.header_items()))
            status, body = response.status_code, response.content
        if status != 200:
            raise urllib.error.HTTPError(
                request.full_url, status, "no", {}, io.BytesIO(body))
        return io.BytesIO(body)


class PC:
    """The machine with the trainer. ``dial`` and ``cut`` are its network."""

    def __init__(self, client, token):
        self.client = client
        self.connector = Connector(
            "http://testserver", token,
            ConnectorConfig(activities_dir=None, workouts_dir=None))
        self.state = self.connector.ble
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever)
        self.thread.start()
        self.session = None

    # -- what the connector takes for the websockets package
    def connect(self, url, additional_headers=None, **_kw):
        pc, lost = self, asyncio.Event()

        class Link:
            async def __aenter__(self):
                self.context = pc.client.websocket_connect(
                    "/connector/ws", headers=additional_headers)
                self.ws = await asyncio.to_thread(self.context.__enter__)
                pc.lost = lost
                return self

            async def __aexit__(self, *exc):
                await asyncio.to_thread(self.context.__exit__, None, None, None)
                return False

            async def send(self, text):
                if lost.is_set():
                    raise ConnectionError("cut")
                self.ws.send_text(text)

            async def recv(self):
                got = asyncio.ensure_future(
                    asyncio.to_thread(self.ws.receive_text))
                gone = asyncio.ensure_future(lost.wait())
                await asyncio.wait(
                    {got, gone}, return_when=asyncio.FIRST_COMPLETED)
                if got.done():
                    gone.cancel()
                    return got.result()
                got.add_done_callback(lambda task: task.exception())
                raise ConnectionError("cut")

        return Link()

    def dial(self):
        self.session = asyncio.run_coroutine_threadsafe(
            self.connector._connected_session(self, "ws://testserver"),
            self.loop)
        _until(lambda: self.connector.status.connected, "the connection")

    def cut(self):
        self.loop.call_soon_threadsafe(self.lost.set)
        assert isinstance(self.session.exception(WAIT), ConnectionError)
        self.session = None

    def run(self, work):
        return asyncio.run_coroutine_threadsafe(work, self.loop).result(WAIT)

    def call(self, method, **params):
        return self.run(self.connector._handlers[method](**params))

    def ride_offline(self, started_at=EARLIER, samples=3, name="Earlier"):
        """A ride whose server went away for good, and its rider then too."""
        self.call("ble.connect", started_at=started_at, name=name, ftp=200.0)
        _until(lambda: self.state.buffer.count >= samples, "samples")
        self.run(self.state.detach())
        self.run(self.state.teardown())

    def settled(self):
        """Every upload there is a reason for has been made."""
        async def settle():
            # The name of the attribute is all the old code lacks here.
            await asyncio.gather(*getattr(self.connector, "_uploads", ()))

        self.run(settle())

    def close(self):
        if self.session is not None:
            self.cut()
        self.run(self.state.teardown())
        self.settled()
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(WAIT)
        self.loop.run_until_complete(self.loop.shutdown_default_executor())
        self.loop.close()


@pytest.fixture()
def rig(monkeypatch):
    monkeypatch.setenv("WATTRACKER_MODE", "server")
    monkeypatch.setattr(servermod, "RIDE_POLL_INTERVAL_S", 0.01)
    monkeypatch.setattr(blemod, "SAMPLE_INTERVAL_S", 0.005)
    monkeypatch.setattr(blemod, "bledevices", CountingRadio())
    connectorhub.reset()
    transfergate.reset()
    with TestClient(servermod.create_app()) as client:
        client.post("/register",
                    data={"username": "rider", "password": "password123"})
        uid = db.get_user_by_username("rider")["id"]
        _device, token = connectorauth.generate_token(uid, "PC")
        http = Http(client)
        monkeypatch.setattr(buffermod, "_no_redirect_opener", lambda: http)
        pc = PC(client, token)
        try:
            yield SimpleNamespace(client=client, uid=uid, http=http, pc=pc)
        finally:
            if http.held is not None:
                http.held.set()
            pc.close()
    connectorhub.reset()
    transfergate.reset()


def _folder():
    return os.environ["WATTRACKER_CONNECTOR_DIR"]


def _waiting():
    return glob.glob(os.path.join(_folder(), "ride-*.jsonl"))


def _rejected():
    return glob.glob(os.path.join(_folder(), "ride-*.rejected"))


def _stored(rig):
    """{started_at to the second: [power, ...]}, and no ride stored twice."""
    rows = [db.get_activity(rig.uid, row["id"])
            for row in db.list_activities(rig.uid)]
    out = {row["start_time"]: row["streams"]["power"] for row in rows}
    assert len(out) == len(rows), "a ride was stored twice"
    return out


def _page(rig):
    return rig.client.websocket_connect("/ride/ws?type=endurance&minutes=30")


def _running(ws, seconds=5):
    """Ride for a while. Returns what the page was told of the sensors."""
    connected = _receive_until(
        ws, lambda m: m.get("status") == "connected", "the sensors")
    _receive_until(
        ws, lambda m: m.get("status") == "running"
        and m["elapsed"] >= seconds, "the ride running")
    return connected


def _stop(ws):
    ws.send_json({"action": "stop"})
    _receive_until(ws, lambda m: m.get("status") == "finished", "the end")
    # The page closes once the connector has let go of the radio.
    with pytest.raises(Exception):
        for _ in range(50):
            ws.receive_json()


# ------------------------------------------------------- what the issue asks
def test_a_new_ride_does_not_overwrite_the_one_before_it(rig):
    """The steps to reproduce: both rides are stored, with every sample."""
    pc = rig.pc
    pc.dial()
    with _page(rig) as ws:
        _running(ws)
        pc.cut()
        _receive_until(ws, lambda m: m.get("status") == "connector_offline",
                       "the connector being away")
        before = pc.state.buffer.count
        _until(lambda: pc.state.buffer.count > before + 5, "offline samples")
        ws.send_json({"action": "stop"})
        lost = _receive_until(
            ws, lambda m: m.get("status") == "connector_lost", "the hand-over")
        assert lost["buffered"] is True
    first = pc.state.ride["started_at"]
    pc.dial()  # and nobody claims the first ride
    with _page(rig) as ws:
        _running(ws)
        began = pc.state.buffer.samples_from(0)[0][0]
        assert rig.http.seen == []  # not while this one is being ridden
        _stop(ws)
    _until(lambda: len(_stored(rig)) == 2, "both rides")
    pc.settled()
    pc.cut()
    pc.dial()
    pc.settled()

    stored = _stored(rig)
    assert len(stored) == 2
    assert began > before + 5
    assert stored[first] == list(range(1, began))
    assert rig.http.seen == [first] and _waiting() == []


_CHILD = """
import asyncio, os, sys
from conftest_connector import FakeRadio
from wattracker_connector import ble_handlers as blemod

blemod.bledevices = FakeRadio()
blemod.SAMPLE_INTERVAL_S = 0.005

async def main():
    state = blemod.BleState()
    async def send(event, **fields):
        pass
    handlers = blemod.build_ble_handlers(state, send)
    for start in sys.argv[2:]:
        await handlers["ble.connect"](started_at=start, name="Ride", ftp=200.0)
        while state.buffer.count < 3:
            await asyncio.sleep(0.001)
        if sys.argv[1] == "link lost":
            await state.detach()
    print("riding", flush=True)
    await asyncio.to_thread(sys.stdin.read)
    os._exit(9)

asyncio.run(main())
"""


def _other_process(ending, *starts):
    """A connector on the same folder, in the middle of the last ride."""
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(os.path.dirname(wattracker_connector.__file__))
    child = subprocess.Popen(
        [sys.executable, "-c", _CHILD, ending, *starts],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join([root, here])})
    assert child.stdout.readline().strip() == "riding"
    return child


def _kill(child):
    child.kill()
    child.wait(WAIT)
    child.stdin.close()
    child.stdout.close()


@pytest.mark.parametrize("ending", ["link lost", "server driving"])
def test_a_connector_killed_between_two_rides_still_uploads_both(rig, ending):
    """Even if a server drove the first: it may have died without saving it."""
    later = "2026-09-01T11:00:00"
    _kill(_other_process(ending, EARLIER, later))
    with open(max(_waiting(), key=os.path.getmtime), "a") as handle:
        handle.write("[300, nul")  # a sample it was in the middle of
    rig.pc.dial()
    _until(lambda: len(_stored(rig)) == 2, "both rides")
    rig.pc.settled()
    stored = _stored(rig)
    assert set(stored) == {EARLIER, later}
    assert all(len(power) >= 3 and set(power) == {200}
               for power in stored.values())
    assert rig.http.seen == [EARLIER, later]  # the oldest first
    assert _waiting() == []


@pytest.mark.parametrize("failure", [
    ConnectionRefusedError("refused"), TimeoutError("too slow"), 500, 503, 302,
    401, 404, b"<html>Sign in to this network</html>", b"{}",
], ids=str)
def test_an_upload_that_fails_is_tried_again_after_the_next_ride(rig, failure):
    pc = rig.pc
    pc.ride_offline()
    rig.http.answers = [failure]
    pc.dial()
    _until(lambda: rig.http.seen == [EARLIER], "the first try")
    pc.settled()
    assert _stored(rig) == {}
    later = "2026-09-01T11:00:00"
    pc.call("ble.connect", started_at=later, name="Later", ftp=200.0)
    _until(lambda: pc.state.buffer.count >= 3, "samples")
    pc.cut()
    pc.run(pc.state.teardown())
    pc.dial()
    _until(lambda: len(_stored(rig)) == 2, "both rides")
    pc.settled()
    assert set(_stored(rig)) == {EARLIER, later}
    assert rig.http.seen == [EARLIER, EARLIER, later] and _waiting() == []


@pytest.mark.parametrize("kind", ["ordinary", "resumed", "page reloaded"])
def test_a_ride_the_server_saves_is_stored_once_beside_a_waiting_one(rig, kind):
    """What the server saved, the connector may not upload as well. Its copy
    has another length, so the server would not recognise it."""
    pc = rig.pc
    pc.ride_offline()
    rig.http.answers = [500]
    pc.dial()
    _until(lambda: rig.http.seen == [EARLIER], "the first try")
    rides = 2
    with _page(rig) as ws:
        _running(ws)
        if kind == "resumed":
            pc.cut()
            _receive_until(
                ws, lambda m: m.get("status") == "connector_offline", "the gap")
            pc.dial()
            resumed = _receive_until(
                ws, lambda m: m.get("status") == "connector_resumed",
                "the ride going on")
            assert resumed["riding"] is True
        if kind == "page reloaded":
            with _page(rig) as again:
                _running(again)
                rides += 1
                ws.close()
                _stop(again)
        else:
            _stop(ws)
    _until(lambda: len(_stored(rig)) == rides, "every ride")
    for _ in range(2):
        pc.settled()
        pc.cut()
        pc.dial()
    pc.settled()
    assert len(_stored(rig)) == rides and _waiting() == []
    assert rig.http.seen == [EARLIER, EARLIER]


def test_the_old_versions_ride_is_uploaded_even_if_a_new_one_starts(rig):
    os.makedirs(_folder(), exist_ok=True)
    with open(os.path.join(_folder(), "ride-buffer.jsonl"), "w") as handle:
        handle.write(json.dumps({
            "kind": "start", "started_at": EARLIER, "name": "Old", "ftp": 200.0,
            "workout_id": None}) + "\n[100, 90.0, 140]\n[110, null, null]\n[1")
    rig.http.answers = [503]
    rig.pc.dial()
    _until(lambda: rig.http.seen == [EARLIER], "the first try")
    with _page(rig) as ws:
        _running(ws)
        _stop(ws)
    _until(lambda: EARLIER in _stored(rig), "the old ride")
    rig.pc.settled()
    assert _stored(rig)[EARLIER] == [100, 110]
    assert len(_stored(rig)) == 2 and _waiting() == []


# ------------------------------------------------------------- the live ride
def test_an_upload_holds_up_neither_the_server_nor_a_new_ride(rig):
    pc = rig.pc
    pc.ride_offline()
    rig.http.held = threading.Event()
    pc.dial()
    _until(lambda: rig.http.seen == [EARLIER], "the upload")
    with _page(rig) as ws:
        _running(ws)
        count = pc.state.buffer.count
        _until(lambda: pc.state.buffer.count > count + 20, "samples")
        assert _stored(rig) == {}
        rig.http.held.set()
        _until(lambda: set(_stored(rig)) == {EARLIER}, "the earlier ride")
        pc.settled()
        assert pc.state.buffer.recording
        _stop(ws)
    assert len(_stored(rig)) == 2


def test_another_process_does_not_upload_a_ride_still_being_recorded(rig):
    child = _other_process("server driving", EARLIER)
    try:
        rig.pc.dial()
        rig.pc.settled()
        assert rig.http.seen == [] and len(_waiting()) == 1
    finally:
        _kill(child)
    rig.pc.cut()
    rig.pc.dial()
    _until(lambda: set(_stored(rig)) == {EARLIER}, "the ride")


@pytest.mark.parametrize("call", ["ble.release", "ble.prepare"])
def test_ending_a_ride_discards_no_other(rig, call):
    pc = rig.pc
    pc.ride_offline()
    if call == "ble.release":
        pc.call("ble.release")  # of a connect that never came about
    else:
        async def refuse(conn, cancelled=None):
            raise RuntimeError("no control")

        blemod.bledevices.prepare_trainer = refuse
        pc.call("ble.connect", started_at="2026-09-01T11:00:00", prepare=False)
        with pytest.raises(RuntimeError, match="no control"):
            pc.call("ble.prepare")
        pc.call("ble.release")
    pc.settled()
    pc.dial()
    _until(lambda: EARLIER in _stored(rig), "the earlier ride")
    pc.settled()
    assert set(_stored(rig)) == {EARLIER} and _waiting() == []


def test_a_ride_left_to_the_connector_is_uploaded_without_a_reconnect(rig):
    pc = rig.pc
    pc.dial()
    pc.call("ble.connect", started_at=EARLIER, name="Ride", ftp=200.0)
    _until(lambda: pc.state.buffer.count >= 3, "samples")
    pc.call("ble.release", discard_buffer=False)
    _until(lambda: set(_stored(rig)) == {EARLIER}, "the ride")


def test_a_ride_cut_short_under_its_server_is_not_uploaded_as_well(rig):
    """A scan takes the radio from it. The server saves what it has seen."""
    pc = rig.pc
    pc.ride_offline()
    pc.dial()
    _until(lambda: set(_stored(rig)) == {EARLIER}, "the earlier ride")
    pc.call("ble.connect", started_at="2026-09-01T11:00:00", ftp=200.0)
    _until(lambda: pc.state.buffer.count >= 3, "samples")
    for _ in range(2):
        pc.call("ble.scan")
        pc.settled()
    assert len(_waiting()) == 1
    pc.call("ble.release")
    pc.settled()
    assert rig.http.seen == [EARLIER] and _waiting() == []


# ------------------------------------------------------------- what can fail
def test_a_ride_uploaded_again_after_a_crash_is_stored_once(rig, monkeypatch):
    """Killed, or kept from deleting the file, once the server had the ride."""
    rig.pc.ride_offline()
    with monkeypatch.context() as patch:
        patch.setattr(buffermod.RideBuffer, "discard", lambda self: None)
        rig.pc.dial()
        _until(lambda: EARLIER in _stored(rig), "the ride")
        rig.pc.settled()
    assert len(_waiting()) == 1
    rig.pc.cut()
    rig.pc.dial()
    rig.pc.settled()
    assert rig.http.seen == [EARLIER, EARLIER]
    assert set(_stored(rig)) == {EARLIER} and _waiting() == []


@pytest.mark.parametrize("status", [400, 413, 422])
def test_a_ride_the_server_rejects_is_kept_out_of_the_way(rig, status):
    later = "2026-09-01T11:00:00"
    rig.pc.ride_offline()
    rig.pc.ride_offline(later)
    rig.http.answers = [status]
    rig.pc.dial()
    _until(lambda: later in _stored(rig), "the later ride")
    rig.pc.settled()
    assert set(_stored(rig)) == {later} and _waiting() == []
    [kept] = _rejected()
    with open(kept) as handle:
        assert json.loads(handle.readline())["started_at"] == EARLIER
    assert f"HTTP {status}" in rig.pc.connector.status.notice
    rig.pc.cut()
    rig.pc.dial()
    rig.pc.settled()
    assert rig.http.seen == [EARLIER, later]


@pytest.mark.parametrize("status", [401, 503])
def test_a_server_that_takes_no_rides_is_asked_once(rig, status):
    rig.pc.ride_offline()
    rig.pc.ride_offline("2026-09-01T11:00:00")
    rig.http.answers = [status]
    rig.pc.dial()
    _until(lambda: rig.http.seen, "the upload")
    rig.pc.settled()
    assert rig.http.seen == [EARLIER]
    assert len(_waiting()) == 2 and _rejected() == []


def test_a_damaged_file_keeps_no_other_ride_waiting(rig):
    rig.pc.ride_offline()
    for name, content in {
        "ride-0.jsonl": b"\xff\x00\xfe\n[100, 90, 140]\n",  # not a header
        "ride-1.jsonl": b'{"kind": "start", "started_at": "2026-08-01"}\n',
    }.items():
        with open(os.path.join(_folder(), name), "wb") as handle:
            handle.write(content)
    with open(rig.pc.state.buffer.path, "ab") as handle:
        handle.write(b"\x00\xff\x00")  # what a power cut can leave
    rig.pc.dial()
    _until(lambda: set(_stored(rig)) == {EARLIER}, "the good ride")
    rig.pc.settled()
    # Of a ride that never had a second there is nothing to keep.
    assert _waiting() == []
    assert [os.path.basename(path)[:12] for path in _rejected()] == [
        "ride-0.jsonl"]


# ------------------------------------------------------------ space and files
def test_a_ride_with_no_room_left_drops_no_other_and_says_so(rig, monkeypatch):
    monkeypatch.setattr(buffermod, "MAX_RIDES", 2)
    pc = rig.pc
    later = "2026-09-01T11:00:00"
    pc.ride_offline()
    pc.ride_offline(later)
    rig.http.answers = [503]
    pc.dial()
    _until(lambda: rig.http.seen, "the first try")
    pc.settled()
    kept = sorted(_waiting())
    with _page(rig) as ws:
        connected = _running(ws)
        assert any("too many earlier ones" in text
                   for text in connected["warnings"])
        assert sorted(_waiting()) == kept
        _stop(ws)
    _until(lambda: len(_stored(rig)) == 3, "all three")
    pc.settled()
    with _page(rig) as ws:  # there is room again
        assert _running(ws)["warnings"] == [] and len(_waiting()) == 1


def test_only_the_newest_rejected_rides_are_kept_and_the_log_says_so(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(buffermod, "MAX_REJECTED", 2)
    for number in range(3):
        ride = buffermod.RideBuffer(str(tmp_path / f"ride-{number}.jsonl"))
        ride.start(EARLIER, "Ride", 200.0, None)
        ride.append(power=100)
        ride.finish()
        os.utime(ride.path, (1000 + number, 1000 + number))
        ride.set_aside("no")
    assert sorted(name[:6] for name in os.listdir(tmp_path)
                  if name.endswith(".rejected")) == [
        "ride-1", "ride-2"]
    assert "deleting the rejected ride" in caplog.text
    assert "ride-0.jsonl" in caplog.text


@pytest.mark.skipif(os.name == "nt", reason="the folder's ACL covers the files")
def test_a_ride_is_readable_by_its_rider_only(rig):
    rig.pc.ride_offline()
    [path] = _waiting()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(_folder()).st_mode) == 0o700
