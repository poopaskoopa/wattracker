"""A ride waits on the connector's disk until the server has it (issue #613).

There used to be one file, and the next ride overwrote it. Here the connector
is the real one, its session included, over the test client's socket. Only the
radio and the transport are simulated. It counts up by a watt a second, so a
ride's own samples say which ones are missing.
"""
import asyncio
import contextlib
import errno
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
from wattracker.backend import remote_ble  # noqa: E402
from wattracker.ingest import importer  # noqa: E402
from wattracker_connector import ble_handlers as blemod  # noqa: E402
from wattracker_connector import buffer as buffermod  # noqa: E402
from wattracker_connector import client as clientmod  # noqa: E402
from wattracker_connector.client import Connector  # noqa: E402
from wattracker_connector.handlers import ConnectorConfig  # noqa: E402

WAIT = 20.0
EARLIER = "2026-09-01T10:00:00"
LATER = "2026-09-01T11:00:00"


def _until(ready, what):
    deadline = time.monotonic() + WAIT
    while not ready():
        assert time.monotonic() < deadline, f"never saw {what}"
        time.sleep(0.005)


class CountingRadio(FakeRadio):
    def __init__(self):
        super().__init__(power=0)
        self.stops = 0

    def latest_power(self):
        self.power += 1
        return self.power

    async def async_stop(self):
        self.stops += 1
        await super().async_stop()

    async def async_disable_erg(self):  # a stop as well
        self.stops += 1
        await super().async_disable_erg()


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
        status, body = answer, b"<html>no</html>"
        if isinstance(answer, tuple):
            status, body = answer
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
        self.older = False  # it does not say that it has to be told a name
        self.boot(token)
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever)
        self.thread.start()
        self.session = None

    def boot(self, token):
        self.connector = Connector(
            "http://testserver", token,
            ConnectorConfig(activities_dir=None, workouts_dir=None))
        self.state = self.connector.ble

    def kill(self):
        """The process is gone, and its locks with it. Then start another."""
        async def die():
            if self.state.sampler is not None:
                self.state.sampler.cancel()
            for ride in [self.state.buffer, *getattr(self.state, "driven", [])]:
                if ride._held is not None:
                    ride._held.close()

        self.run(die())
        self.boot(self.connector.token)

    # -- what the connector takes for the websockets package
    def connect(self, url, additional_headers=None, **_kw):
        pc, lost = self, asyncio.Event()
        if self.older:
            additional_headers.pop("X-Wattracker-Settles", None)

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


def _copies(rig):
    """[(started_at, power, whether it counts), ...], the longest first."""
    with contextlib.closing(db.connect()) as conn:
        ids = [row["id"] for row in conn.execute("SELECT id FROM activities")]
    rows = [db.get_activity(rig.uid, row) for row in ids]
    return sorted(
        ((row["start_time"], row["streams"]["power"],
          row["duplicate_of"] is None) for row in rows),
        key=lambda copy: -len(copy[1]))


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
    later = LATER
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
    later = LATER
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


# ----------------------------------------------- who has which ride, and when
def _older_server(rig, monkeypatch):
    """One that names no ride, and does not know a connector's copy again."""
    rig.pc.older = True
    save = importer.save_ride_record

    def without_id(*args, ride_id=None, partial=False, **kwargs):
        return save(*args[:7], **kwargs)

    monkeypatch.setattr(importer, "save_ride_record", without_id)
    # It takes every connector to have the ride it was driving.
    monkeypatch.setattr(
        remote_ble.RemoteConnection, "keeps_every_ride", True, raising=False)


def _offline(ws):
    _receive_until(ws, lambda m: m.get("status") == "connector_offline",
                   "the connector being away")


def _stop_while_away(ws):
    _offline(ws)
    ws.send_json({"action": "stop"})
    _receive_until(ws, lambda m: m.get("status") == "connector_lost",
                   "the hand-over")


@pytest.mark.parametrize("older_server", [False, True])
@pytest.mark.parametrize("leave", ["stop", "close"])
def test_a_ride_that_lost_the_radio_and_was_not_saved_is_uploaded(
    rig, monkeypatch, leave, older_server
):
    """The next ride is saved. That says nothing about this one."""
    if older_server:
        _older_server(rig, monkeypatch)
    pc = rig.pc
    pc.dial()
    with contextlib.ExitStack() as stack, _page(rig) as first:
        _running(first)
        start = pc.state.ride["started_at"]
        count = pc.state.buffer.count
        second = stack.enter_context(_page(rig))
        _running(second)
        pc.cut()
        if leave == "stop":
            _stop_while_away(first)
        else:
            _offline(first)
            first.close()
        _offline(second)
        pc.dial()
        _receive_until(
            second, lambda m: m.get("status") == "connector_resumed", "the rest")
        _stop(second)
    _until(lambda: len(_stored(rig)) == 2, "both rides")
    pc.settled()
    power = _stored(rig)[start]
    assert len(power) >= count and power == list(range(1, len(power) + 1))
    assert _waiting() == []


@pytest.mark.parametrize("end", ["link down", "link up"])
def test_a_ride_that_outlives_the_one_after_it_is_stored_once(rig, end):
    pc = rig.pc
    pc.dial()
    with _page(rig) as first:
        _running(first)
        start = pc.state.ride["started_at"]
        with _page(rig) as second:
            _running(second)
            _stop(second)
            # Nothing keeps its copy from being uploaded from here on.
        if end == "link down":
            pc.cut()
            _stop_while_away(first)
            pc.dial()
        else:
            # Its copy has come from the connector, so there is one to show.
            _until(lambda: start in _stored(rig), "the first ride")
            first.send_json({"action": "stop"})
            over = _receive_until(
                first, lambda m: m.get("status") == "finished", "the end")
            assert over["activity_id"] is not None
    _until(lambda: start in _stored(rig), "the first ride")
    pc.settled()
    assert len(_stored(rig)) == 2 and _waiting() == []


def test_a_server_that_died_with_two_rides_saves_the_third_only(rig):
    pc = rig.pc
    pc.dial()
    with _page(rig) as first:
        _running(first)
        starts = {pc.state.ride["started_at"]}
        with _page(rig) as second:
            _running(second)
            starts.add(pc.state.ride["started_at"])
            pc.cut()
            _offline(first)
            _offline(second)
    transfergate.reset()  # a new process knows nothing of them
    assert _stored(rig) == {}
    pc.dial()
    with _page(rig) as third:  # before the connector gives up on the second
        _running(third)
        _stop(third)
    _until(lambda: len(_stored(rig)) == 3, "all three")
    pc.settled()
    assert starts < set(_stored(rig)) and _waiting() == []


@pytest.mark.parametrize("end", ["stop", "quit", "kill"])
def test_a_ride_saved_before_a_reload_is_not_uploaded_as_well(
    rig, monkeypatch, end
):
    monkeypatch.setattr(clientmod, "CLAIM_TIMEOUT_S", 0.05)
    pc = rig.pc
    real = connectorhub.ConnectorSession.call

    async def call(self, method, *args, **kwargs):
        if method == "ble.settled":  # a message may well get lost
            raise connectorhub.ConnectorUnavailable("lost")
        return await real(self, method, *args, **kwargs)

    monkeypatch.setattr(connectorhub.ConnectorSession, "call", call)
    pc.dial()
    with _page(rig) as first:
        _running(first)
        with _page(rig) as second:
            _running(second)
            first.close()
            _until(lambda: len(_stored(rig)) == 1, "the first ride")
            pc.cut()
            if end != "stop":
                pc.run(pc.state.teardown()) if end == "quit" else pc.kill()
            _stop_while_away(second)
    pc.dial()
    _until(lambda: len(_stored(rig)) >= 2, "the second ride")
    _until(lambda: _waiting() == [], "every upload")
    pc.settled()
    assert len(_stored(rig)) == 2


def test_the_connector_is_told_of_a_saved_ride_without_the_radio(rig):
    pc = rig.pc
    pc.dial()
    with _page(rig) as first:
        _running(first)
        with _page(rig) as second:
            _running(second)
            assert len(_waiting()) == 2
            first.close()
            _until(lambda: _waiting() == [pc.state.buffer.path], "its deletion")
            assert pc.state.buffer.recording
            _stop(second)
    pc.settled()
    assert len(_stored(rig)) == 2 and rig.http.seen == []


@pytest.mark.parametrize("older_connector", [False, True])
def test_a_ride_whose_release_got_lost_is_stored_once(
    rig, monkeypatch, older_connector
):
    monkeypatch.setattr(clientmod, "CLAIM_TIMEOUT_S", 0.05)
    pc = rig.pc
    pc.older = older_connector
    real = connectorhub.ConnectorSession.call

    async def call(self, method, *args, **kwargs):
        if method == "ble.release":
            raise connectorhub.ConnectorUnavailable("lost")
        return await real(self, method, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(connectorhub.ConnectorSession, "call", call)
        pc.dial()
        with _page(rig) as ws:
            _running(ws)
            _stop(ws)
        assert len(_stored(rig)) == 1
        pc.cut()
    pc.dial()
    _until(lambda: rig.http.seen and _waiting() == [], "the upload")
    pc.settled()
    assert len(_stored(rig)) == 1


@pytest.mark.parametrize("older_connector", [False, True])
def test_a_ride_the_server_fails_to_save_is_uploaded(
    rig, monkeypatch, older_connector
):
    rig.pc.older = older_connector
    save, failures = importer.save_ride_record, [OSError("disk full")]

    def failing(*args, **kwargs):
        if failures:
            raise failures.pop()
        return save(*args, **kwargs)

    monkeypatch.setattr(importer, "save_ride_record", failing)
    rig.pc.dial()
    with _page(rig) as ws:
        _running(ws)
        start = rig.pc.state.ride["started_at"]
        _stop(ws)
    _until(lambda: set(_stored(rig)) == {start}, "the ride")


@pytest.mark.parametrize("older_server", [False, True])
def test_an_ordinary_ride_is_not_uploaded(rig, monkeypatch, older_server):
    if older_server:
        _older_server(rig, monkeypatch)
    rig.pc.dial()
    with _page(rig) as ws:
        _running(ws)
        _stop(ws)
    rig.pc.settled()
    assert len(_stored(rig)) == 1
    assert rig.http.seen == [] and _waiting() == []


def test_a_ride_that_never_began_is_not_kept(rig):
    blemod.bledevices.latest_power = lambda: 0
    rig.pc.dial()
    with _page(rig) as ws:
        _receive_until(ws, lambda m: "elapsed" in m, "a second")
        _until(lambda: rig.pc.state.buffer.count, "a sample")
        _stop(ws)
    rig.pc.settled()
    assert _stored(rig) == {} and rig.http.seen == [] and _waiting() == []


def _blink_then_end(rig, monkeypatch, leave):
    """The link is down between two looks at it, and then the ride ends.

    Returns the ride's name and the power of the seconds the server missed.
    """
    pc = rig.pc
    pc.dial()
    with _page(rig) as ws:
        _running(ws)
        start = pc.state.ride["started_at"]
        monkeypatch.setattr(servermod, "RIDE_POLL_INTERVAL_S", 1.0)
        time.sleep(0.2)  # now it is in that wait
        pc.cut()
        count = pc.state.buffer.count
        _until(lambda: pc.state.buffer.count > count + 5, "offline samples")
        pc.dial()
        if leave == "stop":
            _stop(ws)
        else:
            ws.close()
        _until(lambda: not pc.state.riding, "the release")
    return start, set(range(count + 1, count + 6))


@pytest.mark.parametrize("older_connector", [False, True])
@pytest.mark.parametrize("leave", ["stop", "close"])
def test_a_ride_that_ends_right_after_a_lost_link_is_saved_whole(
    rig, monkeypatch, leave, older_connector
):
    """An older connector would upload it only when it next dials in."""
    rig.pc.older = older_connector
    _start, missed = _blink_then_end(rig, monkeypatch, leave)
    _until(lambda: len(_stored(rig)) == 1, "the ride")
    rig.pc.settled()
    [power] = _stored(rig).values()
    assert missed <= set(power)
    assert rig.http.seen == [] and _waiting() == []


@pytest.mark.parametrize("trouble", ["refused", "silent"])
@pytest.mark.parametrize("older_connector", [False, True])
@pytest.mark.parametrize("leave", ["stop", "close"])
def test_a_ride_that_cannot_be_caught_up_with_at_its_end_is_not_lost(
    rig, monkeypatch, leave, older_connector, trouble
):
    stopped = []

    async def catchup(since=0):
        stopped.append(blemod.bledevices.stops)
        if trouble == "refused":
            raise RuntimeError("no")
        await asyncio.sleep(WAIT)

    monkeypatch.setattr(servermod, "_LAST_CATCHUP_WAIT_S", 0.2)
    rig.pc.older = older_connector
    rig.pc.connector._handlers["ble.catchup"] = catchup
    start, missed = _blink_then_end(rig, monkeypatch, leave)
    assert stopped == [1]  # the trainer does not wait for this
    if older_connector:
        # Saved here too, as its own copy may never come. This one's does.
        _until(lambda: len(_copies(rig)) == 2, "both copies")
    _until(lambda: set(_stored(rig)) == {start}, "the connector's copy")
    assert missed <= set(_stored(rig)[start])
    assert len(_copies(rig)) == 1 + older_connector


@pytest.mark.parametrize("leave", ["stop", "close"])
def test_a_ride_an_older_connector_has_overwritten_is_saved_here(rig, leave):
    """It has one file, and another ride is in it by now."""
    pc = rig.pc
    pc.older = True
    pc.dial()
    with _page(rig) as first:
        _running(first)
        start = pc.state.ride["started_at"]
        with _page(rig) as second:
            _running(second)
            for path in _waiting():
                if path != pc.state.buffer.path:
                    os.unlink(path)
            pc.cut()
            _offline(first)
            _stop(first) if leave == "stop" else first.close()
            _until(lambda: len(_stored(rig)) == 1, "the first ride")
            assert start not in _stored(rig)
            pc.dial()
            _receive_until(
                second, lambda m: m.get("status") == "connector_resumed",
                "the rest")
            _stop(second)
    _until(lambda: len(_stored(rig)) == 2, "both rides")


def test_a_ride_goes_on_after_the_link_was_down_between_two_looks(
    rig, monkeypatch
):
    pc = rig.pc
    pc.dial()
    with _page(rig) as ws:
        _running(ws)
        poll = servermod.RIDE_POLL_INTERVAL_S
        monkeypatch.setattr(servermod, "RIDE_POLL_INTERVAL_S", 1.0)
        time.sleep(0.2)  # now it is in that wait
        pc.cut()
        pc.dial()
        monkeypatch.setattr(servermod, "RIDE_POLL_INTERVAL_S", poll)
        _receive_until(
            ws, lambda m: m.get("status") == "connector_resumed", "the rest")
        _until(lambda: pc.state.claimed, "the ride being driven again")
        _stop(ws)
    pc.settled()
    assert len(_stored(rig)) == 1
    assert rig.http.seen == [] and _waiting() == []


def test_a_ride_without_the_radio_does_not_take_over_the_one_that_has_it(rig):
    pc = rig.pc
    pc.dial()
    with _page(rig) as first:
        _running(first)
        start = pc.state.ride["started_at"]
        count = pc.state.buffer.count
        with _page(rig) as second:
            _running(second)
            pc.cut()
            _offline(first)
            _offline(second)
            pc.dial()
            over = _receive_until(
                first, lambda m: m.get("status") in (
                    "connector_resumed", "connector_lost"), "its end")
            assert over["status"] == "connector_lost"
            _receive_until(
                second, lambda m: m.get("status") == "connector_resumed",
                "the rest")
            _stop(second)
    _until(lambda: len(_stored(rig)) == 2, "both rides")
    pc.settled()
    power = _stored(rig)[start]
    assert len(power) >= count and power == list(range(1, len(power) + 1))
    assert _waiting() == []


def _offline_for(rig, ws, samples=20):
    """Rides on without the link. Returns the power the server missed."""
    pc = rig.pc
    pc.cut()
    count = pc.state.buffer.count
    _offline(ws)
    _until(lambda: pc.state.buffer.count > count + samples, "offline samples")
    return set(range(count + 1, count + samples))


def _back(ws):
    return _receive_until(
        ws, lambda m: m.get("status") == "connector_resumed", "the rest")


@pytest.mark.parametrize("says", [
    "nothing", "rows it cannot read", "less than was seen", "no count",
    "half of it", "rubbish"])
def test_a_ride_with_a_hole_does_not_stand_in_for_the_whole_one(
    rig, monkeypatch, says
):
    """The workout goes on without the seconds that do not come."""
    monkeypatch.setattr(servermod, "CATCH_UP_WAIT_S", 0.2)
    pc = rig.pc
    real = pc.connector._handlers["ble.catchup"]

    async def catchup(since=0):
        answer = await real(since=since)
        if says == "nothing":
            raise RuntimeError("no")
        if says == "rows it cannot read":
            return {**answer, "samples": []}
        if says == "less than was seen":
            return {**answer, "samples": [], "count": 0}
        if says == "no count":
            return {"active": True, "samples": answer["samples"]}
        if says == "half of it":
            return {**answer, "samples": answer["samples"][::2]}
        return {**answer, "samples": [None] * len(answer["samples"])}

    pc.connector._handlers["ble.catchup"] = catchup
    pc.dial()
    with _page(rig) as ws:
        _running(ws)
        start = pc.state.ride["started_at"]
        _offline_for(rig, ws)
        pc.dial()
        assert _back(ws)["riding"]
        pc.connector._handlers["ble.catchup"] = real
        _receive_until(ws, lambda m: m.get("status") == "running"
                       and "connector_offline" not in m, "the workout going on")
        # That the next gap is filled does not mend this one.
        later = _offline_for(rig, ws)
        pc.dial()
        assert _back(ws)["replayed"] >= len(later)
        _stop(ws)
    _until(lambda: start in _stored(rig), "the whole ride")
    pc.settled()
    whole, holed = _copies(rig)
    assert whole[0] == start and holed[0] != start
    assert whole[1] == list(range(1, len(whole[1]) + 1))
    assert later <= set(holed[1])
    # Training load counts the one.
    assert (whole[2], holed[2]) == (True, False)


@pytest.mark.parametrize("trouble", [
    "link lost", "file busy", "overtaken", "overtaken, then link lost"])
def test_missed_seconds_are_asked_for_until_they_come(
    rig, monkeypatch, trouble
):
    """Live ones that came meanwhile do not hide that they are missing."""
    monkeypatch.setattr(remote_ble, "_CATCH_UP_AGAIN_S", 0.01)
    pc = rig.pc
    real, asked = pc.connector._handlers["ble.catchup"], []

    async def catchup(since=0):
        asked.append(since)
        answer = await real(since=since)
        if len(asked) == 2 and trouble == "overtaken, then link lost":
            await asyncio.sleep(WAIT)
        if len(asked) > 1:
            return answer
        if trouble == "file busy":
            return {**answer, "samples": []}
        count = pc.state.buffer.count
        while pc.state.buffer.count < count + 5:
            await asyncio.sleep(0.005)
        if trouble == "link lost":
            await asyncio.sleep(WAIT)
        return answer

    pc.connector._handlers["ble.catchup"] = catchup
    pc.dial()
    with _page(rig) as ws:
        _running(ws)
        missed = _offline_for(rig, ws)
        pc.dial()
        _until(lambda: asked, "the request")
        if trouble == "overtaken, then link lost":
            _until(lambda: len(asked) == 2, "the second request")
        if trouble.endswith("link lost"):
            count = pc.state.buffer.count
            _until(lambda: pc.state.buffer.count > count + 10, "live samples")
            pc.cut()
            pc.dial()
        assert _back(ws)["replayed"] >= len(missed)
        _stop(ws)
    pc.settled()
    [(_start, power, _counts)] = _copies(rig)
    seconds = [watts for watts in power if min(missed) <= watts <= max(missed)]
    assert missed <= set(seconds)
    assert seconds == sorted(set(seconds))  # in order, and each only once
    assert len(asked) > 1 and ("overtaken" in trouble) == (asked[1] > asked[0])
    assert rig.http.seen == [] and _waiting() == []


def test_the_last_of_the_missed_seconds_is_not_counted_twice(
    rig, monkeypatch
):
    pc = rig.pc
    pc.dial()
    with _page(rig) as ws:
        _running(ws)
        _offline_for(rig, ws)
        before = ws.receive_json()["elapsed"]
        pc.dial()
        told = _back(ws)
        assert ws.receive_json()["elapsed"] == before + told["replayed"]
        _stop(ws)


def test_a_second_that_came_just_before_the_link_went_is_not_lost(
    rig, monkeypatch
):
    """It is here, but the ride had not got to it yet."""
    pc = rig.pc
    pc.dial()
    with _page(rig) as ws:
        _running(ws)
        monkeypatch.setattr(servermod, "RIDE_POLL_INTERVAL_S", 1.0)
        time.sleep(0.2)  # now it is in that wait, and seconds come in
        count = pc.state.buffer.count
        pc.cut()
        pc.dial()
        _stop(ws)
    pc.settled()
    [(_start, power, _counts)] = _copies(rig)
    assert set(range(count - 10, count + 1)) <= set(power)
    assert rig.http.seen == []


_ENDINGS = ["stop", "close", "revoked", "error", "offline for good",
            "inactivity", "workout over", "replay"]
_CATCH_UPS = ["none", "asked", "answered", "half fetched", "half replayed",
              "failed", "timed out"]


@pytest.mark.parametrize("older_connector", [False, True])
@pytest.mark.parametrize("catch_up", _CATCH_UPS)
@pytest.mark.parametrize("end", _ENDINGS)
def test_however_a_ride_ends_all_of_it_is_stored_somewhere(
    rig, monkeypatch, end, catch_up, older_connector
):
    pc, radio = rig.pc, blemod.bledevices
    pc.older = older_connector
    monkeypatch.setattr(clientmod, "CLAIM_TIMEOUT_S", 0.5)
    monkeypatch.setattr(servermod, "_LAST_CATCHUP_WAIT_S", 1.5)
    monkeypatch.setattr(servermod, "CATCH_UP_WAIT_S", 0.5)
    monkeypatch.setattr(remote_ble, "_CATCH_UP_AGAIN_S", 0.01)
    by_itself = end in ("inactivity", "workout over", "replay")

    rides, conns, reached = [], [], threading.Event()

    class Controller(servermod.RideController):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            rides.append(self)

        def tick(self, *args, **kwargs):
            if conns and len(conns[-1].fetched) == 10:
                if catch_up == "half replayed":
                    conns[-1].fetched[0] = ("no number", None, None)
                    reached.set()
                    raise ValueError
            return super().tick(*args, **kwargs)

    monkeypatch.setattr(servermod, "RideController", Controller)
    real_catch_up = remote_ble.RemoteConnection.catch_up

    def noted(self):
        conns.append(self)
        return real_catch_up(self)

    monkeypatch.setattr(remote_ble.RemoteConnection, "catch_up", noted)
    real, asked = pc.connector._handlers["ble.catchup"], []

    async def catchup(since=0):
        asked.append(since)
        answer = await real(since=since)
        if catch_up == "failed":
            reached.set()
            raise RuntimeError("no")
        if catch_up in ("asked", "timed out") or (
            catch_up == "half fetched" and len(asked) > 1
        ):
            if catch_up != "timed out":
                reached.set()
            await asyncio.sleep(WAIT)
        if catch_up == "half fetched":
            count = pc.state.buffer.count
            while pc.state.buffer.count < count + 5:
                await asyncio.sleep(0.005)
        return answer

    pc.connector._handlers["ble.catchup"] = catchup
    if catch_up == "answered":
        real_wait = servermod._RidePage.wait_for

        async def hold_back(self, task, timeout):
            await asyncio.wait({task}, timeout=timeout)
            reached.set()
            if by_itself:
                return await real_wait(self, task, timeout)
            await asyncio.sleep(0.01)
            return False

        monkeypatch.setattr(servermod._RidePage, "wait_for", hold_back)

    def stop_pedalling():
        if end != "inactivity":
            rides[-1].status = "cooldown"
        radio.latest_power = lambda: 0

    pc.dial()
    with _page(rig) as ws:
        _running(ws)
        missed = set()
        if catch_up != "none" or end == "replay":
            pc.cut()
            count = pc.state.buffer.count
            _offline(ws)
            _until(lambda: pc.state.buffer.count > count + 20, "offline seconds")
            missed = set(range(count + 1, count + 20))
            if end == "replay":
                # The ride is over by the time the link is back; or is it?
                more = pc.state.buffer.count
                stop_pedalling()
                _until(lambda: pc.state.buffer.count > more + 20, "a rest")
                power = radio.power
                del radio.latest_power
                _until(lambda: radio.power > power + 20, "riding on")
                missed |= set(range(power + 1, power + 20))
            pc.dial()
            if catch_up == "timed out" or end == "replay":
                if catch_up == "timed out":
                    _back(ws)
            else:
                assert reached.wait(WAIT)
        stops, began = radio.stops, time.monotonic()
        if end == "stop":
            ws.send_json({"action": "stop"})
        elif end == "close":
            ws.close()
        elif end == "revoked":
            monkeypatch.setattr(
                servermod, "_connector_session_still_paired", lambda _ws: False)
        elif end == "error":
            def fail(_ws):
                raise RuntimeError("anything")
            monkeypatch.setattr(
                servermod, "_connector_session_still_paired", fail)
        elif end == "offline for good":
            monkeypatch.setattr(servermod, "CONNECTOR_OFFLINE_TIMEOUT_S", 0.05)
            pc.cut()
        elif end == "inactivity":
            monkeypatch.setattr(servermod, "RIDE_INACTIVITY_TIMEOUT_S", 20)
            stop_pedalling()
        elif end == "workout over" or rides[-1].status != "finished":
            stop_pedalling()
        if end in ("stop", "close", "revoked", "error"):
            _until(lambda: radio.stops > stops, "the trainer's stop")
            assert time.monotonic() - began < 1, "the trainer had to wait"
        if end != "offline for good":
            _until(lambda: not pc.state.riding, "the release")
    if end == "offline for good":
        pc.dial()
    _until(lambda: not pc.state.riding, "the release")
    _until(lambda: radio.stops, "the trainer's stop")

    def stored():
        return _copies(rig) and any(
            missed <= set(power) for _at, power, _counts in _copies(rig))

    if not stored():  # then the connector must still have it, and send it
        pc.cut()
        pc.dial()
    _until(stored, "the whole ride")
    pc.settled()
    copies = _copies(rig)
    assert missed <= set(copies[0][1])
    assert [counts for _at, _power, counts in copies].count(True) == 1
    # Nobody goes on asking once the ride is over.
    assert all(conn._catching_up is None for conn in conns)


@pytest.mark.parametrize("older_connector", [False, True])
@pytest.mark.parametrize("end", ["stop", "close", "offline for good"])
def test_a_ride_begun_while_the_link_was_down_is_not_lost(
    rig, monkeypatch, end, older_connector
):
    """Here it never began, so there is nothing to save, and much to keep."""
    monkeypatch.setattr(servermod, "_LAST_CATCHUP_WAIT_S", 0.1)
    monkeypatch.setattr(clientmod, "CLAIM_TIMEOUT_S", 0.5)
    pc, radio = rig.pc, blemod.bledevices
    pc.older = older_connector
    asked = []

    async def refuse(since=0):
        asked.append(since)
        raise RuntimeError("no")

    pc.connector._handlers["ble.catchup"] = refuse
    radio.latest_power = lambda: 0
    pc.dial()
    with _page(rig) as ws:
        _receive_until(ws, lambda m: m.get("started") is False, "the wait")
        pc.cut()
        _offline(ws)
        del radio.latest_power
        _until(lambda: radio.power > 30, "the riding")
        if end == "offline for good":
            monkeypatch.setattr(servermod, "CONNECTOR_OFFLINE_TIMEOUT_S", 0.05)
            _receive_until(
                ws, lambda m: m.get("status") == "finished", "the end")
            pc.dial()
        else:
            pc.dial()
            _until(lambda: asked, "the request")
            if end == "stop":
                ws.send_json({"action": "stop"})
            else:
                ws.close()
        _until(lambda: not pc.state.riding, "the release")
    _until(lambda: _copies(rig), "the ride")
    [(_start, power, counts)] = _copies(rig)
    assert set(range(1, 30)) <= set(power) and counts


def test_a_ride_is_whole_only_when_nothing_is_on_its_way():
    conn = remote_ble.RemoteConnection(
        lambda: None, remote_ble.RemoteSampleSink())
    conn.attach()
    assert conn.whole
    conn._catching_up = object()
    assert not conn.whole
    conn._catching_up = None
    conn.fetched.append((200, 90, 140))
    assert not conn.whole
    conn.fetched.clear()
    assert conn.whole
    conn.ride_on_without()
    assert not conn.whole


def test_the_request_for_missed_seconds_ends_with_the_ride(rig, monkeypatch):
    monkeypatch.setattr(servermod, "_LAST_CATCHUP_WAIT_S", 0.1)
    pc, tasks = rig.pc, []
    real = remote_ble.RemoteConnection.catch_up

    def noted(self):
        tasks.append(real(self))
        return tasks[-1]

    monkeypatch.setattr(remote_ble.RemoteConnection, "catch_up", noted)

    async def refuse(since=0):
        raise RuntimeError("no")

    pc.connector._handlers["ble.catchup"] = refuse
    pc.dial()
    with _page(rig) as ws:
        _running(ws)
        _offline_for(rig, ws)
        pc.dial()
        _until(lambda: tasks, "the request")
        ws.close()
        _until(lambda: not pc.state.riding, "the release")
    assert all(task.done() for task in tasks)


def test_every_reconnect_gets_the_full_time_to_catch_up(rig, monkeypatch):
    monkeypatch.setattr(servermod, "CATCH_UP_WAIT_S", 0.6)
    pc = rig.pc
    real, asked = pc.connector._handlers["ble.catchup"], []

    async def catchup(since=0):
        asked.append(since)
        await asyncio.sleep(WAIT if len(asked) < 3 else 0.3)
        return await real(since=since)

    pc.connector._handlers["ble.catchup"] = catchup
    pc.dial()
    with _page(rig) as ws:
        _running(ws)
        missed = _offline_for(rig, ws)
        for times in (1, 2):
            pc.dial()
            _until(lambda: len(asked) == times, "the request")
            time.sleep(0.4)
            pc.cut()
        pc.dial()
        assert _back(ws)["replayed"] >= len(missed)
        _stop(ws)
    pc.settled()
    [(_start, power, _counts)] = _copies(rig)
    assert missed <= set(power)


def test_a_rating_finds_the_copy_that_counts(rig):
    when = importer.parse_naive(EARLIER)
    part, whole = (
        importer.save_ride_record(
            rig.uid, when, seconds, {"power": [200] * seconds}, "Endurance",
            200.0, None, EARLIER, partial=partial)[0]
        for seconds, partial in ((50, True), (100, False)))
    answer = rig.client.post(f"/api/activity/{part}/rpe", json={"rpe": 7})
    assert answer.status_code == 200 and answer.json()["rpe"] == 7
    assert db.get_activity(rig.uid, whole)["rpe"] == 7


@pytest.mark.parametrize("noticed", [True, False])
@pytest.mark.parametrize("end", ["stop", "close", "revoked"])
def test_no_ending_waits_for_the_missed_seconds(
    rig, monkeypatch, end, noticed
):
    pc = rig.pc
    asked = threading.Event()

    async def catchup(since=0):
        asked.set()
        await asyncio.sleep(WAIT)

    pc.connector._handlers["ble.catchup"] = catchup
    monkeypatch.setattr(servermod, "_LAST_CATCHUP_WAIT_S", 1.5)
    pc.dial()
    with _page(rig) as ws:
        _running(ws)
        start = pc.state.ride["started_at"]
        if noticed:
            missed = _offline_for(rig, ws)
            pc.dial()
        else:
            monkeypatch.setattr(servermod, "RIDE_POLL_INTERVAL_S", 0.5)
            time.sleep(0.1)  # now it is in that wait
            pc.cut()
            count = pc.state.buffer.count
            _until(lambda: pc.state.buffer.count > count + 3, "a few samples")
            missed = {count + 1, count + 2}
            pc.dial()
            monkeypatch.setattr(servermod, "RIDE_POLL_INTERVAL_S", 0.01)
        assert asked.wait(WAIT)
        assert blemod.bledevices.stops == 0
        began = time.monotonic()
        if end == "stop":
            ws.send_json({"action": "stop"})
        elif end == "close":
            ws.close()
        else:
            monkeypatch.setattr(
                servermod, "_connector_session_still_paired", lambda _ws: False)
        _until(lambda: blemod.bledevices.stops, "the trainer's stop")
        assert time.monotonic() - began < 1
        _until(lambda: not pc.state.riding, "the release")
    _until(lambda: start in _stored(rig), "the whole ride")
    assert missed <= set(_stored(rig)[start])


def test_the_trainer_can_be_commanded_while_missed_seconds_are_awaited(rig):
    pc = rig.pc
    asked = threading.Event()

    async def catchup(since=0):
        asked.set()
        await asyncio.sleep(WAIT)

    pc.connector._handlers["ble.catchup"] = catchup
    pc.dial()
    with _page(rig) as ws:
        _running(ws)
        _offline_for(rig, ws)
        pc.dial()
        assert asked.wait(WAIT)
        ws.send_json({"action": "set_erg", "enabled": False})
        _until(lambda: blemod.bledevices.stops, "ERG going off")
        ws.send_json({"action": "stop"})
        _until(lambda: not pc.state.riding, "the release")


def test_a_ride_without_the_radio_ends_without_touching_the_next(
    rig, monkeypatch
):
    """Nor does it take the next one's seconds for its own."""
    pc = rig.pc
    real, asked = pc.connector._handlers["ble.catchup"], []

    async def catchup(since=0):
        asked.append(since)
        return await real(since=since)

    pc.connector._handlers["ble.catchup"] = catchup
    pc.dial()
    with _page(rig) as first:
        _running(first)
        start = pc.state.ride["started_at"]
        with _page(rig) as second:
            _running(second)
            stops = blemod.bledevices.stops
            monkeypatch.setattr(servermod, "RIDE_POLL_INTERVAL_S", 1.0)
            time.sleep(0.2)  # now both are in that wait
            pc.cut()
            pc.dial()
            first.send_json({"action": "stop"})
            first.send_json({"action": "stop"})
            _receive_until(
                first, lambda m: m.get("status") == "finished", "its end")
            assert blemod.bledevices.stops == stops and pc.state.riding
            assert len(asked) <= 1  # by the one that goes on
            _stop(second)
    _until(lambda: start in _stored(rig), "the first ride")
    power = _stored(rig)[start]
    assert power == list(range(1, len(power) + 1))


@pytest.mark.parametrize("older_connector", [False, True])
def test_a_ride_the_connector_ended_itself_is_stored_whole(
    rig, monkeypatch, older_connector
):
    """What it sends then need not be all there is: it may have restarted."""
    pc = rig.pc
    pc.older = older_connector
    pc.dial()
    with _page(rig) as ws:
        _running(ws)
        start = pc.state.ride["started_at"]
        monkeypatch.setattr(servermod, "RIDE_POLL_INTERVAL_S", 1.0)
        time.sleep(0.2)  # now it is in that wait
        pc.cut()
        count = pc.state.buffer.count
        _until(lambda: pc.state.buffer.count > count + 5, "offline samples")
        rig.http.held = threading.Event()
        pc.kill()
        pc.dial()
        _stop(ws)
        rig.http.held.set()
    _until(lambda: start in _stored(rig), "the whole ride")
    pc.settled()
    copies = _copies(rig)
    assert len(copies) == 1 + older_connector
    assert [counts for _at, _power, counts in copies] == [True, False][:len(copies)]
    assert copies[0][0] == start
    assert set(range(count + 1, count + 5)) <= set(copies[0][1])


@pytest.mark.parametrize("end", ["link down", "after the next ride"])
def test_a_ride_the_connector_had_no_room_for_keeps_the_longer_copy(
    rig, monkeypatch, end
):
    monkeypatch.setattr(clientmod, "CLAIM_TIMEOUT_S", 0.05)
    pc = rig.pc
    pc.dial()
    with contextlib.ExitStack() as stack, _page(rig) as ws:
        _running(ws)
        start = pc.state.ride["started_at"]
        pc.state.buffer.append = lambda **_sample: None
        kept = pc.state.buffer.count
        _receive_until(
            ws, lambda m: m.get("elapsed", 0) >= kept + 30, "a longer ride")
        if end == "link down":
            pc.cut()
            _offline(ws)
            _stop(ws)
            pc.dial()
        else:
            second = stack.enter_context(_page(rig))
            _running(second)
            _stop(second)
            _until(lambda: start in _stored(rig), "the connector's copy")
            _stop(ws)
    pc.settled()
    pc.cut()
    pc.dial()
    _until(lambda: start in [copy[0] for copy in _copies(rig)], "its copy")
    pc.settled()
    copies = _copies(rig)
    short = next(copy for copy in copies if copy[0] == start)
    longer = [copy for copy in copies if len(copy[1]) >= kept + 30]
    assert len(longer) == 1 and longer[0][2] and not short[2]


@pytest.mark.parametrize("whole_first", [True, False])
@pytest.mark.parametrize("fit", ["none", "before", "after"])
def test_a_ride_stored_twice_counts_once(rig, whole_first, fit):
    """Also with Zwift's own recording of it, whenever that is imported."""
    def save(seconds, partial):
        return importer.save_ride_record(
            rig.uid, when, seconds, {"power": [200] * seconds}, "Endurance",
            200.0, None, when.isoformat(), partial=partial)[0]

    def zwift():
        record = importer._build_record(
            {"start_time": when.isoformat(), "duration_s": 1010,
             "streams": {"power": [200] * 1010}}, "zwift.fit", 200.0)
        row = db.insert_activity(rig.uid, record)
        importer.link_duplicate_activity(rig.uid, row)

    when = importer.parse_naive(EARLIER)
    if fit == "before":
        zwift()
    for partial in (False, True) if whole_first else (True, False):
        assert save(950 if partial else 1000, partial) is not None
        assert save(950 if partial else 1000, partial) is None  # once each
    if fit == "after":
        zwift()
    counted = [len(power) for _at, power, counts in _copies(rig) if counts]
    assert counted == [1000 if fit == "none" else 1010]
    assert len(_copies(rig)) == (2 if fit == "none" else 3)


@pytest.mark.parametrize("named", [EARLIER, "2020-01-01T00:00:00", ""])
def test_a_release_deletes_no_ride_but_the_one_it_names(rig, named):
    pc = rig.pc
    _leave_rides(rig, 1)  # its name is EARLIER
    pc.call("ble.connect", started_at=LATER, name="Later", ftp=200.0)
    _until(lambda: pc.state.buffer.count, "a sample")
    pc.call("ble.release", discard_buffer=True, ride=named)
    left = {ride.started_at for ride in pc.state.store.rides()}
    assert LATER in left and (EARLIER in left) == (named != EARLIER)


# ---------------------------------------------------------- when it may upload
def test_nothing_is_uploaded_while_the_radio_is_in_use(rig):
    pc = rig.pc
    pc.ride_offline()
    connecting, go = threading.Event(), asyncio.Event()
    real = blemod.bledevices.connect_sensors

    async def slow(**kwargs):
        connecting.set()
        await go.wait()
        return await real(**kwargs)

    blemod.bledevices.connect_sensors = slow
    connect = asyncio.run_coroutine_threadsafe(
        pc.connector._handlers["ble.connect"](started_at=LATER, ftp=200.0),
        pc.loop)
    assert connecting.wait(WAIT)
    pc.run(pc.connector._flush_buffered_ride())
    assert rig.http.seen == []
    pc.loop.call_soon_threadsafe(go.set)
    connect.result(WAIT)


def test_a_new_pairing_does_not_get_the_old_ones_uploads(rig):
    """The address and the token are changed one after the other."""
    pc = rig.pc
    pc.ride_offline()
    pc.ride_offline(LATER)
    rig.http.held = threading.Event()
    pc.dial()
    _until(lambda: rig.http.seen == [EARLIER], "the upload")
    pc.connector.token = "another"
    rig.http.held.set()
    pc.settled()
    assert rig.http.seen == [EARLIER] and len(_waiting()) == 1


def test_a_ride_that_ended_by_itself_is_uploaded_when_the_claim_runs_out(
    rig, monkeypatch
):
    monkeypatch.setattr(clientmod, "CLAIM_TIMEOUT_S", 0)
    pc = rig.pc
    pc.ride_offline()
    pc.run(pc.connector._abandon_unclaimed_ride())
    _until(lambda: set(_stored(rig)) == {EARLIER}, "the ride")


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


def _leave_rides(rig, count):
    """Straight to the folder: riding them would upload some on the way."""
    for number in range(count):
        ride = rig.pc.state.store.new_ride()
        ride.start(f"2026-09-01T10:{number:02}:00", "Earlier", 200.0, None)
        ride.append(number + 1, 90.0, 140)
        ride.finish()


_REFUSAL = b'{"error": "ride is too long"}'


@pytest.mark.parametrize("status", [400, 413])
def test_a_ride_the_server_rejects_is_kept_out_of_the_way(rig, status):
    rig.pc.ride_offline()
    rig.pc.ride_offline(LATER)
    rig.http.answers = [(status, _REFUSAL)]
    rig.pc.dial()
    _until(lambda: LATER in _stored(rig), "the later ride")
    rig.pc.settled()
    assert set(_stored(rig)) == {LATER} and _waiting() == []
    [kept] = _rejected()
    with open(kept) as handle:
        assert json.loads(handle.readline())["started_at"] == EARLIER
    assert f"HTTP {status}" in rig.pc.connector.status.notice
    rig.pc.cut()
    rig.pc.dial()
    rig.pc.settled()
    assert rig.http.seen == [EARLIER, LATER]


@pytest.mark.parametrize("answer", [
    413, (413, b'{"errors": ["too large"]}'), (400, b"[]"), 422], ids=str)
def test_what_a_proxy_says_rejects_no_ride(rig, answer):
    rides = 12
    _leave_rides(rig, rides)
    rig.http.answers = [answer] * rides
    rig.pc.dial()
    _until(lambda: len(rig.http.seen) == rides, "every try")
    rig.pc.settled()
    assert len(_waiting()) == rides and _rejected() == []
    rig.pc.cut()
    rig.pc.dial()
    _until(lambda: len(_stored(rig)) == rides, "every ride")


def test_rejected_rides_are_never_deleted_but_take_up_room(rig, monkeypatch):
    rides = 12
    monkeypatch.setattr(buffermod, "MAX_RIDES", rides)
    _leave_rides(rig, rides)
    rig.http.answers = [(400, _REFUSAL)] * rides
    rig.pc.dial()
    _until(lambda: len(rig.http.seen) == rides, "every try")
    rig.pc.settled()
    assert len(_rejected()) == rides and _waiting() == []
    assert not rig.pc.state.store.has_room()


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
    later = LATER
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


def test_a_file_left_empty_by_a_kill_is_deleted_once_it_is_old(rig):
    os.makedirs(_folder(), exist_ok=True)
    for name, age in {"ride-old.jsonl": 3600, "ride-new.jsonl": 0}.items():
        path = os.path.join(_folder(), name)
        open(path, "w").close()
        os.utime(path, (time.time() - age,) * 2)
    rig.pc.dial()
    rig.pc.settled()
    # The new one may be a ride another process is about to begin.
    assert [os.path.basename(path) for path in _waiting()] == ["ride-new.jsonl"]
    assert rig.http.seen == []


@pytest.mark.skipif(os.name == "nt", reason="NTFS has locks")
def test_without_file_locks_a_ride_still_growing_is_left_alone(
    rig, monkeypatch
):
    def unsupported(_fd, _how):
        raise OSError(errno.ENOTSUP, "no locks here")

    monkeypatch.setattr(buffermod.fcntl, "flock", unsupported)
    child = _other_process("server driving", EARLIER)
    [other] = _waiting()
    try:
        rig.pc.ride_offline(LATER)  # its own it knows all about
        rig.pc.dial()
        _until(lambda: set(_stored(rig)) == {LATER}, "its own ride")
        rig.pc.settled()
        assert rig.http.seen == [LATER] and _waiting() == [other]
    finally:
        _kill(child)
    os.utime(other, (time.time() - 3600,) * 2)
    rig.pc.cut()
    rig.pc.dial()
    _until(lambda: set(_stored(rig)) == {EARLIER, LATER}, "the other ride")


@pytest.mark.parametrize("older_server", [False, True])
def test_a_saved_ride_that_cannot_be_deleted_is_not_uploaded(
    rig, monkeypatch, older_server
):
    """Windows deletes no file that somebody, a virus scanner say, has open."""
    if older_server:
        _older_server(rig, monkeypatch)

    def busy(path, *args, **kwargs):
        raise PermissionError(errno.EACCES, "in use", path)

    rig.pc.dial()
    with monkeypatch.context() as patch:
        patch.setattr(buffermod.os, "unlink", busy)
        with _page(rig) as ws:
            _running(ws)
            _stop(ws)
        rig.pc.settled()
        assert len(_waiting()) == 1
    rig.pc.cut()
    rig.pc.dial()
    rig.pc.settled()
    assert len(_stored(rig)) == 1
    assert rig.http.seen == [] and _waiting() == []


@pytest.mark.skipif(os.name == "nt", reason="the folder's ACL covers the files")
def test_a_ride_is_readable_by_its_rider_only(rig):
    rig.pc.ride_offline()
    [path] = _waiting()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(_folder()).st_mode) == 0o700
