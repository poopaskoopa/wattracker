"""BLE, on the machine that actually has the radio.

The server owns the workout and the state machine; this end owns the hardware.
So the split is deliberately lopsided: everything here is either "talk to a
device" or "tell the server what the device said". No decisions.

While a ride is connected this pushes one ``ble.sample`` event per second -
power, cadence, heart rate - which is the entire upstream data plane. The
server's ``RideController`` consumes those three scalars exactly as it would
from a local radio.
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
from typing import Callable, Dict, List, Optional

from wattracker.ble import devices as bledevices

from .buffer import RideStore

log = logging.getLogger(__name__)

# Matches the server's RIDE_POLL_INTERVAL_S. Sampling faster would just send
# frames the controller throws away; slower and its 3s staleness window starts
# biting during normal operation.
SAMPLE_INTERVAL_S = 1.0

# How long a ride nobody is driving may sit at zero power before this end ends
# it on its own. Matches the server's RIDE_INACTIVITY_TIMEOUT_S, and exists for
# the case holding the trainer across a reconnect would otherwise create: a
# server that never comes back at all. While the rider keeps pedalling the ride
# keeps recording however long the outage runs - it is stopping that ends it,
# which is the same rule they are used to.
UNATTENDED_IDLE_S = 300.0

# Any Bluetooth call can fail to return at all, and then it must cost the rider
# one attempt, not every ride until this process is restarted. So nothing waits
# for one without a limit, and one that outstays it is left behind.
#
# From a connect or scan arriving to its answer. The server stops listening at
# 60s, so nothing slower would have been of use to it. Four sensors that each
# need a second try still fit. A connect and the ble.prepare that follows it
# share this, as they were one request once.
RADIO_LIMIT_S = 55.0
# How long a call that was cancelled may take to stop.
CANCEL_LIMIT_S = 2.0
# How long the trainer may take to accept a stop, and then how long all devices
# together may take to disconnect. Each normally takes a second or two.
LET_GO_LIMIT_S = 5.0
_NO_ANSWER = (
    "Bluetooth did not answer. Try again in a moment, and if this keeps "
    "happening, restart the connector."
)
_NO_COPY = (
    "The connector could not keep its own copy of this ride{why}. The ride is "
    "saved as usual, but seconds ridden while the connector is offline will be "
    "missing."
)


class BleState:
    """The one live BLE connection this connector is holding, if any."""

    def __init__(self, store: Optional[RideStore] = None) -> None:
        self.conn: Optional[dict] = None
        self.sampler: Optional[asyncio.Task] = None
        # Every sample is written here as well as sent, so a dropped link -
        # or a killed process - costs seconds of a ride rather than all of it.
        # Each ride has its own; this is the current one's, or the last one's.
        self.store = store or RideStore()
        self.buffer = self.store.new_ride()
        # Called when the radio has become free, and rides may be uploaded.
        self.on_free: Callable[[], None] = lambda: None
        # The ride the server started and has not yet ended, if any. It
        # deliberately outlives the socket: see ``detach``.
        self.ride: Optional[dict] = None
        # Whether a server is currently driving this ride. False from the
        # moment the socket drops until one asks for the samples it missed.
        self.claimed = False
        # One request at a time may use the adapter or let go of it, and each
        # holds this for a limited time only. Whatever arrives while a connect
        # is under way also outdates it: see ``outdate``.
        self.radio = asyncio.Lock()
        self.attempt = 0
        # How often ``use_radio`` has ended. Work it left behind can tell by
        # this that the radio may be somebody else's by now.
        self.turns = 0
        self.began = 0.0  # when the connect that made ``conn`` arrived
        self._outdated: Optional[asyncio.Future] = None
        # How often the server has turned ERG off, or asked for a bare 0 W.
        # Doing so calls off turning it on, if that is still under way.
        self.disarmed = 0
        # Connections nobody wanted by the time they were made. They wait here
        # for the next time the radio is let go of: a trainer cannot be told to
        # stop on one connection without stopping the ride on another.
        self._unwanted: List[dict] = []
        self._tasks: set = set()  # the loop keeps no hold on its tasks

    @property
    def riding(self) -> bool:
        return self.ride is not None

    @contextlib.asynccontextmanager
    async def turn(self):
        """Have ``radio``, and afterwards see to the rides that wait for it."""
        try:
            async with self.radio:
                yield
        finally:
            self.on_free()

    def outdate(self) -> int:
        """Call off a connect or scan under way. The number of the new attempt.

        It is cancelled, and whatever it connects even so is let go of: only
        the newest request may start a ride.
        """
        self.attempt += 1
        if self._outdated is not None and not self._outdated.done():
            self._outdated.set_result(None)
        return self.attempt

    async def use_radio(self, work, began: float):
        """``await work``, until ``RADIO_LIMIT_S`` after ``began`` or outdated.

        Call with ``radio`` held. Raises, soon, if there is no result by then,
        even if ``work`` cannot be cancelled. ``attempt`` has moved on before
        ``work`` is cancelled, whatever the reason, so work that outlives that
        can tell.
        """
        def call_off() -> None:
            if not outdated.done():
                self.attempt += 1
            task.cancel()

        loop = asyncio.get_running_loop()
        outdated = self._outdated = loop.create_future()
        task = asyncio.ensure_future(work)
        try:
            await asyncio.wait(
                {task, outdated}, return_when=asyncio.FIRST_COMPLETED,
                timeout=max(0.0, began + RADIO_LIMIT_S - loop.time()),
            )
            if not task.done():
                call_off()
                await asyncio.wait({task}, timeout=CANCEL_LIMIT_S)
            if task.done() and not task.cancelled() and not outdated.done():
                return task.result()
        except asyncio.CancelledError:
            call_off()
            outdated.cancel()
            raise
        finally:
            self.turns += 1
            self._outdated = None
            if not task.done() or outdated.done():
                self._tasks.add(task)
                task.add_done_callback(self._ended_unwanted)
        if outdated.done():
            raise RuntimeError("the connection was cancelled")
        log.warning("a Bluetooth call did not return; going on without it")
        raise RuntimeError(_NO_ANSWER)

    def _ended_unwanted(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if task.cancelled() or task.exception() is not None:
            return
        if isinstance(task.result(), dict):  # not a scan
            self._unwanted.append(task.result())
            self._spawn(self._drop_unwanted())

    def _spawn(self, work) -> asyncio.Task:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _drop_unwanted(self) -> None:
        async with self.turn():
            if self.conn is None:
                await self._let_go()

    async def detach(self) -> bool:
        """The socket went away. Release the radio only if no ride is on.

        This is where two requirements meet that used to be settled silently
        in favour of the wrong one. The radio must not be left held across a
        reconnect, because the server has no session to resume into and a
        half-held adapter is what stops the next scan finding anything - so
        the socket's ``finally`` tore everything down. But a rider mid-workout
        loses the whole session to a wifi stutter that way: FTMS Stop, both
        devices dropped, power 0.

        The reconciliation is that the first requirement is really about
        *scanning*, and both ``ble.scan`` and ``ble.connect`` already tear down
        before they do anything. So the adapter is freed exactly when it is
        needed, and a ride in progress keeps its devices, its sampler and its
        buffer. Returns True if the radio was released.
        """
        self.claimed = False
        # With the radio in use the ride is already being ended or replaced.
        if self.riding and not self.radio.locked():
            log.warning(
                "lost the server mid-ride; holding the trainer and recording "
                "locally (%d samples so far)", self.buffer.count,
            )
            return False
        await self.teardown()
        return True

    async def end_ride(self) -> None:
        """Finish a ride for good: release the radio and drop the buffer.

        For a server that does not name the ride: see ``rpc.SETTLES_HEADER``.

        The buffer is only worth keeping while somebody still might need to be
        told about the ride. Once the server has ended it, the server has it -
        and leaving the file behind means the next reconnect uploads a ride
        that is already stored. It would not even dedupe: the hash is over
        (start, duration), and a controller's duration excludes the seconds
        the rider was paused, so the same ride would land as a second row.

        A ride that ended without a server driving it is not the one meant
        here, and waits for its upload.
        """
        theirs = self.riding or self.buffer.held
        await self._teardown()
        if theirs:
            self.buffer.discard()

    async def settle(self, ride: str) -> None:
        """The server needs no copy of the ride that started at ``ride``."""
        if self.riding and self.ride["started_at"] == ride:
            return  # still being recorded, so not yet
        # Through the object that has the lock, if one has.
        for buffer in [self.buffer, *await asyncio.to_thread(self.store.rides)]:
            if ride and buffer.started_at == ride:
                buffer.discard()

    async def teardown(self) -> None:
        """Release the radio completely. Safe to call when nothing is held.

        Order matters: stop sampling first, then stop the trainer, then drop
        the connections. A sampler still polling a half-disconnected device
        logs a great deal of noise for no purpose.

        No server is there to say what it saved, so the ride is to be uploaded:
        storing one twice beats losing it.
        """
        self.outdate()
        await self._teardown()
        self.buffer.let_go()

    async def _teardown(self) -> None:
        """``teardown`` for a request that has outdated earlier ones itself."""
        # First, as a catch-up may come in between: this ride is over.
        buffer, driven = self.buffer, self.riding and self.claimed
        self.ride = None
        self.claimed = False
        if self.sampler is not None:
            self.sampler.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.sampler
            self.sampler = None
        # A server that was driving it has it too, and is about to say so.
        buffer.finish(hold=driven)
        await self._let_go()

    async def _let_go(self) -> None:
        """Release every connection, or at least stop waiting for it."""
        conns, self._unwanted = self._unwanted, []
        if self.conn is not None:
            conns.append(self.conn)
            self.conn = None
        await asyncio.gather(*(self._disconnect(conn) for conn in conns))

    async def _within(self, seconds: float, calls: List[Callable]) -> None:
        """Make these calls side by side, whether or not they ever return."""
        async def make(call) -> None:
            with contextlib.suppress(Exception):
                await call()

        tasks = {self._spawn(make(call)) for call in calls}
        if not tasks:
            return
        _done, stuck = await asyncio.wait(tasks, timeout=seconds)
        for task in stuck:
            log.warning("a device did not let go within %.0fs", seconds)
            task.cancel()

    async def _disconnect(self, conn: dict) -> None:
        trainer = conn.get("trainer")
        if trainer is not None:
            # A fallback chain, not a sequence: the first name this trainer
            # actually offers is the one that releases it, so we stop there.
            # Order is the whole point. async_disable_erg and async_stop both
            # send FTMS stop and clear _erg_enabled; async_set_target_power(0)
            # does neither - it leaves ERG *engaged*, holding the wheel at 0 W.
            # Trying it first (as this once did) meant a real Trainer, which
            # defines all three, never got a release command at all. Same order
            # as devices.disconnect_sensor, for the same reason.
            for name, args in (
                ("async_disable_erg", ()), ("async_stop", ()),
                ("async_set_target_power", (0,)),
            ):
                method = getattr(trainer, name, None)
                if callable(method):
                    await self._within(
                        LET_GO_LIMIT_S, [functools.partial(method, *args)]
                    )
                    break
        await self._within(LET_GO_LIMIT_S, [
            client.disconnect for client in conn.get("clients", []) or []
        ])


def _describe(conn: dict) -> List[dict]:
    """The connection as {address, name, roles} rows.

    Explicit pairs, unlike devices.connect_sensors' ``names`` map, which holds
    advertised names when auto-discovering and bare addresses when given a
    selection - so the browser cannot tell which it is looking at. Sending both
    every time removes the guess.
    """
    out: List[dict] = []
    for address, binding in (conn.get("bindings") or {}).items():
        out.append({
            "address": address,
            "name": binding.get("name") or address,
            "roles": sorted((binding.get("roles") or {}).keys()),
        })
    return out


def build_ble_handlers(
    state: BleState, send_event: Callable
) -> Dict[str, Callable]:
    """RPC methods for the BLE half. ``send_event`` pushes to the server."""

    async def ble_available() -> dict:
        available, reason = bledevices.bluetooth_available()
        return {"available": bool(available), "reason": reason}

    async def ble_scan(timeout: float = 5.0, attempts: int = 2) -> List[dict]:
        # A scan needs the radio to itself; anything still connected from a
        # previous ride will starve or corrupt it.
        began = asyncio.get_running_loop().time()
        attempt = state.outdate()
        async with state.turn():
            await state._teardown()
            if attempt != state.attempt:
                raise RuntimeError("the scan was cancelled")
            return await state.use_radio(
                bledevices.scan(timeout=timeout, attempts=attempts), began
            )

    async def ble_connect(
        timeout: float = 6.0,
        selected: Optional[dict] = None,
        started_at: Optional[str] = None,
        name: str = "Ride",
        ftp: float = 0.0,
        workout_id: Optional[int] = None,
        prepare: bool = True,
    ) -> dict:
        """Connect the sensors and begin recording.

        With ``prepare=False`` the trainer is sent nothing until ble.prepare. A
        server that does not say so has never heard of that, and will not ask.

        The server sends the ride's identity along with the request - start
        time, name, FTP, plan workout - so that if the link dies mid-ride this
        end can still describe what it recorded. Asking for it afterwards
        would mean asking exactly when there is nobody to ask.

        A release, another connect or the loss of the socket while this one is
        under way outdates it: see ``BleState.outdate``.
        """
        began = asyncio.get_running_loop().time()
        attempt = state.outdate()
        options: dict = {"timeout": timeout}
        if selected is not None:
            options["selected"] = selected
        if prepare:
            options["cancelled"] = lambda: attempt != state.attempt
        else:
            options["prepare"] = False
        async with state.turn():
            if attempt == state.attempt:
                await state._teardown()
            if attempt != state.attempt:
                raise RuntimeError("the connection was cancelled")
            turn = state.turns
            if prepare:
                options["abandoned"] = lambda: turn != state.turns
            conn = await state.use_radio(
                bledevices.connect_sensors(**options), began
            )
            state.conn, state.began = conn, began
            if started_at:
                # Not ours to discard: its server may not save it after all.
                state.buffer.let_go()
                state.buffer = state.store.new_ride()
                room = state.store.has_room()
                if room:
                    state.buffer.start(started_at, name, ftp, workout_id)
                if not state.buffer.recording:
                    warning = _NO_COPY.format(
                        why="" if room else
                        ": too many earlier ones are still in its folder")
                    log.error("%s", warning)
                    conn.setdefault("errors", []).append(warning)
                state.ride = {
                    "started_at": started_at, "name": name, "ftp": float(ftp),
                    "workout_id": workout_id,
                }
                state.claimed = True
            state.sampler = asyncio.create_task(_sample_loop())
        return {"devices": _describe(conn), "errors": conn.get("errors", [])}

    async def ble_prepare() -> dict:
        """Take control of the trainer the last ble.connect left alone.

        Whatever outdates a connect outdates this too. The trainer is then
        given no further command but, if it had one, a stop. The ride never
        began, so nothing recorded so far is kept.
        """
        conn, attempt = state.conn, state.attempt
        async with state.turn():
            if conn is None or conn is not state.conn or attempt != state.attempt:
                raise RuntimeError("the connection was cancelled")
            try:
                await state.use_radio(
                    bledevices.prepare_trainer(
                        conn, lambda: attempt != state.attempt
                    ),
                    state.began,
                )
            except BaseException:
                state.buffer.discard()
                raise
        return {"devices": _describe(conn), "errors": conn.get("errors", [])}

    async def ble_catchup(since: int = 0) -> dict:
        """The samples recorded from index ``since``, and take the ride back.

        Answering this is what marks the ride claimed: a server that asks for
        the missing seconds is a server that intends to keep driving. Until
        one does, the client's claim watchdog is counting down on the
        assumption that nobody is coming.

        ``active`` is the part a returning server cannot work out for itself.
        The ride it left may no longer exist - this end ends one of its own
        accord if the rider stops for long enough with nobody driving - and
        the samples still come back either way, because they are worth having
        regardless of whether there is a ride left to carry on.
        """
        state.claimed = True
        rows = state.buffer.samples_from(since)
        return {
            "since": int(since),
            "count": state.buffer.count,
            "active": state.riding,
            "samples": rows,
        }

    async def ble_set_erg(
        enabled: bool = False, watts: Optional[int] = None,
        force_rearm: bool = False,
    ) -> dict:
        """Turn ERG on at ``watts``, change its target, or turn it off.

        0 W without ``force_rearm`` is how a server takes the load off before
        a stop. It never starts the trainer, and calls off anything that would.
        With ERG off there is no load to take off, so the trainer is sent
        nothing: a write that hung would keep the stop from it. The answer is
        then ``unarmed``, for a server in mid-ride to turn ERG on again.
        """
        conn = state.conn or {}
        trainer = conn.get("trainer")
        if trainer is None:
            return {"available": False, "enabled": False,
                    "error": "No FTMS trainer is connected."}
        unload = enabled and watts == 0 and not force_rearm
        if unload or not enabled:
            state.disarmed += 1
        if unload and not getattr(trainer, "erg_enabled", False):
            return {
                "available": bool(getattr(trainer, "erg_available", True)),
                "enabled": False,
                "error": "ERG is off.",
                "unarmed": True,
            }
        began = (state.attempt, state.disarmed)

        def cancelled() -> bool:
            return began != (state.attempt, state.disarmed)

        try:
            if enabled:
                if unload:
                    await trainer.async_set_target_power(0, cancelled=cancelled)
                elif watts is None:
                    await trainer.async_enable_erg(cancelled=cancelled)
                elif force_rearm or not getattr(trainer, "erg_enabled", False):
                    # enable_erg(target) rather than a bare set: after a pause
                    # some trainers drop out of ERG entirely, and re-arming is
                    # what brings the resistance back. The server already knows
                    # when that applies - it is the same distinction
                    # _set_connection_erg draws locally - so it says so rather
                    # than this end guessing, which used to mean three FTMS
                    # writes (0x00, 0x07, 0x05) on every 1 Hz tick where local
                    # mode issued one.
                    await trainer.async_enable_erg(
                        int(watts), cancelled=cancelled
                    )
                else:
                    set_target = getattr(trainer, "async_set_target_power", None)
                    if callable(set_target):
                        await set_target(int(watts), cancelled=cancelled)
                    else:
                        await trainer.async_enable_erg(
                            int(watts), cancelled=cancelled
                        )
            else:
                await trainer.async_stop()
        except asyncio.CancelledError:
            if not cancelled():
                raise
            return {
                "available": bool(getattr(trainer, "erg_available", True)),
                "enabled": False,
                "error": "The command was called off.",
            }
        except Exception as exc:
            return {
                "available": bool(getattr(trainer, "erg_available", True)),
                "enabled": False,
                "error": str(exc),
            }
        return {
            "available": bool(getattr(trainer, "erg_available", True)),
            "enabled": bool(getattr(trainer, "erg_enabled", enabled)),
            "error": None,
        }

    async def ble_disconnect(address: str = "") -> dict:
        conn = state.conn
        if conn is None:
            raise ValueError("Nothing is connected.")
        await bledevices.disconnect_sensor(conn, address)
        return {"devices": _describe(conn)}

    async def ble_settled(ride: str) -> dict:
        """The server saved this ride, or it never began. See ``settle``."""
        await state.settle(ride)
        return {}

    async def ble_release(
        discard_buffer: bool = True, ride: Optional[str] = None
    ) -> dict:
        """End the session and hand the radio back to the OS.

        The ride page reconnects by stopping, waiting for the socket to close
        and reopening after a delay, precisely so the adapter is free before
        the next scan. With a network hop in the middle that delay is no longer
        enough on its own, so the server asks explicitly and waits.

        This is also where the buffer is dropped, because reaching it normally
        means the server is here and has recorded the ride itself.
        ``discard_buffer=False`` is how it says otherwise: a ride it gave up on
        while we were unreachable is *ours* to upload, and discarding it here
        because the link happened to come back first would lose it outright.
        ``ride`` names the ride that is meant, and no other is discarded. An
        older server does not say, and means the last one it was driving.

        Answered once sampling has stopped and a connect already under way has
        been called off, so the answer means nothing is being recorded and
        nothing is about to be. It does not promise that every device is free:
        one that will not disconnect is not waited for (``LET_GO_LIMIT_S``).
        """
        state.outdate()
        async with state.turn():
            if discard_buffer and ride is None:
                await state.end_ride()
            else:
                await state._teardown()
                if discard_buffer:
                    await state.settle(ride)
                state.buffer.let_go()
        return {"released": True}

    async def _sample_loop() -> None:
        """One frame a second: the whole upstream data plane for a ride."""
        offline_frames = 0
        idle_frames = 0
        try:
            while True:
                conn = state.conn
                if conn is None:
                    return
                power_source = conn.get("power_source")
                cadence_source = conn.get("cadence_source")
                hr_source = conn.get("hr_source")
                power = power_source.latest_power() if power_source else None
                cadence = power_source.latest_cadence() if power_source else None
                # Same precedence as RideController.poll: a power meter's own
                # cadence wins, and a standalone cadence sensor fills the gap.
                # Without this the server sees no cadence at all, because up
                # here the frame is the only thing it ever gets to look at.
                if cadence is None and cadence_source is not None:
                    cadence = cadence_source.latest_cadence()
                hr = hr_source.latest_hr() if hr_source else None
                # Recorded before it is sent, deliberately: if the send is what
                # fails, the sample is already safe on disk.
                index = state.buffer.append(
                    power=power, cadence=cadence, hr=hr
                )
                try:
                    await send_event(
                        "ble.sample", power=power, cadence=cadence, hr=hr,
                        n=index,
                    )
                    offline_frames = 0
                except Exception:
                    # The socket died mid-ride. Keep sampling and recording -
                    # the rider is still pedalling, and this is exactly the
                    # case the buffer exists for. run_forever reconnects and
                    # the server replays what it missed from index ``n``.
                    #
                    # Said once, not once a second: an outage long enough to
                    # matter would otherwise bury its own diagnosis under
                    # thousands of identical lines.
                    if offline_frames == 0:
                        log.warning(
                            "lost the server mid-ride; still recording locally"
                        )
                    offline_frames += 1
                if state.claimed or power:
                    idle_frames = 0
                else:
                    idle_frames += 1
                    if idle_frames * SAMPLE_INTERVAL_S >= UNATTENDED_IDLE_S:
                        log.warning(
                            "no server and no power for %.0fs; ending the ride "
                            "and releasing the trainer", UNATTENDED_IDLE_S,
                        )
                        # Not awaited: teardown cancels this very task, and a
                        # task awaiting its own cancellation never returns.
                        asyncio.create_task(state.teardown())
                        return
                await asyncio.sleep(SAMPLE_INTERVAL_S)
        except asyncio.CancelledError:
            raise

    return {
        "ble.available": ble_available,
        "ble.scan": ble_scan,
        "ble.connect": ble_connect,
        "ble.prepare": ble_prepare,
        "ble.catchup": ble_catchup,
        "ble.set_erg": ble_set_erg,
        "ble.disconnect": ble_disconnect,
        "ble.release": ble_release,
        "ble.settled": ble_settled,
    }
