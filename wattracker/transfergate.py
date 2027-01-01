"""Keeps activity transfers and live rides off the same connector socket.

A connector has one socket and one writer at a time (``RpcPeer._send_lock``).
Its 1 Hz sampler sends each reading before it takes the next, so while a large
.fit is being sent no sample is recorded at all, and those seconds of the ride
are gone for good. A postponed transfer costs nothing, so the ride wins:

* ``admit`` is asked before every transfer, and refuses while this user's
  connector is recording. The refusal and the note that a scan is owed are one
  step under one lock, so a ride ending at that moment cannot miss the scan.
* ``RideHold.acquire`` is taken before a ride touches the connector. It stops
  new transfers at once, gives one already on the wire a few seconds to finish,
  and then drops the connection: that is the only way to take a half-sent frame
  back, and the connector redials with a clear socket. Any other ride that
  starts before it has redialled waits for it too.
* ``RideHold.radio`` lets one ride at a time connect or let go of the radio.
  The connector has one, and connecting takes it from whoever had it, so a ride
  may only let go while it is still the last one that connected. Nor does it
  connect while an earlier connect is unanswered: that one may still succeed.

The state is kept per user, not on ``ConnectorSession``, because a reconnect in
the middle of a ride brings a new session. A ride can be over here and still be
recorded there: the connector was away as it ended, did not answer, or answered
``ble.connect`` too late. The user then stays blocked (``unconfirmed``) until
the connector is known to be idle. No amount of time says that. Only it does:

* it answers ``ble.release``, with no ``ble.connect`` still unanswered. This
  module asks as soon as that can work, or after ``UNCONFIRMED_MAX_S`` if the
  connector is about to end and upload the ride by itself;
* it redials and says it is idle; or
* it uploads the ride, which it does once it has stopped recording it.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from typing import (
    AsyncIterator, Awaitable, Callable, Dict, Iterator, List, Optional, Tuple,
)

from . import connectorhub
from .backend import remote_ble
from .rpc import WS_REDIAL, ConnectorTimeout, RpcError

log = logging.getLogger(__name__)

# How long a starting ride lets a transfer already under way finish. An
# ordinary ride file is about a megabyte, which a slow uplink sends in this.
TRANSFER_GRACE_S = 10.0
# How long it then waits for the connector to redial. The connector's own close
# timeout on a clogged socket is 10s, plus its first backoff and a handshake.
REDIAL_WAIT_S = 30.0
# How long the connector may take to let go of the radio. It limits itself to
# about 20s; an older one does not.
RELEASE_WAIT_S = 25.0
# How long a starting ride waits for another to finish connecting the radio
# (60s at most) and to let go of it (10s for the trainer, then the above).
RADIO_WAIT_S = 100.0
# What to tell a rider for whom that, or the connector's own answer, was not
# enough. Whoever has the radio by then is not using it.
RADIO_SILENT = (
    "The connector's Bluetooth is not answering. Try again in a moment, and if "
    "this keeps happening, restart the connector."
)
# How long a connector may take to end a ride no server claims, before it is
# told to: its own CLAIM_TIMEOUT_S (90s) and the time to upload the ride. Also
# the time between two requests, if it does not answer one.
UNCONFIRMED_MAX_S = 120.0


class TransferDeferred(RuntimeError):
    """An activity transfer has to wait until the ride being recorded ends."""


class _State:
    def __init__(self) -> None:
        self.holds: set = set()         # rides this server is running
        self.unconfirmed = False        # the connector may still be recording
        self.discard = False            # ... and need not upload it
        self.ride: Optional[str] = None  # ... which the server calls this
        self.patient = False            # ... and which it will end by itself
        self.connects: set = set()      # sent, and not yet answered
        self.asking: Optional[asyncio.TimerHandle] = None
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.transfers: set = set()     # sent, and not yet answered
        self.owed = False               # a scan was refused
        # Set while a connector that ``acquire`` cut off has yet to redial:
        # the time by which it should have.
        self.redial_by: Optional[float] = None
        self.radio: Optional[object] = None  # whose turn it is to use it
        self.rider: Optional["RideHold"] = None  # who last connected it
        self.waiters: List[Tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []

    @property
    def recording(self) -> bool:
        return bool(self.holds) or self.unconfirmed


_lock = threading.Lock()
_states: Dict[int, _State] = {}
_resume_hook: Optional[Callable[[int], None]] = None


def set_resume_hook(hook: Optional[Callable[[int], None]]) -> None:
    """``hook(user_id)`` runs the scan a ride held up. It must not block."""
    global _resume_hook
    _resume_hook = hook


def _state(user_id: int) -> _State:
    """This user's state. Call with ``_lock`` held."""
    return _states.setdefault(user_id, _State())


def _wake(state: _State) -> None:
    """Have every waiter look again. Call with ``_lock`` held."""
    for loop, event in state.waiters:
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            pass  # that loop has closed, and its waiter with it


# --------------------------------------------------------------- transfers
class _Transfer:
    def __init__(self, user_id: int) -> None:
        self._user_id = user_id

    def settle(self, _answer: Optional[dict] = None) -> None:
        """The connector is no longer sending this one. Safe to repeat."""
        with _lock:
            state = _state(self._user_id)
            state.transfers.discard(self)
            _wake(state)


def is_recording(user_id: int) -> bool:
    with _lock:
        return _state(user_id).recording


def defer_if_recording(user_id: int) -> bool:
    """Whether a scan has to wait. If it does, it runs when the ride ends."""
    with _lock:
        state = _state(user_id)
        if state.recording:
            state.owed = True
        return state.recording


def admit(user_id: int) -> _Transfer:
    """Permission to start one transfer, or ``TransferDeferred``."""
    transfer = _Transfer(user_id)
    with _lock:
        state = _state(user_id)
        if not state.recording:
            state.transfers.add(transfer)
            return transfer
        state.owed = True
    raise TransferDeferred("deferred until the ride being recorded ends")


# ------------------------------------------------------------------- rides
class RideHold:
    """One ride's claim on its user's connector."""

    def __init__(self) -> None:
        self._user_id: Optional[int] = None
        # What the ride's end left the connector doing: False once it has said
        # it let go, True if it could not be asked, None if it was never told
        # to record.
        self.still_recording: Optional[bool] = None
        # Whether the ride is the connector's to upload, not saved here.
        self.deferred = False
        # Whether the connector needs no copy of it, and what it is called.
        self.settled = False
        self.ride: Optional[str] = None

    async def acquire(
        self, user_id: int,
        on_wait: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> bool:
        """Hold off transfers and clear the socket. False if it stayed busy.

        Bounded by ``TRANSFER_GRACE_S + REDIAL_WAIT_S`` whatever the connector
        does. ``on_wait`` is called once if there is anything to wait for.
        """
        self._user_id = user_id
        with _lock:
            state = _state(user_id)
            state.holds.add(self)
            state.loop = asyncio.get_running_loop()
            busy = bool(state.transfers) or _redial_due(state)
        if not busy:
            return True
        if on_wait is not None:
            await on_wait()

        def idle() -> bool:
            with _lock:
                return not state.transfers

        if await _wait_for(state, idle, TRANSFER_GRACE_S):
            return await self._redialled(state)
        log.warning(
            "an activity transfer for user %s is still running after %.0fs; "
            "dropping the connection so the ride can start",
            user_id, TRANSFER_GRACE_S,
        )
        session = connectorhub.get(user_id)
        if session is not None:
            with _lock:
                state.redial_by = time.monotonic() + REDIAL_WAIT_S
            session.close("cleared for a ride", code=WS_REDIAL)
        return await self._redialled(state)

    @staticmethod
    async def _redialled(state: _State) -> bool:
        """False if a connector we cut off, for any ride, is not back in time.

        True as well when none was cut off, whether or not one is attached.
        """
        def back() -> bool:
            with _lock:
                return state.redial_by is None

        with _lock:
            if not _redial_due(state):
                return True
            left = state.redial_by - time.monotonic()
        return await _wait_for(state, back, left)

    @asynccontextmanager
    async def radio(self, wait=None) -> AsyncIterator[None]:
        """Keep other rides from connecting or letting go of the radio.

        A ride that is starting passes ``wait``, which may give up on the wait
        for a turn early, and does not wait longer than ``RADIO_WAIT_S``.
        """
        if self._user_id is None:
            yield  # this machine's own radio, which needs no gate
            return
        async with _turn(self._user_id, wait):
            yield

    @contextmanager
    def connecting(self) -> Iterator[Callable[[Optional[dict]], None]]:
        """Become the ride that has the radio, unless connecting it fails.

        Call inside ``radio``. Gives what to pass as the ``on_late`` of the
        call. Unless that call is answered, the connector may be recording.
        """
        if self._user_id is None:
            yield lambda answer: None
            return
        connect = _Connect(self._user_id, self.ride)
        with _lock:
            state = _state(self._user_id)
            state.connects.add(connect)
            before, state.rider = state.rider, self
        try:
            yield connect.settle
        except BaseException as exc:
            with _lock:
                state.rider = before if before in state.holds else None
                if not isinstance(exc, ConnectorTimeout):
                    state.connects.discard(connect)
                if not isinstance(exc, RpcError):
                    _doubt(state)
            raise
        with _lock:
            state.connects.discard(connect)

    @property
    def has_radio(self) -> bool:
        """Whether no other ride has connected the radio since this one did."""
        if self._user_id is None:
            return True
        with _lock:
            return _state(self._user_id).rider is self

    def release(self) -> None:
        """The ride is over. Does nothing if it never held anything."""
        user_id, self._user_id = self._user_id, None
        if user_id is None:
            return
        with _lock:
            state = _state(user_id)
            state.holds.discard(self)
            if state.rider is self:
                state.rider = None
            if self.still_recording:
                _doubt(state, discard=self.settled, patient=self.deferred,
                       ride=self.ride)
            elif self.still_recording is False:
                _idle(state)
        _ask(user_id)
        _resume_if_due(user_id)


class _Connect:
    """One ``ble.connect``, until the connector is done with it."""

    def __init__(self, user_id: int, ride: Optional[str]) -> None:
        self._user_id = user_id
        self._ride = ride

    def settle(self, answer: Optional[dict]) -> None:
        """The call had timed out, and is now over. Any thread."""
        with _lock:
            state = _state(self._user_id)
            state.connects.discard(self)
            if answer is not None and "result" in answer:
                # A recording of a ride that never began here. An error leaves
                # an earlier ride's buffer alone, and that may be wanted.
                state.discard, state.ride = True, self._ride
            _wake(state)
        if answer is not None:
            _ask(self._user_id)


@asynccontextmanager
async def _turn(user_id: int, wait=None) -> AsyncIterator[None]:
    """Have the radio to oneself. See ``RideHold.radio`` for ``wait``."""
    with _lock:
        state = _state(user_id)
    turn, over = object(), False

    def take() -> bool:
        with _lock:
            if over:
                return True  # cancelled: nobody is left to give it back
            if state.radio is None and not (wait and state.connects):
                state.radio = turn
            return state.radio is turn

    # Taken inside the ``try``, so that no way of being cancelled keeps it.
    try:
        if wait is None:
            await _wait_for(state, take, None)
        elif not await wait(_wait_for(state, take, RADIO_WAIT_S)):
            _hang_up_on_a_stuck_connect(user_id, state)
            raise RuntimeError(RADIO_SILENT)
        yield
    finally:
        with _lock:
            over = True
            if state.radio is turn:
                state.radio = None
                _wake(state)


def _hang_up_on_a_stuck_connect(user_id: int, state: _State) -> None:
    """Let the next ride try, if only an unanswered connect is in the way.

    An older connector has no limit on one. By now it is long past any that
    could succeed, and waiting for it would refuse every ride. Transfers stay
    deferred: a lost link says nothing about recording.
    """
    with _lock:
        stuck = state.radio is None and bool(state.connects)
    session = connectorhub.get(user_id)
    if stuck and session is not None:
        log.warning(
            "user %s's connector never answered a connect; asking it to dial "
            "again", user_id,
        )
        session.close("a connect was never answered", code=WS_REDIAL)


def _redial_due(state: _State) -> bool:
    """Whether a connector we cut off should still be back. ``_lock`` held."""
    if state.redial_by is not None and state.redial_by <= time.monotonic():
        state.redial_by = None  # it is simply gone now
    return state.redial_by is not None


async def _wait_for(
    state: _State, ready: Callable[[], bool], timeout: Optional[float]
) -> bool:
    event = asyncio.Event()
    waiter = (asyncio.get_running_loop(), event)
    deadline = None if timeout is None else time.monotonic() + timeout
    with _lock:
        state.waiters.append(waiter)
    try:
        while not ready():
            try:
                await asyncio.wait_for(
                    event.wait(), None if deadline is None
                    else max(0.0, deadline - time.monotonic())
                )
            except asyncio.TimeoutError:
                return ready()
            event.clear()
        return True
    finally:
        with _lock:
            state.waiters.remove(waiter)


# ----------------------------------------------- what the connector reports
def connector_said(user_id: int, recording: Optional[bool]) -> None:
    """A connector is attaching. Call before it is registered.

    ``recording`` is what it says of itself, or None from a connector too old
    to say, which leaves what this server already believed.
    """
    with _lock:
        state = _state(user_id)
        if recording is False:
            _idle(state)
        elif recording or state.unconfirmed:
            # Perhaps another machine, so what it has is not ours to discard.
            _doubt(state, discard=False, patient=True)


def connector_ready(user_id: int) -> None:
    """The connector is registered and greeted, so it can be called."""
    with _lock:
        state = _state(user_id)
        state.redial_by = None
        state.loop = asyncio.get_running_loop()
        _wake(state)
    _ask(user_id)
    _resume_if_due(user_id)


def connector_sampled(user_id: int) -> None:
    """A sample came in that no ride here is listening for."""
    with _lock:
        state = _state(user_id)
        if state.recording:
            return
        _doubt(state, patient=True)
    log.info("user %s's connector is recording a ride unknown here", user_id)
    _ask(user_id)


def connector_finished(user_id: int) -> None:
    """The connector has stopped recording and uploaded what it had."""
    with _lock:
        _idle(_state(user_id))
    _resume_if_due(user_id)


# --------------------------------------------------- making sure it is idle
_asks: set = set()  # the loop keeps no hold on its tasks


def _doubt(
    state: _State, discard: bool = False, patient: bool = False,
    ride: Optional[str] = None,
) -> None:
    """The connector may be recording. Call with ``_lock`` held."""
    state.unconfirmed = True
    state.discard, state.patient, state.ride = discard, patient, ride


def _idle(state: _State) -> None:
    """It says it is not. Call with ``_lock`` held.

    That does not hold while a connect may yet succeed.
    """
    if state.connects:
        return
    state.unconfirmed = False
    if state.asking is not None:
        state.asking.cancel()
        state.asking = None


def _ask(user_id: int, again: bool = False) -> None:
    """Have the connector confirm that it is idle, if that is in doubt.

    At once, unless it is likely to end the ride by itself or was asked just
    now. Any thread.
    """
    with _lock:
        state = _state(user_id)
        if not state.unconfirmed or state.loop is None:
            return
        loop = state.loop
        delay = UNCONFIRMED_MAX_S if again or state.patient else 0.0

    def later() -> None:
        with _lock:
            if state.asking is not None:
                state.asking.cancel()
            state.asking = loop.call_later(delay, now)

    def now() -> None:
        task = loop.create_task(_confirm_idle(user_id))
        _asks.add(task)
        task.add_done_callback(_asks.discard)

    try:
        loop.call_soon_threadsafe(later)
    except RuntimeError:
        pass  # the server is shutting down


async def _confirm_idle(user_id: int) -> None:
    """Stop whatever an ended ride left the connector recording.

    Returns without an answer if there is none to be had yet. Whatever ends
    that asks again: the late answer to a connect, the end of the ride that has
    the radio now, or the connector's return.
    """
    async with _turn(user_id):
        session = connectorhub.get(user_id)
        with _lock:
            state = _state(user_id)
            if (
                session is None or not state.unconfirmed or state.connects
                or state.rider is not None
            ):
                return
            discard, ride = state.discard, state.ride
        try:
            await remote_ble.release(session, discard, ride, RELEASE_WAIT_S)
        except Exception as exc:
            log.warning(
                "user %s's connector may still be recording, and did not let "
                "go of the trainer: %s", user_id, exc,
            )
            _ask(user_id, again=True)
            return
        with _lock:
            if connectorhub.get(user_id) is not session:
                return
            _idle(state)
    _resume_if_due(user_id)


def _resume_if_due(user_id: int) -> None:
    """Run the owed scan, once, if nothing is recording and it can be run."""
    if not connectorhub.is_attached(user_id):
        return  # still owed; connector_ready asks again
    with _lock:
        state = _state(user_id)
        if state.recording or not state.owed:
            return
        state.owed = False
    if _resume_hook is not None:
        _resume_hook(user_id)


def reset() -> None:
    """Forget everything. For the test suite, which reuses user ids."""
    with _lock:
        _states.clear()
