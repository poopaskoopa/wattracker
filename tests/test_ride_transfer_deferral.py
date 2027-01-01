"""An activity transfer must never cost a ride in progress its samples.

The connector has one socket, and its sampler waits for each reading to be sent
before it takes the next one. A slow file on that socket therefore stops the
recording for as long as it takes.

The transport is the real /connector/ws and /ride/ws routes, or the real
RpcPeer over an in-memory link. The radio, the rider and the clock are
simulated: nothing here has run against a physical trainer.
"""
from __future__ import annotations

import asyncio
import heapq
import json
import os
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from wattracker import (  # noqa: E402
    connectorauth, connectorhub, db, rpc, transfergate,
)
from wattracker import server as servermod  # noqa: E402
from wattracker.backend import remote_ble  # noqa: E402
from wattracker.ingest import importer  # noqa: E402
from wattracker.server import create_app  # noqa: E402
from wattracker_connector import ble_handlers as blemod  # noqa: E402
from wattracker_connector import client as clientmod  # noqa: E402
from wattracker_connector.ble_handlers import BleState, build_ble_handlers  # noqa: E402
from wattracker_connector.buffer import RideStore  # noqa: E402
from wattracker_connector.handlers import ConnectorConfig, build_handlers  # noqa: E402

from conftest import _drain_until_close, _receive_until  # noqa: E402
from conftest_connector import FakeRadio, attach_connector  # noqa: E402
from test_fast_rescan import _fake_parsed  # noqa: E402

WAIT = 20.0


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("WATTRACKER_MODE", "server")
    monkeypatch.setattr(servermod, "RIDE_POLL_INTERVAL_S", 0.01)
    connectorhub.reset()
    with TestClient(create_app()) as c:
        yield c
    connectorhub.reset()


@pytest.fixture(autouse=True)
def _parsed_by_name(monkeypatch):
    """Files are found by content on the server, so the content names the day."""
    monkeypatch.setattr(importer, "parse_fit", lambda path: _fake_parsed(
        start_time=f"2026-06-{open(path).read()}T10:00:00"))


def _until(condition, what):
    deadline = time.monotonic() + WAIT
    while not condition():
        assert time.monotonic() < deadline, f"never saw {what}"
        time.sleep(0.005)


class Rider:
    """One account, its Zwift folder, and the connector that serves it."""

    def __init__(self, client, home_dir, name="rider"):
        self.client = client
        self.home = Path(home_dir) / name
        (self.home / "Activities").mkdir(parents=True)
        (self.home / "Workouts").mkdir()
        client.post("/register",
                    data={"username": name, "password": "password123"})
        self.uid = db.get_user_by_username(name)["id"]
        self.calls = []
        self.before_read = lambda name: None
        self.threads = []
        self.over = threading.Event()

    def add_file(self, day):
        (self.home / "Activities" / f"ride{day}.fit").write_text(f"{day:02d}")

    def connector(self, says=None, radio=True):
        attached, _config = attach_connector(
            self.client, self.uid, self.home,
            radio=FakeRadio() if radio else None)
        if says is not None:
            attached.headers[rpc.RECORDING_HEADER] = says
        for method in ("activities.list", "activities.read"):
            attached._handlers[method] = self._watched(
                method, attached._handlers[method])
        return attached

    def _watched(self, method, handler):
        async def run(**params):
            self.calls.append(method)
            if method == "activities.read":
                await asyncio.to_thread(
                    self.before_read, os.path.basename(params["path"]))
            return await handler(**params)
        return run

    @property
    def reads(self):
        return self.calls.count("activities.read")

    def imported(self):
        return sorted(a["filename"] for a in db.list_activities(self.uid)
                      if a["filename"].endswith(".fit"))

    def status(self):
        return servermod._scan_status_snapshot(self.uid) or {}

    def scan(self):
        assert servermod._start_user_scan(self.uid, None) is not None
        return self.scanned()

    def scanned(self):
        _until(lambda: self.status() and not self.status()["running"],
               "the scan finish")
        return self.status()


@contextmanager
def riding(client):
    with client.websocket_connect("/ride/ws?type=endurance&minutes=30") as ws:
        _receive_until(ws, lambda m: m.get("status") == "connected",
                       "a 'connected' frame")
        yield ws


def stop(ws):
    ws.send_json({"action": "stop"})
    _drain_until_close(ws)


@pytest.fixture()
def rider(client, home_dir):
    rider = Rider(client, home_dir)
    yield rider
    rider.over.set()
    for thread in rider.threads:
        thread.join(WAIT)


# ----------------------------------------------------- 1. the three ways in
def test_no_scan_reads_a_file_while_the_connector_records(client, rider):
    rider.add_file(1)
    with rider.connector() as connector, riding(client) as ws:
        assert client.post("/activities/rescan").status_code == 202
        status = rider.scanned()
        assert (status["deferred"], status["error"]) == (True, None)
        assert "when the ride ends" in status["notice"]
        assert client.get("/api/scan/status").json() == status

        connector.send_event("activities.changed")
        connector.send_event("activities.changed")
        totals = servermod.run_daily_maintenance()
        assert (totals["deferred"], totals["unreachable"]) == (1, 0)
        assert rider.status() == status, "something scanned during the ride"

        assert rider.calls == []
        assert db.seen_files(rider.uid) == {}
        assert not importer._stalled_files.get(rider.uid)
        assert not importer._scan_cursors.get(rider.uid)

        # 5. All of that is one scan once the ride is over, and one import.
        stop(ws)
        _until(rider.imported, "the deferred import")
        rider.scanned()
        assert rider.calls == ["activities.list", "activities.read"]
        assert rider.imported() == ["ride1.fit"]
        assert rider.status()["deferred"] is False
        with riding(client) as ws:
            stop(ws)
        rider.scanned()
        assert len(rider.calls) == 2, "the next ride's end ran it again"


@pytest.mark.parametrize("ask", ["watcher", "sweep"])
def test_unattended_scans_deferred_by_a_ride_run_after_it(client, rider, ask):
    rider.add_file(1)
    with rider.connector() as connector, riding(client) as ws:
        if ask == "watcher":
            connector.send_event("activities.changed")
            _until(lambda: transfergate._states[rider.uid].owed, "the request")
        else:
            servermod.run_daily_maintenance()
        assert rider.calls == [] and rider.status() == {}
        stop(ws)
        _until(rider.imported, "the deferred import")
        rider.scanned()
    assert rider.reads == 1


def test_a_deferred_sweep_does_not_clear_an_earlier_failure(client, rider):
    earlier = {"running": False, "error": "it stopped", "incomplete": True}
    with rider.connector(), riding(client) as ws:
        servermod._scan_status[rider.uid] = dict(earlier)
        servermod.run_daily_maintenance()
        assert rider.status() == earlier
        stop(ws)
        rider.scanned()


def test_a_ride_with_nothing_deferred_starts_no_scan(client, rider):
    with rider.connector(), riding(client) as ws:
        stop(ws)
        assert rider.calls == [] and rider.status() == {}


def test_the_setup_wizard_does_not_list_the_folder_during_a_ride(client, rider):
    folder = str(rider.home / "Activities")
    with rider.connector(), riding(client) as ws:
        answer = client.post("/setup/check-directory",
                             data={"activities_dir": folder})
        assert answer.status_code == 409
        assert "Scan deferred" in answer.json()["error"]
        assert rider.calls == []
        stop(ws)
    assert db.get_user_settings(rider.uid)["activities_dir"] == folder


# ------------------------------------------------- 2. half way through a scan
def test_a_ride_starting_between_two_files_defers_the_second(
    client, rider, monkeypatch
):
    rider.add_file(1)
    rider.add_file(2)
    parsed, started, evaluated = (
        threading.Event(), threading.Event(), [])
    good = importer.parse_fit

    def parse(path):
        # Off the wire, being imported: the ride may start here.
        result = good(path)
        if not parsed.is_set():
            parsed.set()
            assert started.wait(WAIT)
        return result

    monkeypatch.setattr(importer, "parse_fit", parse)
    real = importer.evaluate_ftp
    monkeypatch.setattr(importer, "evaluate_ftp",
                        lambda u, *a, **k: evaluated.append(u) or real(u, *a, **k))
    with rider.connector():
        servermod._start_user_scan(rider.uid, None)
        assert parsed.wait(WAIT)
        with riding(client) as ws:
            started.set()
            status = rider.scanned()
            assert (status["imported"], status["deferred"]) == (1, True)
            assert (status["incomplete"], status["unread"]) == (False, 0)
            assert rider.imported() == ["ride1.fit"]
            assert evaluated == [rider.uid], "the import missed its follow-up"
            assert [os.path.basename(p) for p in db.seen_files(rider.uid)] == [
                "ride1.fit"]
            assert not importer._stalled_files[rider.uid]
            assert not importer._scan_cursors.get(rider.uid)
            assert rider.reads == 1
            stop(ws)
        _until(lambda: len(rider.imported()) == 2, "the second import")
        rider.scanned()
    assert rider.reads == 2


# ------------------------------------------- 3. a transfer already on the wire
def _start_ride_during_a_read(client, rider, results):
    """Start a ride in a thread, while a scan's read is on the wire."""
    # Joined by the ``rider`` fixture: a socket still open as the client goes away
    # hangs the client, which would turn a failing test into a stuck run.
    def run():
        with client.websocket_connect(
            "/ride/ws?type=endurance&minutes=30"
        ) as ws:
            waiting = _receive_until(
                ws, lambda m: m["status"] != "workout", "an answer")
            results.append(waiting["status"])
            results.append(_receive_until(
                ws, lambda m: m["status"] in ("connected", "error"),
                "the ride to start or fail"))
            if results[-1]["status"] == "connected":
                stop(ws)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    rider.threads.append(thread)
    return thread


def test_a_ride_waits_for_a_transfer_that_finishes_in_time(client, rider):
    rider.add_file(1)
    rider.add_file(2)
    reading, finish = threading.Barrier(2), threading.Barrier(2)
    order, results = [], []

    def block(name):
        if not order:
            reading.wait(WAIT)
            finish.wait(WAIT)
        order.append(name)

    rider.before_read = block
    attached = rider.connector()
    with attached as connector:
        connect = connector._handlers["ble.connect"]

        async def ble_connect(**params):
            order.append("ride")
            return await connect(**params)

        connector._handlers["ble.connect"] = ble_connect
        servermod._start_user_scan(rider.uid, None)
        reading.wait(WAIT)
        thread = _start_ride_during_a_read(client, rider, results)
        _until(lambda: results, "the ride wait")
        assert results == ["waiting"] and order == []
        finish.wait(WAIT)
        thread.join(WAIT)
        assert results[1]["status"] == "connected"
        assert order[:2] == ["ride1.fit", "ride"], "a transfer beat the ride"
        _until(lambda: len(rider.imported()) == 2, "the second import")
        rider.scanned()
    assert rider.reads == 2


@pytest.mark.parametrize("answered_late", [False, True])
def test_a_hung_transfer_is_cut_off_for_the_ride(
    client, rider, monkeypatch, answered_late
):
    """Also when the scan gave up on it: the connector is still sending it."""
    monkeypatch.setattr(transfergate, "TRANSFER_GRACE_S", 0.1)
    monkeypatch.setattr(transfergate, "REDIAL_WAIT_S", 5.0)
    if answered_late:
        from wattracker.backend import remote
        monkeypatch.setattr(remote, "_READ_TIMEOUT_S", 0.05)
    rider.add_file(1)
    reading, finish = threading.Barrier(2), threading.Event()
    results = []

    def hang(name):
        reading.wait(WAIT)
        finish.wait(WAIT)

    rider.before_read = hang
    try:
        with rider.connector():
            servermod._start_user_scan(rider.uid, None)
            reading.wait(WAIT)
            if answered_late:
                assert rider.scanned()["unread"] == 1
            thread = _start_ride_during_a_read(client, rider, results)
            _until(lambda: not connectorhub.is_attached(rider.uid),
                   "the hung connection dropped")
            if not answered_late:
                status = rider.scanned()
                assert (status["deferred"], status["incomplete"]) == (True, False)
                assert not importer._stalled_files.get(rider.uid)
                assert not importer._scan_cursors.get(rider.uid)
            assert db.seen_files(rider.uid) == {}
            rider.before_read = lambda name: None
            with rider.connector():
                thread.join(WAIT)
                assert results[0] == "waiting"
                assert results[1]["status"] == "connected"
                if not answered_late:
                    _until(rider.imported, "the deferred import")
                    rider.scanned()
                    assert rider.reads == 2
    finally:
        finish.set()


@pytest.mark.parametrize("ending", ["answer", "close", "just too late"])
def test_a_call_that_timed_out_reports_when_it_is_really_over(
    monkeypatch, ending
):
    """What keeps a file the scan gave up on counted as on the wire, and what
    stops counting it: otherwise every later ride would wait for it."""
    class Silent:
        async def send_text(self, text):
            pass

    async def scenario():
        peer, over = rpc.RpcPeer(Silent()), []

        async def late_by_a_moment(future, timeout):
            future.cancel()
            peer.resolve({"id": 1, "result": {}})
            raise asyncio.TimeoutError

        if ending == "just too late":
            monkeypatch.setattr(rpc.asyncio, "wait_for", late_by_a_moment)
        with pytest.raises(rpc.ConnectorTimeout):
            await peer.call("activities.read", timeout=0.01,
                            on_late=over.append)
        answer = {"id": 1, "result": {}}
        assert over == ([answer] if ending == "just too late" else [])
        if ending == "answer":
            peer.resolve(answer)
        peer.abandon()
        peer.resolve(answer)
        assert over == [None if ending == "close" else answer]

    asyncio.run(scenario())


@pytest.mark.parametrize("ending", ["answer", "same moment", "close"])
def test_a_call_that_did_not_time_out_has_nothing_to_report_later(
    monkeypatch, ending
):
    async def scenario():
        class Socket:
            async def send_text(self, text):
                if ending == "close":
                    peer.abandon()
                elif ending == "answer":
                    peer.resolve({"id": 1, "result": 7})

        async def as_it_comes(future, timeout):
            peer.resolve({"id": 1, "result": 7})
            raise asyncio.TimeoutError

        peer, over = rpc.RpcPeer(Socket()), []
        if ending == "same moment":
            monkeypatch.setattr(rpc.asyncio, "wait_for", as_it_comes)
        call = peer.call("ble.connect", timeout=1.0, on_late=over.append)
        if ending == "close":
            with pytest.raises(rpc.ConnectorUnavailable) as raised:
                await call
            assert not isinstance(raised.value, rpc.ConnectorTimeout)
        else:
            assert await call == 7
        peer.resolve({"id": 1, "result": 7})
        peer.abandon()
        assert over == [] and not peer._late

    asyncio.run(scenario())


def test_a_connector_that_does_not_come_back_does_not_hold_the_ride_forever(
    client, rider, monkeypatch
):
    monkeypatch.setattr(transfergate, "TRANSFER_GRACE_S", 0.05)
    monkeypatch.setattr(transfergate, "REDIAL_WAIT_S", 0.05)
    rider.add_file(1)
    reading, finish = threading.Barrier(2), threading.Event()
    results = []

    def hang(name):
        reading.wait(WAIT)
        finish.wait(WAIT)

    rider.before_read = hang
    try:
        with rider.connector():
            servermod._start_user_scan(rider.uid, None)
            reading.wait(WAIT)
            _start_ride_during_a_read(client, rider, results).join(WAIT)
            assert "Try again" in results[1]["error"]
            assert not transfergate.is_recording(rider.uid)
            rider.scanned()
    finally:
        finish.set()


@contextmanager
def hung_read(rider):
    """A scan whose file is on the wire until the block ends."""
    rider.add_file(1)
    reading, finish = threading.Barrier(2), threading.Event()

    def hang(name):
        reading.wait(WAIT)
        finish.wait(WAIT)

    rider.before_read = hang
    try:
        with rider.connector() as connector:
            servermod._start_user_scan(rider.uid, None)
            reading.wait(WAIT)
            rider.before_read = lambda name: None
            yield connector, finish
    finally:
        finish.set()


def _is_waiting(message):
    return message["status"] == "waiting"


def test_closing_the_page_gives_up_the_wait_for_a_transfer(
    client, rider, monkeypatch
):
    monkeypatch.setattr(transfergate, "TRANSFER_GRACE_S", 5.0)
    monkeypatch.setattr(transfergate, "REDIAL_WAIT_S", 0.1)
    with hung_read(rider) as (connector, finish):
        asked = _watch_connects(connector)
        close = _open_page(client, rider)
        began = time.monotonic()
        close(left=0)
        assert time.monotonic() - began < 3.0
        assert not transfergate.is_recording(rider.uid)
        assert connectorhub.is_attached(rider.uid), "cut off for nobody"
        finish.set()
        _until(rider.imported, "the undisturbed import")
        rider.scanned()
        assert asked == []


def test_a_page_closed_before_its_turn_never_touches_the_radio(client, rider):
    connecting, connected = threading.Event(), threading.Event()
    with rider.connector() as connector:
        def hold_first(names):
            if not names:
                connecting.set()
                assert connected.wait(WAIT)

        asked = _watch_connects(connector, hold_first)
        close_first = _open_page(client, rider)
        assert connecting.wait(WAIT)
        close_second = _open_page(client, rider)
        time.sleep(0.2)
        close_second(left=1)
        connected.set()
        close_first(left=0)
        assert len(asked) == 1


def test_a_page_that_closes_just_as_its_wait_ends_does_not_connect(
    client, rider, monkeypatch
):
    """The wait and the closing can come in the same turn of the event loop."""
    async def no_help(self, work):
        return await work

    monkeypatch.setattr(servermod._RidePage, "unless_over", no_help)
    with hung_read(rider) as (connector, finish):
        asked = _watch_connects(connector)
        close = _open_page(client, rider)
        close()
        time.sleep(0.2)
        finish.set()
        _until(lambda: _rides(rider) == 0, "the closed page's ride end")
        _until(rider.imported, "the import")
        rider.scanned()
        assert asked == []


def _watch_connects(connector, before=lambda names: None):
    """The rides the connector was asked to connect, as they get there."""
    real, names = connector._handlers["ble.connect"], []

    async def connect(**params):
        await asyncio.to_thread(before, names)
        names.append(params["started_at"])
        return await real(**params)

    connector._handlers["ble.connect"] = connect
    return names


def test_what_the_page_sends_while_it_waits_is_kept(client, rider):
    with hung_read(rider) as (_connector, finish):
        with client.websocket_connect("/ride/ws?type=endurance&minutes=30") as ws:
            _receive_until(ws, _is_waiting, "the wait")
            ws.send_json({"action": "hello"})
            finish.set()
            _receive_until(ws, lambda m: m["status"] == "connected", "the ride")
            _receive_until(ws, lambda m: m.get("error") == "Unknown ride action.",
                           "an answer to it")
            stop(ws)


def _rides(rider):
    return len(transfergate._states[rider.uid].holds)


def _open_page(client, rider):
    """A ride page in a thread, and what closes it as a browser would.

    ``close`` returns once the server has only ``left`` rides. Until then the
    test client must not leave its block: that cancels the server's side, which
    no browser can do, and would hide what the server does by itself.
    """
    sockets, before = [], _rides(rider) if transfergate._states else 0

    def run():
        with client.websocket_connect("/ride/ws?type=endurance&minutes=30") as ws:
            sockets.append(ws)
            rider.over.wait()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    rider.threads.append(thread)
    _until(lambda: sockets and _rides(rider) == before + 1, "the page's ride")

    def close(left=None):
        sockets[0].close()
        if left is not None:
            _until(lambda: _rides(rider) == left, "the closed page's ride end")

    return close


def test_a_page_closed_while_connecting_does_not_end_the_next_ride(client, rider):
    attached = rider.connector()
    connecting, connected = threading.Event(), threading.Event()
    with attached as connector:
        def hold_first(names):
            if not names:
                connecting.set()
                assert connected.wait(WAIT)

        names = _watch_connects(connector, hold_first)
        close = _open_page(client, rider)
        assert connecting.wait(WAIT)
        close()
        with client.websocket_connect("/ride/ws?type=endurance&minutes=30") as ws:
            time.sleep(0.2)  # both are now after the one radio
            connected.set()
            _receive_until(ws, lambda m: m["status"] == "connected", "the ride")
            _until(lambda: _rides(rider) == 1, "the closed page's ride end")
            state = attached._ble_state
            assert state.riding and state.ride["started_at"] == names[1]
            count = state.buffer.count
            _until(lambda: state.buffer.count > count, "another sample")
            stop(ws)
        assert len(names) == 2 and not state.riding
        assert not transfergate.is_recording(rider.uid)


def test_a_page_closed_while_connecting_lets_go_again(client, rider):
    attached = rider.connector()
    connecting, connected = threading.Event(), threading.Event()
    with attached as connector:
        def held(names):
            connecting.set()
            assert connected.wait(WAIT)

        asked = _watch_connects(connector, held)
        close = _open_page(client, rider)
        assert connecting.wait(WAIT)
        close()
        connected.set()
        _until(lambda: _rides(rider) == 0, "the closed page's ride end")
        assert len(asked) == 1 and not attached._ble_state.riding
        assert not transfergate.is_recording(rider.uid)


def test_a_ride_another_has_taken_over_does_not_end_it(client, rider):
    """The page reloaded with its old ride not yet over."""
    attached = rider.connector()
    with attached:
        close = _open_page(client, rider)
        state = attached._ble_state
        _until(lambda: state.riding, "the first ride")
        old = state.ride
        with riding(client) as ws:
            close(left=1)
            assert state.riding and state.ride != old
            assert state.buffer.recording
            assert connectorhub.get(rider.uid).ble_sink is not None
            stop(ws)
        assert not state.riding


def test_a_ride_that_failed_to_connect_does_not_take_the_radio():
    async def scenario():
        first, second = transfergate.RideHold(), transfergate.RideHold()
        await first.acquire(1)
        await second.acquire(1)
        async with first.radio():
            with first.connecting():
                pass
        with pytest.raises(OSError):
            async with second.radio():
                with second.connecting():
                    raise OSError("no adapter")
        assert (first.has_radio, second.has_radio) == (True, False)
        with second.connecting():
            pass
        assert (first.has_radio, second.has_radio) == (False, True)
        second.release()
        assert not first.has_radio

    asyncio.run(scenario())


def test_a_ride_does_not_queue_for_the_radio_forever(monkeypatch):
    monkeypatch.setattr(transfergate, "RADIO_WAIT_S", 0.02)
    hung_up = []
    monkeypatch.setattr(connectorhub, "get", lambda uid: SimpleNamespace(
        close=lambda *a, **k: hung_up.append(uid)))

    async def scenario():
        first, second = transfergate.RideHold(), transfergate.RideHold()
        await first.acquire(1)
        await second.acquire(1)
        async with first.radio():
            with first.connecting():
                with pytest.raises(RuntimeError, match="Try again"):
                    async with second.radio(lambda turn: turn):
                        pass
        assert hung_up == [], "it cut off a ride that was connecting"

    asyncio.run(scenario())


def test_every_ride_waits_for_a_connector_that_was_cut_off(
    client, rider, monkeypatch
):
    monkeypatch.setattr(transfergate, "TRANSFER_GRACE_S", 0.1)
    monkeypatch.setattr(transfergate, "REDIAL_WAIT_S", 5.0)
    with hung_read(rider):
        first, second = [], []
        _start_ride_during_a_read(client, rider, first)
        _until(lambda: not connectorhub.is_attached(rider.uid), "the cut-off")
        _start_ride_during_a_read(client, rider, second)
        _until(lambda: second, "the second ride's first answer")
        assert second == ["waiting"]
        with rider.connector():
            for thread in rider.threads:
                thread.join(WAIT)
            assert [r[1]["status"] for r in (first, second)] == ["connected"] * 2
            _until(rider.imported, "the deferred import")
            rider.scanned()


def test_a_cut_off_connector_that_stays_away_is_soon_just_absent(
    client, rider, monkeypatch
):
    monkeypatch.setattr(transfergate, "TRANSFER_GRACE_S", 0.05)
    monkeypatch.setattr(transfergate, "REDIAL_WAIT_S", 1.0)

    def start():
        with client.websocket_connect("/ride/ws?type=endurance&minutes=30") as ws:
            return [m for m in _drain_until_close(ws) if m["status"] != "workout"]

    assert [m["status"] for m in start()] == ["unavailable"], "never attached"
    with hung_read(rider):
        first, second = [], []
        _start_ride_during_a_read(client, rider, first)
        _until(lambda: not connectorhub.is_attached(rider.uid), "the cut-off")
        _start_ride_during_a_read(client, rider, second)
        for thread in rider.threads:
            thread.join(WAIT)
        assert all("Try again" in r[1]["error"] for r in (first, second))
        answer, = start()
        assert "No connector is attached" in answer["reason"]


# ------------------------------------ a connect answered after we gave up on it
@contextmanager
def late_connect(client, rider, monkeypatch, connects=lambda: None):
    """A ride given up on while the connector, unanswered, really connects.

    Gives the connector and what lets its first answer out.
    """
    monkeypatch.setattr(remote_ble, "_CONNECT_TIMEOUT_S", 0.05)
    monkeypatch.setattr(transfergate, "UNCONFIRMED_MAX_S", 0.1)
    rider.add_file(1)
    answer, attached = threading.Event(), rider.connector()
    with attached as connector:
        real, released = connector._handlers["ble.connect"], []
        release = connector._handlers["ble.release"]

        async def connect(**params):
            connects()
            result = await real(**params)
            await asyncio.to_thread(answer.wait, WAIT)
            return result

        async def note_release(**params):
            released.append(params)
            return await release(**params)

        connector._handlers.update(
            {"ble.connect": connect, "ble.release": note_release})
        connector.ble, connector.released = attached, released
        try:
            with client.websocket_connect(
                "/ride/ws?type=endurance&minutes=30"
            ) as ws:
                assert "error" in [m["status"] for m in _drain_until_close(ws)]
            _until(lambda: _rides(rider) == 0, "the failed ride's end")
            monkeypatch.setattr(remote_ble, "_CONNECT_TIMEOUT_S", WAIT)
            yield connector, answer
        finally:
            answer.set()


def test_a_connection_made_too_late_is_ended_before_any_transfer(
    client, rider, monkeypatch
):
    with late_connect(client, rider, monkeypatch) as (connector, answer):
        state = connector.ble._ble_state
        assert rider.scan()["deferred"] is True
        time.sleep(0.4)  # several times as long as it is ever left alone
        assert state.riding and state.claimed
        assert transfergate.is_recording(rider.uid) and rider.reads == 0

        still_riding = []
        rider.before_read = lambda name: still_riding.append(state.riding)
        answer.set()
        _until(rider.imported, "the deferred import")
        rider.scanned()
        assert still_riding == [False]
        assert state.sampler is None and not os.path.exists(state.buffer.path)
        assert connector.released == [{"discard_buffer": True}]
        assert not transfergate.is_recording(rider.uid)


def test_a_connection_made_too_late_does_not_end_the_next_ride(
    client, rider, monkeypatch
):
    with late_connect(client, rider, monkeypatch) as (connector, answer):
        state = connector.ble._ble_state
        first = state.ride
        with client.websocket_connect("/ride/ws?type=endurance&minutes=30") as ws:
            _until(lambda: _rides(rider) == 1, "the next ride")
            time.sleep(0.2)
            assert state.ride == first, "two connects were under way at once"
            answer.set()
            _receive_until(ws, lambda m: m["status"] == "connected", "the ride")
            second = state.ride
            assert second and second != first
            count = state.buffer.count
            _until(lambda: state.buffer.count > count, "another sample")
            time.sleep(0.3)
            assert state.ride == second and state.buffer.recording
            assert rider.scan()["deferred"] is True and rider.reads == 0
            stop(ws)
        _until(rider.imported, "the deferred import")
        rider.scanned()
        assert not state.riding


def test_a_connection_that_fails_too_late_keeps_an_earlier_buffer(
    client, rider, monkeypatch
):
    def fail():
        # Late, but answered: nothing was connected, and nothing recorded over
        # the ride still waiting here to be uploaded.
        time.sleep(0.3)
        raise RuntimeError("no adapter")

    with late_connect(client, rider, monkeypatch, fail) as (connector, _answer):
        assert rider.scan()["deferred"] is True or rider.reads
        _until(rider.imported, "the deferred import")
        rider.scanned()
        assert connector.released == [{"discard_buffer": False}]


@pytest.mark.parametrize("says", ["0", None], ids=["says idle", "silent"])
def test_a_link_lost_while_connecting_leaves_a_recording_in_doubt(
    client, rider, monkeypatch, says
):
    monkeypatch.setattr(transfergate, "UNCONFIRMED_MAX_S", 0.3)
    rider.add_file(1)
    connecting, connected = threading.Event(), threading.Event()
    try:
        with rider.connector() as connector:
            def hold(names):
                connecting.set()
                connected.wait(WAIT)

            _watch_connects(connector, hold)
            _open_page(client, rider)
            assert connecting.wait(WAIT)
            connectorhub.get(rider.uid).close()
            _until(lambda: _rides(rider) == 0, "the failed ride's end")
            assert rider.scan()["deferred"] is True
            again, released = rider.connector(says), []
            with again as connector:
                release = connector._handlers["ble.release"]

                async def note_release(**params):
                    released.append(rider.reads)
                    return await release(**params)

                connector._handlers["ble.release"] = note_release
                _until(rider.imported, "the deferred import")
                rider.scanned()
                assert released == ([] if says else [0])
    finally:
        connected.set()


def test_samples_of_a_ride_nobody_here_runs_defer_transfers(
    client, rider, monkeypatch
):
    """An older connector, silent as it redials, riding on through a restart."""
    monkeypatch.setattr(transfergate, "UNCONFIRMED_MAX_S", 0.3)
    rider.add_file(1)
    with rider.connector() as connector:
        assert not transfergate.is_recording(rider.uid)
        connector.send_event("ble.sample", power=200, n=7)
        _until(lambda: transfergate.is_recording(rider.uid), "the doubt")
        assert rider.scan()["deferred"] is True and rider.reads == 0
        _until(rider.imported, "the deferred import")
        rider.scanned()


def test_a_ride_that_has_the_radio_is_not_asked_to_let_go(monkeypatch):
    """The other half of a late answer: the ride after it is under way."""
    asked = []

    class Session:
        settles = False

        async def call(self, method, params, timeout):
            asked.append(params["discard_buffer"])

    session = Session()
    monkeypatch.setattr(connectorhub, "get", lambda uid: session)
    monkeypatch.setattr(transfergate, "UNCONFIRMED_MAX_S", 0.02)

    async def scenario():
        transfergate.connector_said(1, True)
        transfergate.connector_ready(1)
        ride = transfergate.RideHold()
        await ride.acquire(1)
        async with ride.radio():
            with ride.connecting():
                pass
        await asyncio.sleep(0.1)
        assert asked == []
        ride.release()
        assert transfergate.is_recording(1)
        await asyncio.sleep(0.1)
        assert asked == [False] and not transfergate.is_recording(1)

    asyncio.run(scenario())


@pytest.mark.parametrize("end", ["released", "connected late"])
@pytest.mark.parametrize("settles", [True, False])
def test_a_connector_asked_again_is_told_which_ride(monkeypatch, end, settles):
    asked = []

    class Session:
        async def call(self, method, params, timeout):
            asked.append(params)

    session = Session()
    session.settles = settles
    monkeypatch.setattr(connectorhub, "get", lambda uid: session)
    monkeypatch.setattr(transfergate, "UNCONFIRMED_MAX_S", 0.02)

    async def scenario():
        ride = transfergate.RideHold()
        ride.ride = "2026-09-01T10:00:00"
        await ride.acquire(1)
        if end == "released":
            # The release went unanswered, and the ride is saved.
            ride.still_recording = ride.settled = True
            ride.release()
        else:
            with pytest.raises(rpc.ConnectorTimeout):
                with ride.connecting() as ended:
                    raise rpc.ConnectorTimeout("late")
            ride.still_recording = False
            ride.release()
            ended({"result": {}})
        transfergate.connector_ready(1)
        await asyncio.sleep(0.1)

    asyncio.run(scenario())
    named = {"ride": "2026-09-01T10:00:00"} if settles else {}
    assert asked[0] == {"discard_buffer": True, **named}


def test_no_answer_counts_while_a_connect_is_unanswered():
    async def scenario():
        ride = transfergate.RideHold()
        await ride.acquire(1)
        with pytest.raises(rpc.ConnectorTimeout):
            async with ride.radio():
                with ride.connecting() as ended:
                    raise rpc.ConnectorTimeout("late")
        ride.still_recording = False
        ride.release()
        transfergate.connector_finished(1)
        assert transfergate.is_recording(1)
        ended(None)
        transfergate.connector_finished(1)
        assert not transfergate.is_recording(1)

    asyncio.run(scenario())


def test_no_ride_connects_while_an_earlier_connect_is_unanswered():
    """An older connector would run both, and either could end up recording."""
    async def scenario():
        first, second = transfergate.RideHold(), transfergate.RideHold()
        await first.acquire(1)
        await second.acquire(1)
        with pytest.raises(rpc.ConnectorTimeout):
            async with first.radio():
                with first.connecting() as ended:
                    raise rpc.ConnectorTimeout("late")
        first.release()
        got = asyncio.Event()

        async def connect():
            async with second.radio(lambda turn: turn):
                got.set()

        task = asyncio.create_task(connect())
        await asyncio.sleep(0.05)
        assert not got.is_set()
        ended({"result": {}})
        await asyncio.wait_for(task, 1.0)

    asyncio.run(scenario())


# -------------------------------------------- a Bluetooth call that never ends
async def _never():
    await asyncio.Future()


class _FirstTimeStuck(FakeRadio):
    """Its first call to ``what`` never returns."""

    def __init__(self, what):
        super().__init__()
        self.stuck = what
        self.clients = 0

    async def _maybe(self, what):
        if self.stuck == what:
            self.stuck = None
            await _never()

    async def connect_sensors(
        self, timeout=6.0, selected=None, prepare=True, cancelled=None,
        abandoned=None
    ):
        await self._maybe("connect")
        return {**await super().connect_sensors(), "clients": [self]}

    async def async_disable_erg(self):
        await self._maybe("stop")
        await super().async_disable_erg()

    async def disconnect(self):
        await self._maybe("disconnect")
        self.clients += 1


def _quick_limits(monkeypatch):
    monkeypatch.setattr(blemod, "RADIO_LIMIT_S", 0.3)
    monkeypatch.setattr(blemod, "CANCEL_LIMIT_S", 0.1)
    monkeypatch.setattr(blemod, "LET_GO_LIMIT_S", 0.2)


@pytest.mark.parametrize("stuck", ["connect", "stop", "disconnect"])
def test_a_stuck_bluetooth_call_costs_one_ride_at_most(
    client, rider, monkeypatch, stuck
):
    _quick_limits(monkeypatch)
    rider.add_file(1)
    attached = rider.connector()
    attached._radio = _FirstTimeStuck(stuck)
    with attached:
        began = time.monotonic()
        with client.websocket_connect("/ride/ws?type=endurance&minutes=30") as ws:
            started = _receive_until(
                ws, lambda m: m["status"] in ("connected", "error"), "an answer")
            if stuck == "connect":
                assert "restart the connector" in started["error"]
                assert "nother ride" not in started["error"]
                _drain_until_close(ws)
            else:
                assert started["status"] == "connected"
                stop(ws)
        state = attached._ble_state
        assert not state.riding and state.sampler is None
        with riding(client) as ws:
            assert state.riding and state.buffer.recording
            assert rider.scan()["deferred"] is True
            stop(ws)
        assert time.monotonic() - began < 8.0
        assert attached._radio.stuck is None and not state.riding
        _until(rider.imported, "the deferred import")
        rider.scanned()


def test_a_connector_that_never_answers_a_connect_is_named_as_the_cause(
    client, rider, monkeypatch
):
    """An older one: it has no limit of its own."""
    monkeypatch.setattr(remote_ble, "_CONNECT_TIMEOUT_S", 0.05)
    monkeypatch.setattr(transfergate, "RADIO_WAIT_S", 0.05)
    with rider.connector() as connector:
        async def never(**params):
            await _never()

        connector._handlers["ble.connect"] = never
        for _ in range(2):
            with client.websocket_connect(
                "/ride/ws?type=endurance&minutes=30"
            ) as ws:
                error, = [m["error"] for m in _drain_until_close(ws)
                          if m["status"] == "error"]
            assert error == transfergate.RADIO_SILENT
        # And is not left to refuse every ride: it is made to dial again.
        _until(lambda: not connectorhub.is_attached(rider.uid), "the hang-up")
        assert transfergate.is_recording(rider.uid)
    with rider.connector():
        with riding(client) as ws:
            stop(ws)


def test_a_trainer_that_ignores_its_last_target_does_not_hold_the_radio(
    client, rider, monkeypatch
):
    monkeypatch.setattr(servermod, "_TRAINER_STOP_WAIT_S", 0.05)
    attached = rider.connector()
    with attached as connector:
        with riding(client) as ws:
            async def never(**params):
                await _never()

            connector._handlers["ble.set_erg"] = never
            began = time.monotonic()
            stop(ws)
            assert time.monotonic() - began < 5.0
        assert not attached._ble_state.riding


def test_the_limits_leave_the_next_ride_time_to_start():
    """Each end waits longer than the other may take to answer."""
    one_let_go = 2 * blemod.LET_GO_LIMIT_S
    assert (blemod.RADIO_LIMIT_S + blemod.CANCEL_LIMIT_S
            < remote_ble._CONNECT_TIMEOUT_S)
    # A connect being called off, then one release queued behind another.
    assert (blemod.CANCEL_LIMIT_S + 2 * one_let_go
            < transfergate.RELEASE_WAIT_S)
    assert (remote_ble._CONNECT_TIMEOUT_S + servermod._TRAINER_STOP_WAIT_S
            + transfergate.RELEASE_WAIT_S < transfergate.RADIO_WAIT_S)


# ------------------------------------------------- stop before the ride starts
_NOT_STARTED = "not_started"


def _stop_while_starting(client, ready, after=lambda: None):
    """Press stop once ``ready()``. What the page is told from then on."""
    with client.websocket_connect("/ride/ws?type=endurance&minutes=30") as ws:
        ready(ws)
        ws.send_json({"action": "stop"})
        time.sleep(0.15)
        after()
        return [m["status"] for m in _drain_until_close(ws)
                if m["status"] not in ("workout", "waiting")]


def test_stop_gives_up_the_wait_for_a_transfer_at_once(client, rider):
    with hung_read(rider) as (connector, finish):
        asked = _watch_connects(connector)
        began = time.monotonic()
        told = _stop_while_starting(
            client, lambda ws: _receive_until(ws, _is_waiting, "the wait"))
        assert time.monotonic() - began < 3.0
        assert told == [_NOT_STARTED]
        assert _rides(rider) == 0 and not transfergate.is_recording(rider.uid)
        finish.set()
        _until(rider.imported, "the undisturbed import")
        rider.scanned()
        assert asked == []


def test_stop_gives_up_the_wait_for_a_redial_at_once(
    client, rider, monkeypatch
):
    monkeypatch.setattr(transfergate, "TRANSFER_GRACE_S", 0.05)
    with hung_read(rider):
        began = time.monotonic()
        told = _stop_while_starting(client, lambda ws: _until(
            lambda: not connectorhub.is_attached(rider.uid), "the cut-off"))
        assert time.monotonic() - began < 5.0
        assert told == [_NOT_STARTED]
        with rider.connector() as connector:
            asked = _watch_connects(connector)
            _until(rider.imported, "the deferred import")
            rider.scanned()
            assert asked == []


def test_stop_gives_up_the_question_whether_there_is_bluetooth(client, rider):
    asked, answer = threading.Event(), threading.Event()
    with rider.connector() as connector:
        available = connector._handlers["ble.available"]

        async def slow():
            asked.set()
            await asyncio.to_thread(answer.wait, WAIT)
            return await available()

        connector._handlers["ble.available"] = slow
        connects = _watch_connects(connector)
        try:
            began = time.monotonic()
            assert _stop_while_starting(
                client, lambda ws: asked.wait(WAIT)) == [_NOT_STARTED]
            assert time.monotonic() - began < 5.0
        finally:
            answer.set()
        assert connects == []


def test_stop_gives_up_the_wait_for_the_radio(client, rider):
    connecting, connected = threading.Event(), threading.Event()
    with rider.connector() as connector:
        def hold_first(names):
            if not names:
                connecting.set()
                assert connected.wait(WAIT)

        asked = _watch_connects(connector, hold_first)
        close = _open_page(client, rider)
        assert connecting.wait(WAIT)
        try:
            assert _stop_while_starting(client, lambda ws: _until(
                lambda: _rides(rider) == 2, "the second ride")) == [_NOT_STARTED]
            assert not connected.is_set()
        finally:
            connected.set()
        close(left=0)
        assert len(asked) == 1


def test_stop_during_the_connect_lets_go_and_never_drives_the_trainer(
    client, rider
):
    attached = rider.connector()
    connecting, connected = threading.Event(), threading.Event()
    with attached as connector:
        def held(names):
            connecting.set()
            assert connected.wait(WAIT)

        asked, calls = _watch_connects(connector, held), []
        for method in ("ble.set_erg", "ble.release"):
            def watch(method=method, real=connector._handlers[method]):
                async def run(**params):
                    calls.append(method)
                    return await real(**params)
                connector._handlers[method] = run
            watch()
        told = _stop_while_starting(
            client, lambda ws: connecting.wait(WAIT), connected.set)
        assert told == [_NOT_STARTED]
        assert len(asked) == 1 and calls == ["ble.release"]
        assert attached._radio.targets == [] and not attached._ble_state.riding
        assert not transfergate.is_recording(rider.uid)

        # Connect-again: the page sends stop, and reopens once it is closed.
        with riding(client) as ws:
            assert attached._ble_state.riding
            stop(ws)
        assert not attached._ble_state.riding


def test_stop_in_the_same_moment_as_the_connect_ends_arms_nothing(
    client, rider, monkeypatch
):
    attached = rider.connector()
    real, pages = servermod._RidePage, []

    class Page(real):
        def __init__(self, websocket):
            super().__init__(websocket)
            pages.append(self)

    monkeypatch.setattr(servermod, "_RidePage", Page)
    send = servermod.WebSocket.send_json

    async def send_json(self, data, *args, **kwargs):
        if data.get("status") == "connected":
            pages[0]._keep({"action": "stop"})
        await send(self, data, *args, **kwargs)

    monkeypatch.setattr(servermod.WebSocket, "send_json", send_json)
    with attached:
        with client.websocket_connect("/ride/ws?type=endurance&minutes=30") as ws:
            told = [m["status"] for m in _drain_until_close(ws)]
        assert told == ["workout", "connected", _NOT_STARTED]
        assert attached._radio.targets == [] and not attached._ble_state.riding


def _page_that_sends(messages):
    class Socket:
        async def receive_json(self):
            if messages:
                return messages.pop(0)
            raise ConnectionError("closed")

    return servermod._RidePage(Socket())


def test_a_flood_from_the_page_is_bounded_but_never_loses_a_stop():
    async def scenario():
        sent = [{"action": "x", "n": n} for n in range(5000)]
        page = _page_that_sends(sent + [{"action": "stop"}] * 5000)
        page.listen()
        await page._reader
        kept = [page.actions.get_nowait() for _ in range(page.actions.qsize())]
        most = servermod._MAX_RIDE_ACTIONS
        assert [m["n"] for m in kept[:most]] == list(range(most))
        assert kept[most] == {"action": "stop"}
        assert isinstance(kept[most + 1], ConnectionError)
        assert len(kept) == most + 2

    asyncio.run(scenario())


@pytest.mark.parametrize("gated", [False, True])
def test_a_ride_cancelled_as_it_gets_the_radio_does_not_keep_it(gated):
    async def scenario():
        for turns in range(12):
            page = _page_that_sends([])
            hold, other = transfergate.RideHold(), transfergate.RideHold()
            await hold.acquire(1)
            await other.acquire(1)

            async def enter():
                async with hold.radio(page.unless_over if gated else None):
                    await asyncio.sleep(10)

            task = asyncio.create_task(enter())
            state = transfergate._states[1]
            for _ in range(turns):
                await asyncio.sleep(0)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            assert state.radio is None, f"kept after {turns} turns"
            hold.release()

            async def again():
                async with other.radio():
                    pass

            await asyncio.wait_for(again(), 1.0)
            other.release()

    asyncio.run(scenario())


def test_a_waiting_ride_is_woken_when_the_radio_is_free():
    async def scenario():
        first, second = transfergate.RideHold(), transfergate.RideHold()
        await first.acquire(1)
        await second.acquire(1)
        got = asyncio.Event()

        async def wait():
            async with second.radio(lambda turn: turn):
                got.set()

        async with first.radio():
            task = asyncio.create_task(wait())
            await asyncio.sleep(0.02)
            assert not got.is_set()
        await asyncio.wait_for(task, 1.0)

    asyncio.run(scenario())


def test_a_simulated_ride_defers_nothing(client, rider):
    rider.add_file(1)
    with rider.connector():
        with client.websocket_connect("/ride/ws?sim=1&type=endurance&minutes=30") as ws:
            _receive_until(ws, lambda m: m.get("simulated"), "the simulation")
            assert not transfergate.is_recording(rider.uid)
            assert rider.scan()["imported"] == 1


def test_a_scan_owed_to_an_absent_connector_waits_for_it(monkeypatch):
    resumed = []
    monkeypatch.setattr(transfergate, "_resume_hook", resumed.append)

    async def scenario():
        hold = transfergate.RideHold()
        await hold.acquire(1)
        assert transfergate.defer_if_recording(1)
        hold.release()
        assert resumed == []
        monkeypatch.setattr(connectorhub, "is_attached", lambda uid: True)
        transfergate.connector_ready(1)
        transfergate.connector_ready(1)
        assert resumed == [1]

    asyncio.run(scenario())


def test_a_deferral_keeps_the_place_an_earlier_scan_stopped_at(
    client, rider, monkeypatch
):
    rider.add_file(1)
    rider.add_file(2)
    folder = str(rider.home / "Activities")
    importer._set_cursor(rider.uid, folder, os.path.join(folder, "ride1.fit"))
    place = dict(importer._scan_cursors[rider.uid])
    parsed, started = threading.Event(), threading.Event()
    good = importer.parse_fit

    def parse(path):
        parsed.set()
        assert started.wait(WAIT)
        return good(path)

    monkeypatch.setattr(importer, "parse_fit", parse)
    with rider.connector():
        servermod._start_user_scan(rider.uid, None)
        assert parsed.wait(WAIT)
        with riding(client) as ws:
            started.set()
            assert rider.scanned()["deferred"] is True
            assert rider.imported() == ["ride2.fit"]
            assert importer._scan_cursors[rider.uid] == place
            stop(ws)
        _until(lambda: len(rider.imported()) == 2, "the second import")
        rider.scanned()


def test_admission_and_a_starting_ride_cannot_both_win(monkeypatch):
    """Whichever is first, no transfer is under way once a ride has the wire."""
    monkeypatch.setattr(transfergate, "TRANSFER_GRACE_S", WAIT)
    for round_ in range(200):
        gate = threading.Barrier(2)
        riding_, overlap = threading.Event(), []

        def transfer():
            gate.wait(WAIT)
            try:
                ticket = transfergate.admit(round_)
            except transfergate.TransferDeferred:
                return
            overlap.append(riding_.is_set())
            ticket.settle()

        thread = threading.Thread(target=transfer)
        thread.start()

        async def ride():
            hold = transfergate.RideHold()
            gate.wait(WAIT)
            assert await hold.acquire(round_)
            riding_.set()

        asyncio.run(ride())
        thread.join(WAIT)
        assert overlap in ([], [False])


# --------------------------------------------------------- 4. reconnecting
@pytest.mark.parametrize("says", [None, "1"], ids=["silent", "says so"])
def test_a_reconnect_during_the_ride_does_not_let_transfers_in(
    client, rider, says
):
    rider.add_file(1)
    async def catchup(since=0):
        return {"samples": [], "count": since, "active": True}

    async def done(**_params):
        return {"available": True, "enabled": False}

    with rider.connector(), riding(client) as ws:
        connectorhub.get(rider.uid).close()
        _receive_until(ws, lambda m: m.get("status") == "connector_offline",
                       "the outage")
        assert rider.scan()["deferred"] is True
        # The same machine on a new socket, with the ride still going.
        again = rider.connector(says, radio=False)
        again._handlers.update({"ble.catchup": catchup, "ble.release": done,
                                "ble.set_erg": done})
        with again:
            _receive_until(ws, lambda m: m.get("status") == "connector_resumed",
                           "the ride resume")
            assert connectorhub.get(rider.uid).ble_sink is not None
            assert rider.scan()["deferred"] is True
            servermod.run_daily_maintenance()
            assert rider.calls == []
            stop(ws)
            _until(rider.imported, "the deferred import")
            rider.scanned()
    assert rider.reads == 1


# ---------------------------------------------- 5. every way a ride can end
def _give_up_on(client, rider, monkeypatch):
    """Leave a ride that the connector, now away, may still be recording."""
    monkeypatch.setattr(servermod, "CONNECTOR_OFFLINE_TIMEOUT_S", 0.05)
    with rider.connector(), riding(client) as ws:
        # Its buffer has the ride, as far as the server can tell.
        conn_sink = connectorhub.get(rider.uid).ble_sink
        conn_sink.index = 5
        connectorhub.get(rider.uid).close()
        _receive_until(ws, lambda m: m.get("status") == "connector_lost",
                       "the server give up")
        _drain_until_close(ws)
    _until(lambda: not transfergate._states[rider.uid].holds, "the ride end")
    assert transfergate.is_recording(rider.uid)
    assert rider.scan()["deferred"] is True


def test_an_abandoned_ride_defers_until_the_connector_says_it_is_idle(
    client, rider, monkeypatch
):
    rider.add_file(1)
    _give_up_on(client, rider, monkeypatch)
    with rider.connector("1"):
        assert rider.scan()["deferred"] is True
        assert rider.calls == []
        connectorhub.get(rider.uid).close()
    with rider.connector("0"):
        _until(rider.imported, "the deferred import")
        rider.scanned()
    assert rider.reads == 1


def test_an_abandoned_ride_defers_until_it_is_uploaded(
    client, rider, monkeypatch
):
    rider.add_file(1)
    _give_up_on(client, rider, monkeypatch)
    ride = {"started_at": "2026-09-01T10:00:00", "duration_s": 60,
            "samples": {"power": [200] * 60}, "name": "Ride", "ftp": 200}

    def upload(device_uid):
        _id, token = connectorauth.generate_token(device_uid, "PC")
        return client.post("/api/connector/ride", json=ride, headers={
            "Authorization": f"Bearer {token}"})

    with rider.connector():
        assert rider.scan()["deferred"] is True
        # Another of this rider's machines has nothing to say about this one.
        assert upload(rider.uid).status_code == 200
        assert transfergate.is_recording(rider.uid)
        device = db.list_connector_devices(rider.uid)
        attached = connectorhub.get(rider.uid).device_id
        monkeypatch.setattr(connectorauth, "device_for_token", lambda token: {
            "user_id": rider.uid, "device_id": attached,
            "label": next(d["label"] for d in device if d["id"] == attached)})
        assert upload(rider.uid).status_code == 200
        _until(rider.imported, "the deferred import")
        rider.scanned()
    assert rider.reads == 1


@pytest.mark.parametrize("says", [None, "1"], ids=["silent", "says so"])
def test_an_abandoned_ride_nobody_reports_on_is_ended_not_forgotten(
    client, rider, monkeypatch, says
):
    rider.add_file(1)
    _give_up_on(client, rider, monkeypatch)
    monkeypatch.setattr(transfergate, "UNCONFIRMED_MAX_S", 0.05)
    attached, asked, lets_go = rider.connector(says), [], threading.Event()
    build = attached._ble_handlers

    def handlers(session):
        made = build(session)
        release = made["ble.release"]

        async def ble_release(**params):
            asked.append(params)
            if not lets_go.is_set():
                raise RuntimeError("the trainer does not answer")
            return await release(**params)

        return {**made, "ble.release": ble_release}

    attached._ble_handlers = handlers
    with attached:
        _until(lambda: len(asked) >= 3, "it asked again")
        assert transfergate.is_recording(rider.uid) and rider.reads == 0
        lets_go.set()
        _until(rider.imported, "the deferred import")
        rider.scanned()
    assert asked[0] == {"discard_buffer": False}, "it lost the only copy"
    assert rider.reads == 1


def test_a_failed_release_never_discards_a_ride_left_to_the_connector(
    client, rider, monkeypatch
):
    """The connector is back just as the ride is given up, so there is a link
    to ask over, and what it has is the only copy."""
    monkeypatch.setattr(transfergate, "UNCONFIRMED_MAX_S", 0.05)
    asked, lets_go = [], threading.Event()
    again = rider.connector()
    send = servermod.WebSocket.send_json

    async def ble_release(**params):
        asked.append(params)
        if not lets_go.is_set():
            raise RuntimeError("no")
        return {}

    async def send_json(self, data, *args, **kwargs):
        await send(self, data, *args, **kwargs)
        if data.get("status") == "connector_lost":
            connector = await asyncio.to_thread(again.__enter__)
            connector._handlers["ble.release"] = ble_release

    monkeypatch.setattr(servermod.WebSocket, "send_json", send_json)
    monkeypatch.setattr(servermod, "CONNECTOR_OFFLINE_TIMEOUT_S", 0.05)
    try:
        with rider.connector(), riding(client) as ws:
            connectorhub.get(rider.uid).ble_sink.index = 5
            connectorhub.get(rider.uid).close()
            _receive_until(ws, lambda m: m.get("status") == "connector_lost",
                           "the server give up")
            _drain_until_close(ws)
        _until(lambda: len(asked) >= 3, "it asked again")
        assert transfergate.is_recording(rider.uid)
        assert asked == [{"discard_buffer": False}] * len(asked)
    finally:
        lets_go.set()
        again.__exit__(None, None, None)


def test_a_restarted_server_learns_of_the_ride_from_the_connector(client, rider):
    """The state here is memory, and the connector rides through a restart."""
    rider.add_file(1)
    with rider.connector("1"):
        assert rider.scan()["deferred"] is True
        assert rider.calls == []


@pytest.mark.parametrize("end", ["page closed", "connect failed", "release failed"])
def test_a_ride_that_ends_badly_still_releases_the_scan(
    client, rider, monkeypatch, end
):
    monkeypatch.setattr(transfergate, "UNCONFIRMED_MAX_S", 0.05)
    rider.add_file(1)
    with rider.connector() as connector:
        if end == "connect failed":
            async def broken_connect(**params):
                result = await asyncio.to_thread(
                    importer.scan_activities, rider.uid)
                assert result["deferred"] is True
                raise RuntimeError("no adapter")

            connector._handlers["ble.connect"] = broken_connect
            with client.websocket_connect("/ride/ws?type=endurance&minutes=30") as ws:
                assert "no adapter" in [
                    m.get("error") for m in _drain_until_close(ws)]
        else:
            tries, works = [], threading.Event()
            if end == "release failed":
                release = connector._handlers["ble.release"]

                async def broken_release(**params):
                    tries.append(params)
                    if not works.is_set():
                        raise RuntimeError("no")
                    return await release(**params)

                connector._handlers["ble.release"] = broken_release
            with riding(client) as ws:
                assert rider.scan()["deferred"] is True
                if end == "release failed":
                    stop(ws)
            if end == "release failed":
                _until(lambda: len(tries) >= 3, "it asked again")
                assert transfergate.is_recording(rider.uid)
                assert rider.reads == 0
                works.set()
                _until(rider.imported, "the deferred import")
                # The ride is saved here, so its copy must not be uploaded.
                assert all(t == {"discard_buffer": True} for t in tries)
        _until(rider.imported, "the deferred import")
        rider.scanned()
    assert rider.reads == 1


def test_a_scan_still_finishing_when_the_ride_ends_is_followed_by_another(
    client, rider, monkeypatch
):
    rider.add_file(1)
    entered, leave = threading.Event(), threading.Event()
    real = importer.scan_activities

    def slow(*args, **kwargs):
        result = real(*args, **kwargs)
        if result["deferred"]:
            entered.set()
            assert leave.wait(WAIT)
        return result

    monkeypatch.setattr(importer, "scan_activities", slow)
    with rider.connector():
        with riding(client) as ws:
            servermod._start_user_scan(rider.uid, None)
            assert entered.wait(WAIT)
            stop(ws)
        assert rider.reads == 0
        leave.set()
        _until(rider.imported, "the deferred import")
        rider.scanned()
    assert rider.reads == 1


# -------------------------------------------------- 6. nobody else waits
def test_another_user_and_a_local_folder_are_unaffected(
    client, rider, home_dir, monkeypatch
):
    other = Rider(client, home_dir, "other")
    client.post("/login", data={"username": "rider", "password": "password123"})
    rider.add_file(1)
    other.add_file(2)
    with rider.connector(), other.connector(), riding(client) as ws:
        assert transfergate.is_recording(rider.uid)
        assert other.scan()["imported"] == 1
        assert rider.scan()["deferred"] is True

        monkeypatch.setenv("WATTRACKER_MODE", "local")
        local = importer.scan_activities(
            rider.uid, directory=str(rider.home / "Activities"))
        assert (local["imported"], local["deferred"]) == (1, False)
        assert rider.calls == []
        monkeypatch.setenv("WATTRACKER_MODE", "server")
        stop(ws)
        rider.scanned()


# ------------------------------------- 7. what it is all for: the recording
class Clock:
    """Simulated seconds that pass whether or not anyone is ready for them."""

    def __init__(self):
        self.now = 0
        self._sleepers = []
        self._ids = iter(range(10**9))

    async def sleep(self, seconds):
        woken = asyncio.get_running_loop().create_future()
        heapq.heappush(
            self._sleepers, (self.now + seconds, next(self._ids), woken))
        await woken

    async def ride(self, seconds):
        for _ in range(int(seconds)):
            self.now += 1
            while self._sleepers and self._sleepers[0][0] <= self.now:
                woken = heapq.heappop(self._sleepers)[2]
                if not woken.done():
                    woken.set_result(None)
            for _turn in range(12):
                await asyncio.sleep(0)


class Wire:
    """An in-memory socket pair on which a file never finishes uploading."""

    def __init__(self):
        self.to_server, self.to_connector = asyncio.Queue(), asyncio.Queue()
        self.closed = asyncio.Event()
        self.uploading = asyncio.Event()

    def end(self, outbox, inbox):
        async def send_text(text):
            if outbox is self.to_server and "content" in text:
                self.uploading.set()
                await self.closed.wait()
            if self.closed.is_set():
                raise ConnectionError("closed")
            outbox.put_nowait(text)

        return SimpleNamespace(send_text=send_text, receive_text=inbox.get)


class SimulatedConnector:
    """The real sampler, buffer and handlers, redialling a real session."""

    def __init__(self, uid, folder, tmp_path):
        self.uid = uid
        self.state = BleState(store=RideStore(str(tmp_path)))
        self.handlers = build_handlers(
            ConnectorConfig(activities_dir=str(folder)))
        self.handlers.update(build_ble_handlers(self.state, self._send_event))
        self.seen, self.methods, self.tasks = [], [], []
        self.peer = None

    async def _send_event(self, event, **fields):
        await self.peer.send_event(event, **fields)

    def dial(self):
        wire = Wire()

        async def hang_up(code):
            wire.closed.set()
            await self.state.detach()
            if code == rpc.WS_REDIAL:
                self.dial()

        server = rpc.RpcPeer(wire.end(wire.to_connector, wire.to_server))
        session = connectorhub.ConnectorSession(
            self.uid, 1, "PC", server, asyncio.get_running_loop(), hang_up)
        self.peer = rpc.RpcPeer(wire.end(wire.to_server, wire.to_connector))
        self.tasks += [
            asyncio.create_task(self._serve(self.peer, wire.to_connector)),
            asyncio.create_task(self._listen(session, server, wire.to_server)),
        ]
        connectorhub.register(session)
        transfergate.connector_ready(self.uid)
        self.wire = wire
        return session

    async def _serve(self, peer, inbox):
        while True:
            message = json.loads(await inbox.get())
            self.methods.append(message["method"])
            self.tasks.append(
                asyncio.create_task(peer.serve(message, self.handlers)))

    async def _listen(self, session, peer, inbox):
        while True:
            message = json.loads(await inbox.get())
            if not peer.resolve(message):
                self.seen.append(message["n"])
                if session.ble_sink is not None:
                    session.ble_sink.update(index=message["n"])


@pytest.fixture()
def simulated(tmp_path, monkeypatch):
    monkeypatch.setenv("WATTRACKER_MODE", "server")
    db.init_db()
    clock = Clock()

    class Asyncio:
        sleep = staticmethod(clock.sleep)

        def __getattr__(self, name):
            return getattr(asyncio, name)

    monkeypatch.setattr(blemod, "asyncio", Asyncio())
    monkeypatch.setattr(blemod, "bledevices", FakeRadio())
    folder = tmp_path / "Activities"
    folder.mkdir()
    (folder / "ride1.fit").write_text("01")
    uid = db.create_user("rider", "hash")

    def run(scenario):
        async def main():
            connector = SimulatedConnector(uid, folder, tmp_path)
            session = connector.dial()
            try:
                await scenario(connector, session, clock)
            finally:
                connector.wire.closed.set()
                await connector.state.teardown()
                for task in connector.tasks:
                    task.cancel()
                connectorhub.reset()

        asyncio.run(asyncio.wait_for(main(), WAIT))

    return uid, run


_RIDE = {"started_at": "2026-09-01T10:00:00", "name": "Ride", "ftp": 200.0}


def test_an_upload_in_the_way_does_stop_the_sampler(simulated):
    """The harm itself, so that the test after this one can be believed."""
    _uid, run = simulated

    async def scenario(connector, session, clock):
        await remote_ble.connect_sensors(session, ride=_RIDE)
        await clock.ride(10)
        assert connector.state.buffer.count == 11  # at 0s, 1s ... 10s
        path = str(next(connector_files(connector)))
        read = asyncio.create_task(
            session.call("activities.read", {"path": path}))
        await connector.wire.uploading.wait()
        await clock.ride(60)
        assert connector.state.buffer.count <= 12
        read.cancel()

    run(scenario)


def connector_files(connector):
    folder = os.path.join(os.path.dirname(connector.state.buffer.path),
                          "Activities")
    return (os.path.join(folder, name) for name in os.listdir(folder))


def test_a_blocked_upload_costs_the_ride_no_samples(simulated, monkeypatch):
    monkeypatch.setattr(transfergate, "TRANSFER_GRACE_S", 0.05)
    uid, run = simulated
    resumed = []
    monkeypatch.setattr(transfergate, "_resume_hook", resumed.append)

    async def scenario(connector, session, clock):
        scan = asyncio.create_task(
            asyncio.to_thread(importer.scan_activities, uid))
        await connector.wire.uploading.wait()

        hold = transfergate.RideHold()
        assert await hold.acquire(uid) is True
        assert (await scan)["deferred"] is True
        assert connectorhub.get(uid) is not session
        await remote_ble.connect_sensors(
            connectorhub.get(uid), ride=_RIDE,
            resolve_session=lambda: connectorhub.get(uid))

        began = clock.now
        for _ in range(6):
            await clock.ride(100)
            during = await asyncio.to_thread(importer.scan_activities, uid)
            assert during["deferred"] is True
        elapsed = clock.now - began
        assert elapsed == 600
        assert connector.state.buffer.count == elapsed + 1
        assert connector.seen == list(range(elapsed + 1))
        assert connector.methods.count("activities.read") == 1

        await connectorhub.get(uid).call("ble.release")
        hold.still_recording = False
        hold.release()
        assert resumed == [uid]

    run(scenario)


# ----------------------------------------------------- the connector's side
def _dialled(tmp_path, monkeypatch, close_code=None):
    """What a real Connector sends as it dials, and what its session does."""
    websockets = pytest.importorskip("websockets")
    from websockets.frames import Close

    headers = {}

    class Dial:
        def __init__(self, url, additional_headers=None, **_kw):
            headers.update(additional_headers)

        async def __aenter__(self):
            raise websockets.exceptions.ConnectionClosedError(
                Close(close_code or 1000, ""), None)

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(websockets, "connect", Dial)
    connector = clientmod.Connector(
        "http://server.example", "token", ConnectorConfig())
    return connector, headers


@pytest.mark.parametrize("on_a_ride", [False, True])
def test_the_connector_says_whether_it_is_recording(
    tmp_path, monkeypatch, on_a_ride
):
    connector, headers = _dialled(tmp_path, monkeypatch, rpc.WS_REDIAL)
    connector.ble.ride = dict(_RIDE) if on_a_ride else None
    asyncio.run(connector._session())
    assert headers[rpc.RECORDING_HEADER] == ("1" if on_a_ride else "0")


def test_being_asked_to_redial_is_not_a_failure(tmp_path, monkeypatch):
    """So it does not wait out a backoff an earlier outage had grown."""
    connector, _headers = _dialled(tmp_path, monkeypatch, rpc.WS_REDIAL)
    asyncio.run(connector._session())
    connector, _headers = _dialled(tmp_path, monkeypatch, 1000)
    with pytest.raises(Exception):
        asyncio.run(connector._session())


# ------------------------------------------- one connect at a time, over there
class _SlowRadio(FakeRadio):
    """Connects when told to, and knows what is connected.

    A ``stubborn`` one does not notice being cancelled.
    """

    def __init__(self):
        super().__init__()
        self.connects, self.connected, self.stops = 0, [], 0
        self.may_connect = asyncio.Event()
        self.stubborn = False
        self.disconnecting = None

    async def connect_sensors(
        self, timeout=6.0, selected=None, prepare=True, cancelled=None,
        abandoned=None
    ):
        self.connects += 1
        number, stubborn = self.connects, self.stubborn
        while not self.may_connect.is_set():
            try:
                await self.may_connect.wait()
            except asyncio.CancelledError:
                if not stubborn:
                    raise
        self.connected.append(number)

        async def disconnect():
            if self.disconnecting is not None:
                await self.disconnecting()
            self.connected.remove(number)

        return {**await super().connect_sensors(),
                "clients": [SimpleNamespace(disconnect=disconnect)]}

    async def scan(self, timeout=5.0, attempts=2):
        return ["a device"]

    async def async_disable_erg(self):
        self.stops += 1


def _at_the_connector(tmp_path, monkeypatch, scenario):
    async def main():
        radio = _SlowRadio()
        monkeypatch.setattr(blemod, "bledevices", radio)
        state = BleState(store=RideStore(str(tmp_path)))

        async def send_event(event, **fields):
            pass

        handlers = build_ble_handlers(state, send_event)

        def start(method, **params):
            return asyncio.create_task(handlers[method](**params))

        async def settle():
            for _ in range(10):
                await asyncio.sleep(0)

        try:
            await scenario(radio, state, start, settle)
        finally:
            radio.disconnecting = None
            radio.may_connect.set()
            await state.teardown()

    asyncio.run(asyncio.wait_for(main(), WAIT))


_SECOND = {**_RIDE, "name": "Second"}


@pytest.mark.parametrize("stubborn", [False, True])
@pytest.mark.parametrize("ending", ["release", "link lost", "scan"])
def test_a_connect_nobody_wants_any_more_starts_no_ride(
    tmp_path, monkeypatch, ending, stubborn
):
    _quick_limits(monkeypatch)
    monkeypatch.setattr(blemod, "RADIO_LIMIT_S", WAIT)  # it is not waited out

    async def scenario(radio, state, start, settle):
        radio.stubborn = stubborn
        connect = start("ble.connect", **_RIDE)
        await settle()
        if ending == "link lost":
            await asyncio.wait_for(state.detach(), 1.0)
        else:
            asked = await asyncio.wait_for(start("ble." + ending), 1.0)
            assert asked == (
                {"released": True} if ending == "release" else ["a device"])
        with pytest.raises(RuntimeError, match="cancelled"):
            await asyncio.wait_for(connect, 1.0)
        radio.may_connect.set()  # too late, if it has not stopped trying
        await asyncio.sleep(0.05)
        assert not state.riding and state.sampler is None
        assert radio.connected == [] and radio.targets == []
        assert radio.stops == int(stubborn)

    _at_the_connector(tmp_path, monkeypatch, scenario)


def test_a_connect_that_succeeds_as_it_is_called_off_starts_no_ride(
    tmp_path, monkeypatch
):
    async def scenario(radio, state, start, settle):
        radio.stubborn = True
        connect = start("ble.connect", **_RIDE)
        await settle()
        release = start("ble.release")
        await settle()
        radio.may_connect.set()
        with pytest.raises(RuntimeError, match="cancelled"):
            await connect
        await release
        await settle()
        assert not state.riding and state.sampler is None
        assert radio.connected == []

    _at_the_connector(tmp_path, monkeypatch, scenario)


def test_a_newer_connect_outlives_an_older_one(tmp_path, monkeypatch):
    _quick_limits(monkeypatch)

    async def scenario(radio, state, start, settle):
        radio.stubborn = True
        first = start("ble.connect", **_RIDE)
        await settle()
        release = start("ble.release")
        second = start("ble.connect", **_SECOND)
        with pytest.raises(RuntimeError, match="cancelled"):
            await first
        await release
        await settle()
        radio.may_connect.set()  # both of them, the older one first
        await second
        await asyncio.sleep(0.05)
        assert state.ride["name"] == "Second" and state.buffer.recording
        # Letting go of the older one could stop the trainer under this ride.
        assert (radio.connected, radio.stops) == ([1, 2], 0)
        await start("ble.release")
        assert radio.connected == [] and not state.riding

    _at_the_connector(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("stubborn", [False, True])
def test_a_connect_that_never_returns_is_given_up_on(
    tmp_path, monkeypatch, stubborn
):
    """Nothing newer comes to call it off, and an earlier ride still waits to
    be uploaded."""
    _quick_limits(monkeypatch)

    async def scenario(radio, state, start, settle):
        state.buffer.start("2026-08-01T10:00:00", "Earlier", 200.0, None)
        state.buffer.append(power=100)
        state.buffer.finish()
        radio.stubborn = stubborn
        with pytest.raises(RuntimeError, match="restart the connector"):
            await asyncio.wait_for(start("ble.connect", **_RIDE), 2.0)
        assert not state.riding and not state.radio.locked()
        assert state.buffer.load()["name"] == "Earlier"
        assert await start("ble.scan") == ["a device"]
        radio.may_connect.set()
        await asyncio.sleep(0.05)
        assert radio.connected == [] and not state.riding
        assert state.buffer.load()["name"] == "Earlier"
        await start("ble.connect", **_SECOND)
        assert state.ride["name"] == "Second"

    _at_the_connector(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("keep", [False, True])
def test_a_device_that_never_disconnects_does_not_hold_up_the_rest(
    tmp_path, monkeypatch, keep
):
    _quick_limits(monkeypatch)

    async def scenario(radio, state, start, settle):
        radio.may_connect.set()
        await start("ble.connect", **_RIDE)
        await settle()
        sampler, count = state.sampler, state.buffer.count
        assert count
        radio.disconnecting = _never
        answer = await asyncio.wait_for(
            start("ble.release", discard_buffer=not keep), 2.0)
        assert answer == {"released": True} and sampler.done()
        assert (state.buffer.load() is not None) is keep
        radio.disconnecting = None
        await start("ble.connect", **_SECOND)
        assert state.ride["name"] == "Second"

        radio.disconnecting = _never
        await asyncio.wait_for(state.teardown(), 2.0)
        assert not state.riding and state.buffer.load()["name"] == "Second"

    _at_the_connector(tmp_path, monkeypatch, scenario)


def test_a_sensor_that_never_starts_to_report_is_given_up_on(
    tmp_path, monkeypatch
):
    """The real devices module, over a Bluetooth stack that hangs."""
    from wattracker.ble import devices as real

    _quick_limits(monkeypatch)
    disconnected, hangs = [], [True, False]

    class Client:
        services = None

        def __init__(self, address):
            self.hangs = hangs.pop(0)

        async def connect(self):
            pass

        async def start_notify(self, uuid, handler):
            if self.hangs:
                await _never()

        async def disconnect(self):
            disconnected.append(self.hangs)

    monkeypatch.setitem(
        sys.modules, "bleak", SimpleNamespace(BleakClient=Client))
    monkeypatch.setattr(real, "bleak_available", lambda: (True, "ok"))

    async def scenario(radio, state, start, settle):
        monkeypatch.setattr(blemod, "bledevices", real)
        params = {"selected": {"hr": ["AA"]}}
        with pytest.raises(RuntimeError, match="restart the connector"):
            await asyncio.wait_for(start("ble.connect", **_RIDE, **params), 2.0)
        assert disconnected == [True]
        made = await start("ble.connect", **_SECOND, **params)
        assert [d["roles"] for d in made["devices"]] == [["hr"]]
        assert state.riding

    _at_the_connector(tmp_path, monkeypatch, scenario)


def test_a_connect_still_queued_as_the_link_goes_starts_no_ride(
    tmp_path, monkeypatch
):
    async def scenario(radio, state, start, settle):
        radio.may_connect.set()
        await start("ble.connect", **_RIDE)
        letting_go = asyncio.Event()

        async def disconnect():
            await letting_go.wait()

        radio.disconnecting = disconnect
        second = start("ble.connect", **{**_RIDE, "name": "Second"})
        await asyncio.sleep(0)
        assert await state.detach() is True, "it kept a ride being replaced"
        letting_go.set()
        with pytest.raises(RuntimeError, match="cancelled"):
            await second
        assert not state.riding and radio.connects == 1

    _at_the_connector(tmp_path, monkeypatch, scenario)
