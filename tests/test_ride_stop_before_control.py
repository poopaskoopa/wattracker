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
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from wattracker import connectorhub, db, transfergate  # noqa: E402
from wattracker import server as servermod  # noqa: E402
from wattracker.backend import remote_ble  # noqa: E402
from wattracker.ble import devices  # noqa: E402
from wattracker.server import create_app  # noqa: E402
from wattracker_connector import ble_handlers as blemod  # noqa: E402
from wattracker_connector.ble_handlers import BleState, build_ble_handlers  # noqa: E402
from wattracker_connector.buffer import RideBuffer  # noqa: E402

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


class Gatt:
    """The Bluetooth stack: one trainer, one power meter, and what was written."""

    def __init__(self):
        self.ops, self.targets, self.log = [], [], []
        self.results = {}
        self.hold = {}  # "connect", "notify" or an op, whose answer is held

    def client(self, address):
        gatt = self

        class Client:
            services = None

            async def _held(self, what):
                if address == TRAINER and what in gatt.hold:
                    await gatt.hold[what]()

            async def connect(self):
                await self._held("connect")
                gatt.log.append(("connect", address))

            async def disconnect(self):
                gatt.log.append(("disconnect", address))

            async def start_notify(self, char, callback):
                await self._held("notify")
                self.callback = callback

            async def write_gatt_char(self, char, data, response=False):
                op = data[0]
                gatt.ops.append(op)
                gatt.log.append(("write", op))
                if op == TARGET:
                    gatt.targets.append(int.from_bytes(data[1:3], "little"))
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
            for method in [m for m in connector._handlers if m[:4] == "ble."]:
                self._watch(connector._handlers, method)
        return self

    def __exit__(self, *exc):
        if self.attached is not None:
            self.attached.__exit__(*exc)

    @staticmethod
    def _age(handlers):
        """The handlers of a connector from before ble.prepare."""
        connect = handlers["ble.connect"]

        async def older(timeout=6.0, selected=None, started_at=None,
                        name="Ride", ftp=0.0, workout_id=None):
            return await connect(timeout, selected, started_at, name, ftp,
                                 workout_id)

        handlers["ble.connect"] = older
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
