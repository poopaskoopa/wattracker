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
  may only let go while it is still the last one that connected.

The state is kept per user, not on ``ConnectorSession``, because a reconnect in
the middle of a ride brings a new session. When this server gives a ride up
while the connector is away, the connector goes on recording, so the user stays
blocked (``unconfirmed``) until one of: the connector redials and says it is
idle, it uploads the ride, or ``UNCONFIRMED_MAX_S`` after it is back.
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
from .rpc import WS_REDIAL

log = logging.getLogger(__name__)

# How long a starting ride lets a transfer already under way finish. An
# ordinary ride file is about a megabyte, which a slow uplink sends in this.
TRANSFER_GRACE_S = 10.0
# How long it then waits for the connector to redial. The connector's own close
# timeout on a clogged socket is 10s, plus its first backoff and a handshake.
REDIAL_WAIT_S = 30.0
# How long a starting ride waits for another to finish connecting the radio or
# letting go of it.
RADIO_WAIT_S = 30.0
# The longest a returned connector goes on recording a ride no server claims:
# its CLAIM_TIMEOUT_S (90s) and the time to release the radio and upload.
UNCONFIRMED_MAX_S = 120.0


class TransferDeferred(RuntimeError):
    """An activity transfer has to wait until the ride being recorded ends."""


class _State:
    def __init__(self) -> None:
        self.holds: set = set()         # rides this server is running
        self.unconfirmed = False        # the connector may still be recording
        self.expiry: Optional[asyncio.TimerHandle] = None
        self.transfers: set = set()     # sent, and not yet answered
        self.owed = False               # a scan was refused
        # Set while a connector that ``acquire`` cut off has yet to redial:
        # the time by which it should have.
        self.redial_by: Optional[float] = None
        self.radio = asyncio.Lock()     # held to connect or let go of it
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

    def settle(self) -> None:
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
        with _lock:
            turn = _state(self._user_id).radio
        if wait is None:
            await turn.acquire()
        else:
            try:
                await wait(asyncio.wait_for(turn.acquire(), RADIO_WAIT_S))
            except asyncio.TimeoutError:
                raise RuntimeError(
                    "Another ride is still using the sensors. Try again in a "
                    "moment."
                ) from None
        try:
            yield
        finally:
            turn.release()

    @contextmanager
    def connecting(self) -> Iterator[None]:
        """Become the ride that has the radio, unless connecting it fails.

        Call inside ``radio``.
        """
        if self._user_id is None:
            yield
            return
        with _lock:
            state = _state(self._user_id)
            before, state.rider = state.rider, self
        try:
            yield
        except BaseException:
            with _lock:
                state.rider = before if before in state.holds else None
            raise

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
            if self.still_recording is not None:
                _set_unconfirmed(state, self.still_recording)
        if self.still_recording and connectorhub.is_attached(user_id):
            _start_expiry(user_id)
        _resume_if_due(user_id)


def _redial_due(state: _State) -> bool:
    """Whether a connector we cut off should still be back. ``_lock`` held."""
    if state.redial_by is not None and state.redial_by <= time.monotonic():
        state.redial_by = None  # it is simply gone now
    return state.redial_by is not None


async def _wait_for(
    state: _State, ready: Callable[[], bool], timeout: float
) -> bool:
    event = asyncio.Event()
    waiter = (asyncio.get_running_loop(), event)
    deadline = time.monotonic() + timeout
    with _lock:
        state.waiters.append(waiter)
    try:
        while not ready():
            try:
                await asyncio.wait_for(
                    event.wait(), max(0.0, deadline - time.monotonic())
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
    if recording is None:
        return
    with _lock:
        _set_unconfirmed(_state(user_id), recording)


def connector_ready(user_id: int) -> None:
    """The connector is registered and greeted, so it can be called."""
    with _lock:
        state = _state(user_id)
        state.redial_by = None
        _wake(state)
        unconfirmed = state.unconfirmed
    if unconfirmed:
        _start_expiry(user_id)
    _resume_if_due(user_id)


def connector_finished(user_id: int) -> None:
    """The connector is no longer recording a ride this server gave up."""
    with _lock:
        _set_unconfirmed(_state(user_id), False)
    _resume_if_due(user_id)


def _set_unconfirmed(state: _State, value: bool) -> None:
    """Call with ``_lock`` held."""
    state.unconfirmed = value
    if state.expiry is not None:
        state.expiry.cancel()
        state.expiry = None


def _start_expiry(user_id: int) -> None:
    """Believe an unconfirmed recording for so long. Event loop only."""
    loop = asyncio.get_running_loop()
    with _lock:
        state = _state(user_id)
        if not state.unconfirmed:
            return
        if state.expiry is not None:
            state.expiry.cancel()
        state.expiry = loop.call_later(
            UNCONFIRMED_MAX_S, connector_finished, user_id
        )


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
