"""Pressing Stop while the sensors connect must leave the trainer alone.

Taking control of an FTMS trainer (Request Control, then Start) is what a rider
can feel, so it may only happen once the ride page is known to still want the
ride. Everything here is the real thing down to the GATT client, which records
what is written to the trainer: the ride socket, the page listener, the
connector's handlers over its real socket, ``connect_sensors`` and
``BleakTrainer``. Nothing here has run against a physical trainer.
"""
from __future__ import annotations

import asyncio
import sys
import threading
import time
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace

import pytest

pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from wattracker import connectorhub, db, transfergate  # noqa: E402
from wattracker import server as servermod  # noqa: E402
from wattracker.backend import remote_ble  # noqa: E402
from wattracker.ble import devices  # noqa: E402
from wattracker.ingest import importer  # noqa: E402
from wattracker.server import create_app  # noqa: E402
from wattracker_connector import ble_handlers as blemod  # noqa: E402
from wattracker_connector.ble_handlers import BleState, build_ble_handlers  # noqa: E402
from wattracker_connector.buffer import RideBuffer  # noqa: E402

import conftest_connector  # noqa: E402
from conftest import _drain_until_close, _receive_until  # noqa: E402
from conftest_connector import attach_connector  # noqa: E402

WAIT = 20.0
CONTROL, START, TARGET, STOP = 0x00, 0x07, 0x05, 0x08
TRAINER, PEDALS = "TRAINER", "PEDALS"
RIDE = "/ride/ws?type=endurance&minutes=30&selected=1&trainer=TRAINER"
WITH_PEDALS = RIDE + "&power=PEDALS"


class Hold:
    """Something the Bluetooth stack does not finish until it is let go."""

    def __init__(self):
        self.reached, self.go = threading.Event(), threading.Event()

    async def __call__(self):
        self.reached.set()
        while not self.go.is_set():
            await asyncio.sleep(0.002)


class Swallowing(Hold):
    """One whose cancellation is swallowed: it returns as if it had succeeded."""

    cancelled = False

    async def __call__(self):
        try:
            await super().__call__()
        except asyncio.CancelledError:
            self.cancelled = True
            await asyncio.sleep(0.01)


class Reluctant(Hold):
    """One that ends when it is cancelled, but only once it is let go."""

    async def __call__(self):
        try:
            await super().__call__()
        except asyncio.CancelledError:
            await super().__call__()
            raise


class Gatt:
    """The Bluetooth stack: one trainer, one power meter, and what was written."""

    def __init__(self):
        self.ops, self.targets, self.log = [], [], []
        self.results = {}
        self.hold = {}  # "connect", "notify" or an op, whose answer is held
        self.on_write = None

    def client(self, address):
        gatt = self

        class Client:
            services = None

            async def _held(self, what):
                if address != TRAINER:
                    what = (address, what)
                if what in gatt.hold:
                    await gatt.hold[what]()

            async def connect(self):
                await self._held("connect")
                gatt.log.append(("connect", address))

            async def disconnect(self):
                await self._held("disconnect")
                gatt.log.append(("disconnect", address))

            async def start_notify(self, char, callback):
                await self._held("notify")
                self.callback = callback

            async def write_gatt_char(self, char, data, response=False):
                op = data[0]
                gatt.ops.append(op)
                if op == TARGET:
                    gatt.targets.append(int.from_bytes(data[1:3], "little"))
                    gatt.log.append(("write", op, gatt.targets[-1]))
                else:
                    gatt.log.append(("write", op))
                if gatt.on_write is not None:
                    gatt.on_write(op)
                await self._held(("write", op))
                asyncio.ensure_future(self._answer(char, op))

            async def _answer(self, char, op):
                await self._held(op)
                gatt.log.append(("answer", op))
                self.callback(char, bytearray(
                    [0x80, op, gatt.results.get(op, 0x01)]))

        return Client()


@pytest.fixture()
def gatt(monkeypatch):
    gatt = Gatt()
    monkeypatch.setitem(
        sys.modules, "bleak", SimpleNamespace(BleakClient=gatt.client))
    monkeypatch.setattr(devices, "bleak_available", lambda: (True, "ok"))
    monkeypatch.setattr(devices, "bluetooth_available", lambda: (True, "ok"))
    monkeypatch.setattr(devices, "CONNECT_RETRY_DELAY_S", 0)
    monkeypatch.setattr(servermod, "RIDE_POLL_INTERVAL_S", 0.01)
    return gatt


class Setup:
    """A signed-in rider on one kind of installation."""

    def __init__(self, client, uid, kind, home):
        self.client, self.uid, self.kind = client, uid, kind
        self.attached, self.calls = None, []
        if kind != "local":
            self.attached, _ = attach_connector(client, uid, home, radio=devices)
        if kind == "older connector":
            self.attached.headers.clear()

    def __enter__(self):
        connector = (self.attached or nullcontext()).__enter__()
        if self.kind == "older connector":
            self._age(connector._handlers)
        if connector is not None:
            self.handlers = connector._handlers
            for method in [m for m in connector._handlers if m[:4] == "ble."]:
                self._watch(connector._handlers, method)
        return self

    def __exit__(self, *exc):
        if self.attached is not None:
            self.attached.__exit__(*exc)

    def _age(self, handlers):
        """The handlers of a connector from before ble.prepare."""
        connect = handlers["ble.connect"]

        async def older(timeout=6.0, selected=None, started_at=None,
                        name="Ride", ftp=0.0, workout_id=None):
            return await connect(timeout, selected, started_at, name, ftp,
                                 workout_id)

        set_erg = handlers["ble.set_erg"]

        async def arming(enabled=False, watts=None, force_rearm=False):
            """Starts a trainer whose ERG is off, whatever the target."""
            conn = self.attached._ble_state.conn or {}
            off = not getattr(conn.get("trainer"), "erg_enabled", False)
            return await set_erg(enabled, watts, force_rearm or (enabled and off))

        handlers["ble.connect"] = older
        handlers["ble.set_erg"] = arming
        del handlers["ble.prepare"]

    def _watch(self, handlers, method):
        real = handlers[method]

        async def run(**params):
            self.calls.append((method, params))
            return await real(**params)

        handlers[method] = run

    def ride(self, url=RIDE):
        return self.client.websocket_connect(url)

    def is_released(self):
        if self.attached is not None:
            state = self.attached._ble_state
            assert not state.riding and state.conn is None
            assert not state.radio.locked() and state.sampler is None
            assert state.buffer.load() is None
        assert not transfergate.is_recording(self.uid)

    def rides_normally(self, gatt):
        gatt.hold.clear()
        gatt.results.clear()
        gatt.ops.clear()
        gatt.targets.clear()
        with self.ride() as ws:
            told = _receive_until(
                ws, lambda m: m["status"] in ("connected", "error"), "an answer")
            assert told["status"] == "connected", told
            assert told["erg_available"] is True
            assert gatt.ops[:2] == [CONTROL, START]
            # Through a connector, ERG waits for the page to turn it on, and
            # that takes control again.
            assert told["erg_enabled"] is (self.kind == "local")
            if not told["erg_enabled"]:
                assert gatt.ops == [CONTROL, START]
                ws.send_json({"action": "set_erg", "enabled": True})
            _until(lambda: TARGET in gatt.ops, "a target")
            ws.send_json({"action": "stop"})
            _drain_until_close(ws)
        first = gatt.ops.index(TARGET)
        assert gatt.ops[:first] == [CONTROL, START] * (
            1 if self.kind == "local" else 2)
        assert CONTROL not in gatt.ops[first:] and START not in gatt.ops[first:]
        assert gatt.ops[-1] == STOP and gatt.targets[0] > 0
        assert gatt.log[-1] == ("disconnect", TRAINER)
        self.is_released()


def _until(condition, what):
    deadline = time.monotonic() + WAIT
    while not condition():
        assert time.monotonic() < deadline, f"never saw {what}"
        time.sleep(0.002)


@pytest.fixture()
def installation(monkeypatch, tmp_path, gatt):
    """``installation(kind)``, signed in and with any connector attached."""
    opened = []

    def make(kind):
        monkeypatch.setenv(
            "WATTRACKER_MODE", "local" if kind == "local" else "server")
        connectorhub.reset()
        app = TestClient(create_app())
        app.__enter__()
        opened.append(app)
        app.post("/register",
                 data={"username": "rider", "password": "password123"})
        uid = db.get_user_by_username("rider")["id"]
        # Every rider has an FTP of their own before riding (#540): give this
        # one the placeholder's value as a typed FTP, so targets are unchanged.
        db.add_ftp_entry(uid, "2026-01-01", 200.0, "manual")
        for name in ("Activities", "Workouts"):
            (tmp_path / "zwift" / name).mkdir(parents=True)
        return Setup(app, uid, kind, tmp_path / "zwift")

    yield make
    for app in opened:
        app.__exit__(None, None, None)
    connectorhub.reset()


both = pytest.mark.parametrize("kind", ["local", "connector"])
_LET_GO = [("disconnect", TRAINER)]


def _stop_at(setup, hold, let_go=True):
    """Start a ride, press Stop once ``hold`` is reached, and let that go."""
    with setup.ride() as ws:
        assert hold.reached.wait(WAIT)
        ws.send_json({"action": "stop"})
        time.sleep(0.15)
        if let_go:
            hold.go.set()
        told = [m["status"] for m in _drain_until_close(ws)
                if m["status"] != "workout"]
    assert told == ["not_started"]


@both
def test_stop_while_connecting_never_commands_the_trainer(installation, gatt, kind):
    gatt.hold["connect"] = hold = Hold()
    with installation(kind) as setup:
        _stop_at(setup, hold)
        assert gatt.ops == []  # nor a stop: it was never ours
        assert gatt.log == [("connect", TRAINER)] + _LET_GO
        assert "ble.prepare" not in [method for method, _ in setup.calls]
        setup.is_released()
        setup.rides_normally(gatt)


@both
def test_closing_the_page_while_connecting_never_commands_the_trainer(
    installation, gatt, kind
):
    gatt.hold["connect"] = hold = Hold()
    with installation(kind) as setup:
        with setup.ride() as ws:
            assert hold.reached.wait(WAIT)
            ws.close()
            time.sleep(0.15)
            hold.go.set()
            _until(lambda: gatt.log[-1:] == _LET_GO, "the disconnect")
        assert gatt.ops == []


@both
def test_stop_as_the_connect_ends_never_commands_the_trainer(
    installation, gatt, kind, monkeypatch
):
    pages, real_page = [], servermod._RidePage

    class Page(real_page):
        def __init__(self, websocket):
            super().__init__(websocket)
            pages.append(self)

    monkeypatch.setattr(servermod, "_RidePage", Page)
    module = devices if kind == "local" else remote_ble
    connect = module.connect_sensors

    async def connect_then_stop(*args, **kwargs):
        conn = await connect(*args, **kwargs)
        pages[0]._keep({"action": "stop"})
        return conn

    monkeypatch.setattr(module, "connect_sensors", connect_then_stop)
    with installation(kind) as setup:
        with setup.ride() as ws:
            told = [m["status"] for m in _drain_until_close(ws)]
        assert told == ["workout", "not_started"]
        assert gatt.ops == []
        setup.is_released()


@both
def test_stop_before_the_first_command_is_sent_prevents_it(installation, gatt, kind):
    """Preparing has begun, but the trainer has been told nothing yet."""
    gatt.hold["notify"] = hold = Hold()
    with installation(kind) as setup:
        _stop_at(setup, hold, let_go=False)
        assert gatt.ops == []
        setup.is_released()
        setup.rides_normally(gatt)


@both
@pytest.mark.parametrize("ending", ["stop", "page closed"])
def test_a_swallowed_cancellation_does_not_let_the_first_command_out(
    installation, gatt, kind, ending
):
    """start_notify is cancelled, but returns normally on a live connection."""
    gatt.hold["notify"] = hold = Swallowing()
    with installation(kind) as setup:
        if ending == "stop":
            _stop_at(setup, hold, let_go=False)
        else:
            with setup.ride() as ws:
                assert hold.reached.wait(WAIT)
                ws.close()
                _until(lambda: gatt.log[-1:] == _LET_GO, "the disconnect")
        assert hold.cancelled
        assert gatt.ops == []  # nor a stop: it was never ours
        assert gatt.log == [("connect", TRAINER)] + _LET_GO
        _until(lambda: not transfergate.is_recording(setup.uid), "the release")
        setup.is_released()
        setup.rides_normally(gatt)


@both
def test_closing_the_page_while_control_is_requested_does_not_start(
    installation, gatt, kind
):
    gatt.hold[CONTROL] = hold = Hold()
    with installation(kind) as setup:
        with setup.ride() as ws:
            assert hold.reached.wait(WAIT)
            ws.close()
            time.sleep(0.15)
            hold.go.set()
            _until(lambda: gatt.log[-1:] == _LET_GO, "the disconnect")
        assert gatt.ops == [CONTROL, STOP]


# ------------------------------------------------- around the first target
def _in_turns(turns, call):
    """``call`` after so many turns of the running event loop."""
    if turns:
        asyncio.get_running_loop().call_soon(_in_turns, turns - 1, call)
    else:
        call()


def _stop_in_turns(gatt, op, turns):
    """Have the ride page stop ``turns`` after ``op`` is next written."""
    def written(sent):
        if sent == op:
            gatt.on_write = None
            _in_turns(turns, lambda: gatt.page._keep({"action": "stop"}))

    gatt.on_write = written


@pytest.fixture()
def page(monkeypatch, gatt):
    """Makes ``gatt.page`` the last ride's, and logs when it was stopped."""
    class Page(servermod._RidePage):
        def __init__(self, websocket):
            super().__init__(websocket)
            gatt.page = self

        def _keep(self, message):
            if message == {"action": "stop"}:
                gatt.log.append(("stopped",))
            super()._keep(message)

    monkeypatch.setattr(servermod, "_RidePage", Page)


@pytest.fixture()
def saved(monkeypatch):
    """The activities handed to be saved, one entry each."""
    calls, save = [], importer.save_ride_record

    def save_ride_record(**kwargs):
        calls.append(kwargs)
        return save(**kwargs)

    monkeypatch.setattr(importer, "save_ride_record", save_ride_record)
    return calls


def _only_let_go_after(log, end):
    """Nothing but a zero target and a stop is written after ``end``."""
    before, after = log[:log.index(end)], log[log.index(end) + 1:]
    writes = [entry for entry in after if entry[0] == "write"]
    assert all(
        entry in (("write", TARGET, 0), ("write", STOP)) for entry in writes
    ), log
    assert writes[-1:] == [("write", STOP)], log
    return before, after


def test_stop_at_any_moment_after_the_start_lets_no_target_out(
    installation, gatt, page, saved
):
    targeted = []
    with installation("local") as setup:
        for turns in range(60):
            gatt.log.clear()
            _stop_in_turns(gatt, START, turns)
            with setup.ride() as ws:
                told = [m["status"] for m in _drain_until_close(ws)]
            before, _after = _only_let_go_after(gatt.log, ("stopped",))
            targeted.append(any(entry[:2] == ("write", TARGET) for entry in before))
            if not targeted[-1]:
                assert told[-1] == "not_started", (turns, told)
            setup.is_released()
        setup.rides_normally(gatt)
    assert targeted == sorted(targeted) and set(targeted) == {False, True}
    assert saved == []


# ------------------------------------------------------------ during a ride
@pytest.fixture()
def pedals(monkeypatch, gatt):
    """A rider on the power meter, at ``gatt.watts``, in quick seconds."""
    gatt.watts = 200
    monkeypatch.setattr(
        devices.BleakPowerSource, "latest_power", lambda self: gatt.watts)
    monkeypatch.setattr(blemod, "SAMPLE_INTERVAL_S", 0.01)


def _wait_for(ws, **wanted):
    return _receive_until(
        ws, lambda m: all(m.get(k) == v for k, v in wanted.items()), str(wanted))


def _ride_and_turn_erg_off(ws, kind):
    _wait_for(ws, status="connected")
    if kind == "connector":  # where it starts out off
        ws.send_json({"action": "set_erg", "enabled": True})
        _wait_for(ws, status="erg", enabled=True)
    _wait_for(ws, status="running")
    ws.send_json({"action": "set_erg", "enabled": False})
    _wait_for(ws, status="erg", enabled=False)


@both
def test_stop_while_erg_is_turned_on_again_does_not_start_the_trainer(
    installation, gatt, page, pedals, saved, kind
):
    with installation(kind) as setup:
        with setup.ride(WITH_PEDALS) as ws:
            _ride_and_turn_erg_off(ws, kind)
            assert gatt.ops[-1] == STOP
            gatt.hold[CONTROL] = hold = Hold()
            ws.send_json({"action": "set_erg", "enabled": True})
            assert hold.reached.wait(WAIT)
            ws.send_json({"action": "stop"})
            time.sleep(0.15)
            hold.go.set()
            told = _drain_until_close(ws)
        _only_let_go_after(gatt.log, ("stopped",))
        assert told[-1]["status"] == "finished" and told[-1]["activity_id"]
        assert len(saved) == 1
        setup.is_released()
        gatt.watts = 0
        setup.rides_normally(gatt)


@both
def test_stop_while_a_paused_ride_resumes_does_not_start_the_trainer(
    installation, gatt, page, pedals, saved, kind
):
    """ERG is on here, and is armed again as the rider pedals on."""
    with installation(kind) as setup:
        with setup.ride(WITH_PEDALS) as ws:
            _wait_for(ws, status="connected")
            if kind == "connector":
                ws.send_json({"action": "set_erg", "enabled": True})
            _wait_for(ws, status="running", erg_enabled=True)
            gatt.watts = 0
            _wait_for(ws, status="paused")
            gatt.hold[CONTROL] = hold = Hold()
            gatt.watts = 200
            assert hold.reached.wait(WAIT)
            ws.send_json({"action": "stop"})
            time.sleep(0.15)
            hold.go.set()
            told = _drain_until_close(ws)
        _only_let_go_after(gatt.log, ("stopped",))
        assert told[-1]["status"] == "finished" and told[-1]["activity_id"]
        assert len(saved) == 1
        setup.is_released()


def test_a_connector_is_not_asked_for_what_is_called_off():
    async def scenario():
        asked = []

        async def call(method, params):
            asked.append(params["watts"])
            return {"enabled": True}

        trainer = remote_ble.RemoteTrainer(lambda: SimpleNamespace(call=call))
        await trainer.async_enable_erg(150, cancelled=lambda: False)
        await trainer.async_set_target_power(160, cancelled=lambda: False)
        for command in (trainer.async_enable_erg, trainer.async_set_target_power):
            with pytest.raises(asyncio.CancelledError):
                await command(170, cancelled=lambda: True)
        assert asked == [150, 160]

    asyncio.run(scenario())


@both
def test_stopping_with_erg_off_does_not_turn_it_on(
    installation, gatt, page, pedals, saved, kind
):
    with installation(kind) as setup:
        with setup.ride(WITH_PEDALS) as ws:
            _ride_and_turn_erg_off(ws, kind)
            ws.send_json({"action": "stop"})
            told = _drain_until_close(ws)
        _only_let_go_after(gatt.log, ("stopped",))
        assert told[-1]["status"] == "finished" and len(saved) == 1


class Line:
    """What a connector talks through, and goes on with after it has redialled."""

    def __init__(self, session):
        self.session, self.redialled = session, threading.Event()

    def send_text(self, text):
        self.session.send_text(text)

    def receive_text(self):
        session = self.session
        try:
            return session.receive_text()
        except Exception:  # replaced, or closed for good
            if not self.redialled.wait(1.0) or session is self.session:
                raise
            return self.session.receive_text()


@contextmanager
def _redialled(setup, line):
    """The connector's link is replaced: answers still to come are lost."""
    attached = setup.attached
    with setup.client.websocket_connect("/connector/ws", headers={
        "Authorization": f"Bearer {attached._token}", **attached.headers,
    }) as session:
        session.receive_json()
        line.session = session
        line.redialled.set()
        yield


def _written_after(log, end):
    return [entry[1:] for entry in log[log.index(end) + 1:]
            if entry[0] == "write"]


def _ride_with_erg(ws, kind):
    _wait_for(ws, status="connected")
    if kind != "local":
        ws.send_json({"action": "set_erg", "enabled": True})
    _wait_for(ws, status="running", erg_enabled=True)


@pytest.mark.parametrize("kind", ["connector", "older connector"])
@pytest.mark.parametrize("ending", ["stop", "page closed"])
def test_ending_a_ride_whose_erg_went_off_unseen_does_not_start_the_trainer(
    installation, gatt, page, pedals, saved, monkeypatch, kind, ending
):
    """The answer saying that ERG is off was lost with the connector's link."""
    lines = []

    class Redialling(conftest_connector.FakeConnector):
        def __init__(self, session, handlers):
            lines.append(Line(session))
            super().__init__(lines[0], handlers)

    monkeypatch.setattr(conftest_connector, "FakeConnector", Redialling)
    with installation(kind) as setup:
        with setup.ride(WITH_PEDALS) as ws:
            _ride_with_erg(ws, kind)
            gatt.results[TARGET] = 0x04
            gatt.hold[TARGET] = hold = Hold()
            assert hold.reached.wait(WAIT)
            monkeypatch.setattr(servermod, "RIDE_POLL_INTERVAL_S", 0.5)
            with _redialled(setup, lines[0]):
                trainer = setup.attached._ble_state.conn["trainer"]
                hold.go.set()
                _until(lambda: not trainer.erg_enabled, "ERG going off")
                del gatt.hold[TARGET], gatt.results[TARGET]
                gatt.log.append(("ended",))
                if ending == "stop":
                    ws.send_json({"action": "stop"})
                    told = _drain_until_close(ws)
                    assert told[-1]["status"] == "finished"
                else:
                    ws.close()
                _until(lambda: gatt.log[-1][0] == "disconnect", "the release")
                _until(lambda: len(saved) == 1, "the ride saved")
        # The release stops it once more.
        assert _written_after(gatt.log, ("ended",)) == [(STOP,), (STOP,)]


@pytest.mark.parametrize("kind", ["connector", "older connector"])
def test_a_ride_ended_by_an_unanswered_erg_off_does_not_start_the_trainer(
    installation, gatt, pedals, saved, kind
):
    """ERG is off, but the server gave up waiting to be told so."""
    answer, late = Hold(), threading.Event()
    with installation(kind) as setup:
        handlers = setup.handlers
        set_erg = handlers["ble.set_erg"]

        async def slow_to_say_off(**params):
            told = await set_erg(**params)
            if not params["enabled"] and not answer.reached.is_set():
                gatt.log.append(("off",))
                await answer()
            return told

        handlers["ble.set_erg"] = slow_to_say_off
        with setup.ride(WITH_PEDALS) as ws:
            _ride_with_erg(ws, kind)
            _receive_until(ws, lambda m: m.get("elapsed", 0) >= 1, "a second")
            session = connectorhub.get(setup.uid)
            resolve, session.peer._timeout = session.peer.resolve, 1.0

            def resolved(message):
                known = resolve(message)
                if answer.go.is_set():
                    late.set()
                return known

            session.peer.resolve = resolved
            ws.send_json({"action": "set_erg", "enabled": False})
            assert answer.reached.wait(WAIT)
            _drain_until_close(ws)
        assert connectorhub.get(setup.uid) is session  # the link never went
        assert not answer.go.is_set()
        # The release stops it once more.
        assert _written_after(gatt.log, ("off",)) == [(STOP,), (STOP,)]
        assert setup.calls[-1][0] == "ble.release"
        setup.is_released()
        assert len(saved) == 1
        ended = list(gatt.log)
        answer.go.set()
        assert late.wait(WAIT)
        time.sleep(0.1)
        assert gatt.log == ended and len(saved) == 1
        assert len(db.list_activities(setup.uid)) == 1
        session.peer._timeout = WAIT
        gatt.watts = 0
        setup.rides_normally(gatt)


@both
def test_stop_during_a_target_takes_the_load_off_before_the_stop(
    installation, gatt, page, pedals, saved, kind
):
    """A trainer that will not take a stop must not be left at that target."""
    with installation(kind) as setup:
        with setup.ride(WITH_PEDALS) as ws:
            _ride_with_erg(ws, kind)
            gatt.results[STOP] = 0x04
            gatt.hold[TARGET] = hold = Hold()
            assert hold.reached.wait(WAIT)
            ws.send_json({"action": "stop"})
            _until(lambda: ("stopped",) in gatt.log, "the stop")
            time.sleep(0.05)
            hold.go.set()
            told = _drain_until_close(ws)
        assert told[-1]["status"] == "finished" and len(saved) == 1
        _only_let_go_after(gatt.log, ("stopped",))
        assert _written_after(gatt.log, ("stopped",))[:2] == [(TARGET, 0), (STOP,)]
        setup.is_released()
        gatt.watts = 0
        setup.rides_normally(gatt)


@pytest.fixture()
def goal(monkeypatch):
    """The workout's target, for the test to change as the ride goes on."""
    goal = SimpleNamespace(watts=150)
    monkeypatch.setattr(
        servermod.RideController, "target_watts", lambda self, t: goal.watts)
    return goal


@pytest.mark.parametrize("kind", ["local", "connector", "older connector"])
def test_a_workout_can_step_down_to_zero_and_up_again(
    installation, gatt, page, pedals, saved, goal, kind
):
    with installation(kind) as setup:
        with setup.ride(WITH_PEDALS) as ws:
            _ride_with_erg(ws, kind)
            _until(lambda: gatt.targets.count(150) > 1, "a target")
            gatt.log.clear()
            for goal.watts in (0, 180):
                step = ("write", TARGET, goal.watts)
                _until(lambda: gatt.log.count(step) > 1, "the step")
            assert {entry[1] for entry in gatt.log if entry[0] == "write"} == {
                TARGET}
            ws.send_json({"action": "stop"})
            told = _drain_until_close(ws)
        assert all(m.get("erg_enabled", True) for m in told[:-1])
        assert not [m for m in told if m["status"] == "erg"]
        assert len(saved) == 1


@pytest.mark.parametrize("kind", ["connector", "older connector"])
def test_a_zero_step_turns_erg_on_again_if_it_went_off_unseen(
    installation, gatt, page, pedals, saved, goal, kind
):
    with installation(kind) as setup:
        set_erg, went_off = setup.handlers["ble.set_erg"], []

        async def goes_off_before_zero(**params):
            if params["watts"] == 0 and not went_off:
                went_off.append(True)
                gatt.log.clear()
                setup.attached._ble_state.conn["trainer"]._erg_enabled = False
            return await set_erg(**params)

        setup.handlers["ble.set_erg"] = goes_off_before_zero
        with setup.ride(WITH_PEDALS) as ws:
            _ride_with_erg(ws, kind)
            _until(lambda: gatt.targets.count(150) > 1, "a target")
            goal.watts = 0
            _until(lambda: gatt.targets.count(0) > 1, "the step to zero")
            goal.watts = 180
            _until(lambda: gatt.targets.count(180) > 1, "the step up")
            writes = [entry[1:] for entry in gatt.log if entry[0] == "write"]
            assert writes[:3] == [(CONTROL,), (START,), (TARGET, 0)]
            assert writes.count((CONTROL,)) == writes.count((START,)) == 1
            ws.send_json({"action": "stop"})
            told = _drain_until_close(ws)
        assert all(m.get("erg_enabled", True) for m in told[:-1])
        assert not [m for m in told if m["status"] == "erg"]
        # A target already on its way to the connector may still come first.
        unloaded = [(TARGET, 0)] if kind == "connector" else []
        ended = [*unloaded, (STOP,), (STOP,)]
        writes = [entry[1:] for entry in gatt.log if entry[0] == "write"]
        assert writes[-len(ended):] == ended
        assert writes.count((CONTROL,)) == writes.count((START,)) == 1
        assert len(saved) == 1


@pytest.mark.parametrize("ending", ["stop", "page closed"])
def test_a_ride_that_ends_as_erg_is_found_off_does_not_turn_it_on_again(
    installation, gatt, page, pedals, saved, goal, ending
):
    """The end and the answer that ERG is off arrive in the same moment."""
    held, answered = [], threading.Event()
    with installation("connector") as setup:
        set_erg, went_off = setup.handlers["ble.set_erg"], []

        async def goes_off_before_zero(**params):
            if params["watts"] == 0 and not went_off:
                went_off.append(True)
                setup.attached._ble_state.conn["trainer"]._erg_enabled = False
            return await set_erg(**params)

        setup.handlers["ble.set_erg"] = goes_off_before_zero
        with setup.ride(WITH_PEDALS) as ws:
            _ride_with_erg(ws, "connector")
            _receive_until(ws, lambda m: m.get("elapsed", 0) >= 1, "a second")
            peer, over = connectorhub.get(setup.uid).peer, gatt.page._over
            resolve, end = peer.resolve, over.set

            def hold_the_answer(message):
                if not held and (message.get("result") or {}).get("unarmed"):
                    held.append(message)
                    answered.set()
                    return True
                return resolve(message)

            def end_and_answer():
                end()
                if not any(entry == ("over",) for entry in gatt.log):
                    gatt.log.append(("over",))
                    setup.calls.clear()
                    resolve(held[0])

            peer.resolve, over.set = hold_the_answer, end_and_answer
            goal.watts = 0
            assert answered.wait(WAIT)
            if ending == "stop":
                ws.send_json({"action": "stop"})
                told = _drain_until_close(ws)
                assert told[-1]["status"] == "finished"
            else:
                ws.close()
                _until(lambda: gatt.log[-1][0] == "disconnect"
                       and not transfergate.is_recording(setup.uid),
                       "the release")
        assert [params["enabled"] and params["force_rearm"]
                for method, params in setup.calls
                if method == "ble.set_erg"] == [False, False]
        assert _written_after(gatt.log, ("over",)) == [(STOP,), (STOP,)]
        setup.is_released()
        assert len(saved) == 1


def test_a_target_that_hangs_does_not_keep_the_stop_from_an_idle_trainer(
    installation, gatt, page, pedals, saved
):
    with installation("connector") as setup:
        with setup.ride(WITH_PEDALS) as ws:
            _ride_and_turn_erg_off(ws, "connector")
            gatt.hold[("write", TARGET)] = Hold()
            ws.send_json({"action": "stop"})
            _drain_until_close(ws)
        assert _written_after(gatt.log, ("stopped",)) == [(STOP,), (STOP,)]
        setup.is_released()
        assert len(saved) == 1


def test_an_older_connector_is_sent_only_the_stop(
    installation, gatt, page, pedals, saved
):
    """It would start a trainer whose ERG is off to give it a zero target."""
    with installation("older connector") as setup:
        with setup.ride(WITH_PEDALS) as ws:
            _ride_with_erg(ws, "older connector")
            ws.send_json({"action": "stop"})
            _drain_until_close(ws)
        written = _written_after(gatt.log, ("stopped",))
        assert (CONTROL,) not in written and (START,) not in written
        assert written[-2:] == [(STOP,), (STOP,)] and (TARGET, 0) not in written
        assert {"enabled": True, "watts": 0, "force_rearm": False} not in [
            params for _method, params in setup.calls]
        setup.is_released()


@pytest.mark.parametrize("rearmed_by", ["the rider", "pedalling again"])
def test_stop_at_any_moment_of_a_rearm_ends_and_saves_the_ride(
    installation, gatt, page, pedals, saved, rearmed_by
):
    with installation("local") as setup:
        for turns in range(40):
            gatt.log.clear()
            gatt.watts = 200
            with setup.ride(WITH_PEDALS) as ws:
                if rearmed_by == "the rider":
                    _ride_and_turn_erg_off(ws, "local")
                    _stop_in_turns(gatt, CONTROL, turns)
                    ws.send_json({"action": "set_erg", "enabled": True})
                else:
                    _wait_for(ws, status="running")
                    gatt.watts = 0
                    _wait_for(ws, status="paused")
                    _stop_in_turns(gatt, CONTROL, turns)
                    gatt.watts = 200
                told = _drain_until_close(ws)
            _only_let_go_after(gatt.log, ("stopped",))
            assert told[-1]["status"] == "finished", (turns, told[-1])
            assert len(saved) == turns + 1
            setup.is_released()


@both
def test_closing_the_page_while_erg_is_turned_on_again_saves_the_ride(
    installation, gatt, pedals, saved, kind
):
    with installation(kind) as setup:
        with setup.ride(WITH_PEDALS) as ws:
            _ride_and_turn_erg_off(ws, kind)
            gatt.hold[CONTROL] = hold = Hold()
            written = len(gatt.ops)
            ws.send_json({"action": "set_erg", "enabled": True})
            assert hold.reached.wait(WAIT)
            ws.close()
            time.sleep(0.15)
            hold.go.set()
            _until(lambda: not transfergate.is_recording(setup.uid)
                   and gatt.log[-1][0] == "disconnect", "the release")
        assert START not in gatt.ops[written:] and gatt.ops[-1] == STOP
        _until(lambda: len(saved) == 1, "the ride saved")


@both
def test_erg_and_pauses_work_in_a_ride_that_saves_one_activity(
    installation, gatt, pedals, saved, kind
):
    with installation(kind) as setup:
        with setup.ride(WITH_PEDALS) as ws:
            _ride_and_turn_erg_off(ws, kind)
            began = len(gatt.ops)
            ws.send_json({"action": "set_erg", "enabled": True})
            _wait_for(ws, status="erg", enabled=True)
            assert gatt.ops[began:began + 3] == [CONTROL, START, TARGET]
            gatt.watts = 0
            _wait_for(ws, status="paused")
            began = len(gatt.ops)
            gatt.watts = 200
            _wait_for(ws, status="running", erg_enabled=True)
            _until(lambda: TARGET in gatt.ops[began:], "a target")
            assert CONTROL in gatt.ops[began:] and START in gatt.ops[began:]
            assert gatt.targets[-1] > 0
            ws.send_json({"action": "stop"})
            told = _drain_until_close(ws)
        assert told[-1]["status"] == "finished" and told[-1]["activity_id"]
        assert gatt.ops[-1] == STOP
        assert len(saved) == 1
        assert [a["id"] for a in db.list_activities(setup.uid)] == [
            told[-1]["activity_id"]]
        setup.is_released()


def test_whatever_cancels_a_ride_tells_its_work_first():
    """Not only the page: the server may cancel the ride's own task."""
    async def scenario():
        page, seen, begun = servermod._RidePage(None), [], asyncio.Event()

        async def work():
            begun.set()
            try:
                await asyncio.sleep(WAIT)
            except asyncio.CancelledError:
                seen.append(page.is_over())

        assert not page.is_over()
        ride = asyncio.create_task(page.unless_over(work()))
        await begun.wait()
        ride.cancel()
        with pytest.raises(asyncio.CancelledError):
            await ride
        assert seen == [True]
        assert not servermod._RidePage(None).is_over()

    asyncio.run(scenario())


@both
def test_stop_while_control_is_requested_stops_without_starting(
    installation, gatt, kind
):
    """The answer is waited for: a busy trainer may refuse the stop."""
    gatt.hold[CONTROL] = hold = Hold()
    with installation(kind) as setup:
        _stop_at(setup, hold)
        assert gatt.log == [
            ("connect", TRAINER), ("write", CONTROL), ("answer", CONTROL),
            ("write", STOP), ("answer", STOP)] + _LET_GO
        setup.is_released()
        setup.rides_normally(gatt)


@both
def test_stop_while_the_trainer_is_started_stops_it_again(installation, gatt, kind):
    gatt.hold[START] = hold = Hold()
    with installation(kind) as setup:
        _stop_at(setup, hold)
        assert gatt.ops == [CONTROL, START, STOP]
        assert gatt.log.index(("answer", START)) < gatt.log.index(("write", STOP))
        assert gatt.log[-1:] == _LET_GO
        setup.is_released()


@both
def test_stop_does_not_wait_long_for_a_trainer_that_never_answers(
    installation, gatt, kind
):
    gatt.hold[CONTROL] = hold = Hold()
    with installation(kind) as setup:
        began = time.monotonic()
        _stop_at(setup, hold, let_go=False)
        assert time.monotonic() - began < 8.0
        assert START not in gatt.ops and gatt.ops[-1] == STOP
        setup.is_released()
        setup.rides_normally(gatt)


@pytest.mark.parametrize("kind", ["local", "connector", "older connector"])
def test_a_ride_takes_control_starts_and_gets_targets(installation, gatt, kind):
    with installation(kind) as setup:
        setup.rides_normally(gatt)
        methods = [method for method, _ in setup.calls]
        params = dict(setup.calls).get("ble.connect", {})
        assert ("ble.prepare" in methods) == (kind == "connector")
        assert params.get("prepare", True) is (kind != "connector")


def test_an_older_connector_commands_the_trainer_but_is_told_to_let_go(
    installation, gatt
):
    """The limitation rpc.PREPARES_HEADER describes: it cannot be asked to wait."""
    gatt.hold["connect"] = hold = Hold()
    with installation("older connector") as setup:
        _stop_at(setup, hold)
        assert gatt.ops == [CONTROL, START, STOP]
        assert gatt.log[-1:] == _LET_GO
        setup.is_released()


@pytest.mark.parametrize("kind", ["local", "connector", "older connector"])
@pytest.mark.parametrize("refused", [CONTROL, START])
def test_a_trainer_that_refuses_leaves_a_ride_without_erg(
    installation, gatt, kind, refused
):
    gatt.results[refused] = 0x05
    with installation(kind) as setup:
        with setup.ride(WITH_PEDALS) as ws:
            told = _receive_until(
                ws, lambda m: m["status"] in ("connected", "error"), "an answer")
            ws.send_json({"action": "stop"})
            _drain_until_close(ws)
        assert told["status"] == "connected"
        assert told["erg_available"] is told["erg_enabled"] is False
        assert "trainer" not in told["devices"] and told["devices"]["power"]
        warning, = told["warnings"]
        assert "rainer" in warning
        assert TARGET not in gatt.ops
        setup.is_released()

        with setup.ride() as ws:  # and with nothing else, no ride
            error = _drain_until_close(ws)[-1]
        assert error["status"] == "error"
        assert "No selected power meter or FTMS trainer" in error["error"]
        setup.is_released()
        setup.rides_normally(gatt)


# ------------------------------------------------------------ devices, alone
_SELECTED = {"trainer": [TRAINER], "power": [PEDALS]}


def _comparable(conn):
    return {
        "errors": conn["errors"], "names": conn["names"],
        "roles": {a: sorted(b["roles"]) for a, b in conn["bindings"].items()},
        "clients": (len(conn["clients"]), sorted(conn["clients_by_address"])),
        "trainer": conn["trainer"] and (
            conn["trainer"].erg_available, conn["trainer"].erg_enabled),
        "power": conn["power_source"] is not None,
    }


@pytest.mark.parametrize("selected", [
    _SELECTED, {"trainer": [TRAINER]}, {"power": [PEDALS]},
    {"trainer": [TRAINER], "power": [TRAINER]},
])
@pytest.mark.parametrize("result", [0x01, 0x05])
def test_preparing_separately_ends_the_same_as_at_once(gatt, selected, result):
    gatt.results[CONTROL] = result

    async def separately():
        conn = await devices.connect_sensors(selected=selected, prepare=False)
        assert gatt.ops == [] and conn["errors"] == []
        await devices.prepare_trainer(conn)
        ops = list(gatt.ops)
        await devices.prepare_trainer(conn)
        assert gatt.ops == ops  # only once
        return conn

    apart, ops = asyncio.run(separately()), list(gatt.ops)
    gatt.ops.clear()
    at_once = asyncio.run(devices.connect_sensors(selected=selected))
    assert _comparable(apart) == _comparable(at_once)
    assert ops == gatt.ops


@pytest.mark.parametrize("when, sent", [
    ("notify", []), ("as the write begins", []), (CONTROL, [CONTROL]),
    (START, [CONTROL, START]), (None, [CONTROL, START, TARGET]),
])
def test_no_command_follows_a_cancellation_nothing_delivered(gatt, when, sent):
    """Each command asks for itself; the stop that cleans up does not."""
    async def scenario():
        over = asyncio.Event()

        async def end():
            if when == "as the write begins":
                asyncio.get_running_loop().call_soon(over.set)
            else:
                over.set()

        gatt.hold["notify" if when == "as the write begins" else when] = end
        trainer = devices.BleakTrainer(gatt.client(TRAINER))
        arming = trainer.async_enable_erg(200, over.is_set)
        if when is None:
            await arming
        else:
            with pytest.raises(asyncio.CancelledError):
                await arming
            assert not trainer.erg_enabled
        assert gatt.ops == sent
        assert trainer._pending_op is None and trainer._pending_response is None
        await trainer.async_stop()
        assert gatt.ops == sent + ([STOP] if sent else [])

    asyncio.run(scenario())


@pytest.mark.parametrize("stop", ["answered", "unanswered", "fails"])
def test_a_connect_called_off_after_the_start_stops_the_trainer(
    gatt, monkeypatch, stop
):
    """Here while the next sensor connects. What ended it is still what it says."""
    monkeypatch.setattr(devices, "STOP_LIMIT_S", 0.05)
    gatt.hold[(PEDALS, "connect")] = hold = Hold()
    if stop == "unanswered":
        gatt.hold[STOP] = Hold()

    def written(op):
        if op == STOP and stop == "fails":
            raise OSError("the link is gone")

    gatt.on_write = written

    async def scenario():
        connecting = asyncio.create_task(
            devices.connect_sensors(selected=_SELECTED))
        while not hold.reached.is_set():
            await asyncio.sleep(0.002)
        assert gatt.ops == [CONTROL, START]
        began = asyncio.get_running_loop().time()
        connecting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await connecting
        assert asyncio.get_running_loop().time() - began < 0.5
        assert gatt.ops == [CONTROL, START, STOP]
        assert gatt.log[-1:] == _LET_GO
        gatt.hold.get(STOP, hold).go.set()

    asyncio.run(scenario())


def test_a_second_cancellation_does_not_interrupt_the_disconnect(gatt):
    """One can be on its way when ``cancelled`` has already ended the connect."""
    gatt.hold["disconnect"] = hold = Hold()

    async def scenario():
        connecting = asyncio.create_task(devices.connect_sensors(
            selected={"trainer": [TRAINER]}, cancelled=lambda: True))
        while not hold.reached.is_set():
            await asyncio.sleep(0.002)
        connecting.cancel()
        await asyncio.sleep(0.02)
        hold.go.set()
        with pytest.raises(asyncio.CancelledError):
            await connecting
        assert gatt.log == [("connect", TRAINER)] + _LET_GO

    asyncio.run(scenario())


def test_a_trainer_that_hangs_is_given_up_on(gatt, monkeypatch):
    monkeypatch.setattr(devices, "PREPARE_LIMIT_S", 0.05)
    gatt.hold["notify"] = Hold()

    async def scenario():
        conn = await devices.connect_sensors(
            selected={"trainer": [TRAINER]}, prepare=False)
        await asyncio.wait_for(devices.prepare_trainer(conn), 5.0)
        return conn

    conn = asyncio.run(scenario())
    assert conn["errors"] == [
        "Could not set up trainer sensor TRAINER (TRAINER): it did not answer"]
    assert conn["trainer"] is None and conn["clients"] == []
    assert gatt.log[-1:] == _LET_GO


# ---------------------------------------------------- the connector, alone
def _handlers(tmp_path, monkeypatch, scenario):
    async def main():
        monkeypatch.setattr(blemod, "bledevices", devices)
        state = BleState(buffer=RideBuffer(str(tmp_path / "b.jsonl")))

        async def send_event(event, **fields):
            pass

        try:
            await scenario(state, build_ble_handlers(state, send_event))
        finally:
            await state.teardown()

    asyncio.run(asyncio.wait_for(main(), WAIT))


_BEGIN = {"selected": {"trainer": [TRAINER]}, "name": "Ride", "ftp": 200.0,
          "started_at": "2026-09-01T10:00:00"}


def test_an_older_server_still_gets_a_prepared_trainer(tmp_path, monkeypatch, gatt):
    """It sends no ``prepare``, and never calls ble.prepare."""
    async def scenario(state, handlers):
        made = await handlers["ble.connect"](timeout=6.0, **_BEGIN)
        assert made["errors"] == [] and made["devices"][0]["roles"] == ["trainer"]
        assert gatt.ops == [CONTROL, START]
        armed = await handlers["ble.set_erg"](
            enabled=True, watts=200, force_rearm=False)
        assert armed == {"available": True, "enabled": True, "error": None}
        assert gatt.ops == [CONTROL, START, TARGET]

    _handlers(tmp_path, monkeypatch, scenario)


def test_a_connector_says_it_can_leave_the_trainer_alone(monkeypatch):
    from wattracker_connector import client as clientmod
    from wattracker_connector.handlers import ConnectorConfig

    sent = {}

    class Refused(Exception):
        pass

    def connect(url, additional_headers=None, **_kw):
        sent.update(additional_headers)
        raise Refused

    connector = clientmod.Connector("http://server.example", "t", ConnectorConfig())
    with pytest.raises(Refused):
        asyncio.run(connector._connected_session(
            SimpleNamespace(connect=connect), "ws://server.example"))
    assert sent["X-Wattracker-Prepares"] == "1"


@pytest.mark.parametrize("ending", ["release", "link lost", "new connect"])
def test_whatever_ends_a_connect_ends_preparing_too(
    tmp_path, monkeypatch, gatt, ending
):
    gatt.hold[CONTROL] = hold = Hold()

    async def scenario(state, handlers):
        await handlers["ble.connect"](prepare=False, **_BEGIN)
        assert state.riding and gatt.ops == []
        preparing = asyncio.create_task(handlers["ble.prepare"]())
        while not hold.reached.is_set():
            await asyncio.sleep(0.002)
        if ending == "release":
            over = handlers["ble.release"]()
        elif ending == "link lost":
            over = state.detach()
        else:
            over = handlers["ble.connect"](
                prepare=False, **{**_BEGIN, "name": "Second"})
        over = asyncio.create_task(over)
        await asyncio.sleep(0.02)
        hold.go.set()
        with pytest.raises(RuntimeError, match="cancelled"):
            await preparing
        await over
        assert gatt.ops == [CONTROL, STOP]
        assert not state.radio.locked()
        if ending == "new connect":
            assert state.ride["name"] == "Second" and state.buffer.recording
        else:
            # Nothing of a ride that never began is left to be uploaded.
            assert not state.riding and state.buffer.load() is None

    _handlers(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("older_server", [False, True])
@pytest.mark.parametrize("ending", [
    "release", "link lost", "new connect", "time limit", "cancelled"])
def test_preparing_that_outlives_its_end_commands_nothing(
    tmp_path, monkeypatch, gatt, ending, older_server
):
    """An older server has ble.connect prepare the trainer as well."""
    gatt.hold["notify"] = hold = Swallowing()
    if ending == "time limit":
        monkeypatch.setattr(blemod, "RADIO_LIMIT_S", 0.1)

    async def scenario(state, handlers):
        if older_server:
            preparing = handlers["ble.connect"](**_BEGIN)
        else:
            await handlers["ble.connect"](prepare=False, **_BEGIN)
            preparing = handlers["ble.prepare"]()
        preparing = asyncio.create_task(preparing)
        while not hold.reached.is_set():
            await asyncio.sleep(0.002)
        if ending == "release":
            await handlers["ble.release"]()
        elif ending == "link lost":
            await state.detach()
        elif ending == "new connect":
            await handlers["ble.connect"](
                prepare=False, **{**_BEGIN, "name": "Second"})
        elif ending == "cancelled":
            preparing.cancel()
        with pytest.raises((RuntimeError, asyncio.CancelledError)):
            await preparing
        await asyncio.sleep(0.05)
        assert hold.cancelled and gatt.ops == []
        assert not state.radio.locked()
        gatt.hold.clear()
        if ending != "new connect":
            await handlers["ble.release"]()
            assert gatt.ops == [] and gatt.log[-1:] == _LET_GO
            assert state.conn is None and state.buffer.load() is None
            await handlers["ble.connect"](prepare=False, **_BEGIN)
        assert state.riding and gatt.ops == []
        await handlers["ble.prepare"]()  # the next ride is its own
        assert gatt.ops == [CONTROL, START]

    _handlers(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("ending", ["release", "link lost", "new connect"])
def test_a_connect_that_prepares_always_stops_what_it_commanded(
    tmp_path, monkeypatch, gatt, ending
):
    """As an older server asks for it, and ended at any moment."""
    async def scenario(state, handlers):
        started = []
        for turns in range(60):
            gatt.log.clear()
            end = asyncio.Event()

            def ended():
                gatt.log.append(("ended",))
                end.set()

            def written(op):
                if op == CONTROL:
                    gatt.on_write = None
                    _in_turns(turns, ended)

            gatt.on_write = written
            connecting = asyncio.create_task(handlers["ble.connect"](**_BEGIN))
            await end.wait()
            if ending == "release":
                await handlers["ble.release"]()
            elif ending == "link lost":
                await state.detach()
            else:
                await handlers["ble.connect"](prepare=False, **_BEGIN)
            await asyncio.gather(connecting, return_exceptions=True)
            await handlers["ble.release"]()
            writes = [
                entry[1] for entry in gatt.log[:gatt.log.index(_LET_GO[0])]
                if entry[0] == "write"]
            assert writes in ([CONTROL, STOP], [CONTROL, START, STOP]), gatt.log
            started.append(START in writes)
            assert state.conn is None and not state.radio.locked()
        assert set(started) == {False, True}

    _handlers(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("in_time", [True, False])
@pytest.mark.parametrize("slow", ["connect", "disconnect"])
def test_a_connect_left_behind_does_not_stop_the_next_rides_trainer(
    tmp_path, monkeypatch, gatt, slow, in_time
):
    """An older server's, still on its second sensor as the next one arrives."""
    if not in_time:
        monkeypatch.setattr(blemod, "CANCEL_LIMIT_S", 0.05)
    connect = Reluctant() if slow == "connect" else Hold()
    gatt.hold[(PEDALS, "connect")] = connect
    if slow == "disconnect":
        gatt.hold[(PEDALS, "disconnect")] = Hold()
    last = gatt.hold[(PEDALS, slow)]
    first = {**_BEGIN, "selected": _SELECTED}

    async def scenario(state, handlers):
        left = asyncio.create_task(handlers["ble.connect"](**first))
        while not connect.reached.is_set():
            await asyncio.sleep(0.002)
        assert gatt.ops == [CONTROL, START]
        following = asyncio.create_task(handlers["ble.connect"](**_BEGIN))
        await asyncio.sleep(0.01)
        if in_time:
            last.go.set()
        await following
        armed = await handlers["ble.set_erg"](enabled=True, watts=150)
        assert armed["enabled"] is True
        last.go.set()
        with pytest.raises(RuntimeError, match="cancelled"):
            await left
        while _LET_GO[0] not in gatt.log:
            await asyncio.sleep(0.002)
        await asyncio.sleep(0.02)
        stopped = [STOP] if in_time else []
        assert gatt.ops == [CONTROL, START, *stopped, CONTROL, START, TARGET]
        assert gatt.targets == [150] and state.conn["trainer"].erg_enabled
        if in_time:
            assert gatt.log.index(("write", STOP)) < gatt.log.index(_LET_GO[0])

    _handlers(tmp_path, monkeypatch, scenario)


def test_a_zero_target_never_starts_the_trainer(tmp_path, monkeypatch, gatt):
    """Nor lets an arming go on, whenever in it the target arrives."""
    async def scenario(state, handlers):
        armed = []
        zero = {"enabled": True, "watts": 0, "force_rearm": False}
        for turns in range(40):
            await handlers["ble.connect"](prepare=False, **_BEGIN)
            await handlers["ble.prepare"]()
            await handlers["ble.set_erg"](enabled=False)
            gatt.ops.clear()
            told = await handlers["ble.set_erg"](**zero)
            assert told["enabled"] is False and told["unarmed"] is True
            assert gatt.ops == []
            gatt.log.clear()
            end = asyncio.Event()
            gatt.on_write = lambda op: (
                op == CONTROL and _in_turns(turns, end.set))
            arming = asyncio.create_task(
                handlers["ble.set_erg"](enabled=True, watts=150))
            await end.wait()
            gatt.on_write = None
            gatt.log.append(("ended",))
            unarmed = (await handlers["ble.set_erg"](**zero)).get("unarmed")
            await arming
            assert _written_after(gatt.log, ("ended",)) == (
                [] if unarmed else [(TARGET, 0)]), turns
            armed.append(not unarmed)
            # Asked for as an arming, it is one.
            gatt.ops.clear()
            told = await handlers["ble.set_erg"](**{**zero, "force_rearm": True})
            assert told["enabled"] is True
            assert gatt.ops == [CONTROL, START, TARGET]
        assert set(armed) == {False, True}

    _handlers(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("ending", ["off", "release"])
def test_turning_erg_off_calls_off_turning_it_on(
    tmp_path, monkeypatch, gatt, ending
):
    async def scenario(state, handlers):
        targeted = []
        for turns in range(40):
            await handlers["ble.connect"](prepare=False, **_BEGIN)
            await handlers["ble.prepare"]()
            await handlers["ble.set_erg"](enabled=False)
            gatt.log.clear()
            end = asyncio.Event()
            gatt.on_write = lambda op: (
                op == CONTROL and _in_turns(turns, end.set))
            arming = asyncio.create_task(
                handlers["ble.set_erg"](enabled=True, watts=150))
            await end.wait()
            gatt.on_write = None
            gatt.log.append(("ended",))
            if ending == "off":
                off = await handlers["ble.set_erg"](enabled=False)
                assert off["error"] is None and off["enabled"] is False
            else:
                await handlers["ble.release"]()
            told = await arming
            before, _after = _only_let_go_after(gatt.log, ("ended",))
            targeted.append(("write", TARGET, 150) in before)
            if not targeted[-1]:
                assert told["error"] and told["enabled"] is False
            if ending == "off":  # and it can be turned on again
                gatt.ops.clear()
                told = await handlers["ble.set_erg"](enabled=True, watts=150)
                assert told["error"] is None and told["enabled"] is True
                assert gatt.ops == [CONTROL, START, TARGET]
        assert set(targeted) == {False, True}

    _handlers(tmp_path, monkeypatch, scenario)


def test_preparing_has_only_the_time_the_connect_left(tmp_path, monkeypatch, gatt):
    monkeypatch.setattr(blemod, "RADIO_LIMIT_S", 0.3)
    gatt.hold["notify"] = Hold()

    async def scenario(state, handlers):
        began = asyncio.get_running_loop().time()
        await handlers["ble.connect"](prepare=False, **_BEGIN)
        await asyncio.sleep(0.2)
        with pytest.raises(RuntimeError, match="restart the connector"):
            await handlers["ble.prepare"]()
        assert asyncio.get_running_loop().time() - began < 0.45
        assert not state.radio.locked()
        await handlers["ble.release"]()
        assert gatt.ops == [] and state.conn is None

    _handlers(tmp_path, monkeypatch, scenario)


def test_there_is_nothing_to_prepare_without_a_connection(
    tmp_path, monkeypatch, gatt
):
    async def scenario(state, handlers):
        with pytest.raises(RuntimeError, match="cancelled"):
            await handlers["ble.prepare"]()
        await handlers["ble.connect"](prepare=False, **_BEGIN)
        await handlers["ble.release"]()
        with pytest.raises(RuntimeError, match="cancelled"):
            await handlers["ble.prepare"]()
        assert gatt.ops == []

    _handlers(tmp_path, monkeypatch, scenario)


def test_a_connector_that_never_answers_a_prepare_does_not_hold_the_ride(
    installation, gatt, monkeypatch
):
    """The server's own limit covers the connect and the prepare together."""
    monkeypatch.setattr(remote_ble, "_CONNECT_TIMEOUT_S", 0.5)
    gatt.hold["notify"] = Hold()
    with installation("connector") as setup:
        with setup.ride() as ws:
            error = _drain_until_close(ws)[-1]
        assert error == {"status": "error", "error": transfergate.RADIO_SILENT}
        assert gatt.ops == []
        setup.is_released()
        monkeypatch.setattr(remote_ble, "_CONNECT_TIMEOUT_S", 60.0)
        setup.rides_normally(gatt)
