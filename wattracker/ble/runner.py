"""RideController: the workout-runner state machine (pure, testable).

Given a Session (segments with %FTP + seconds) and the user's FTP, it drives a
trainer over ERG: at each tick it computes the current target watts and calls
``trainer.set_target_power``. The workout clock only advances while measured
power > 0. A ride starts after three continuous positive-power seconds, pauses
after three continuous no-power seconds, and resumes on the next positive
sample. When the prescribed workout runs out the ride enters COOLDOWN: the
clock and recording keep going while the rider spins down, and three continuous
no-power seconds finish it. Long-inactivity disconnect policy belongs to the
WebSocket owner. On finish the controller records the ride as an activity for
the user.

One session type reads the same silence differently. A ramp test ends when the
rider cannot hold the next step, so inside the ramp those three no-power
seconds FINISH the ride with its data instead of pausing it - blowing up is the
result, not an abandoned workout. See ``failure_window``.
"""
from __future__ import annotations

import datetime as _dt
import logging
import math
from typing import List, Optional, Tuple

from ..prescribe.planner import Session, ramp_test_window
from ..timeutil import utc_now

_log = logging.getLogger(__name__)

IDLE = "idle"
STARTING = "starting"
RUNNING = "running"
PAUSED = "paused"
COOLDOWN = "cooldown"
FINISHED = "finished"

_DEFAULT_START_GRACE_S = 3.0
_DEFAULT_ZERO_GRACE_S = 3.0

# ERG resistance held during an untargeted ``freeride`` block (fraction of
# FTP). Matches the easy-spin power either side of a sprint, so the trainer
# feels continuous and the rider has something to push against without the
# machine trying to hold them at any particular sprint wattage.
FREERIDE_ERG_FRACTION = 0.55

# Bounds on the rider's ride-wide intensity nudge. Half the prescription is
# already an easy spin and half again is a different workout, so anything past
# these is a stuck key rather than an intention.
INTENSITY_BIAS_MIN = 0.5
INTENSITY_BIAS_MAX = 1.5


def _flatten(session: Session) -> Tuple[List[tuple], int]:
    """Flatten a Session into timed blocks: (start, end, kind, value).

    kind is 'const' (steady target), 'ramp' (warmup/cooldown) or 'free' (an
    untargeted maximal effort). ``value`` is a fraction of FTP (float) for
    const and free, or (lo, hi) for ramp. A 'free' block's value is the ERG
    resistance to hold, NOT a prescribed target - see the freeride arm below.
    """
    blocks: List[tuple] = []
    t = 0
    for seg in session.segments:
        if seg.kind == "intervals" and seg.repeat:
            on = int(seg.on_duration or 0)
            off = int(seg.off_duration or 0)
            for _ in range(int(seg.repeat)):
                if on > 0:
                    blocks.append((t, t + on, "const", float(seg.on_power or 0.0)))
                    t += on
                if off > 0:
                    blocks.append((t, t + off, "const", float(seg.off_power or 0.0)))
                    t += off
        elif seg.kind in ("warmup", "cooldown", "ramp"):
            blocks.append(
                (t, t + seg.duration, "ramp",
                 (float(seg.power_low or 0.0), float(seg.power_high or 0.0)))
            )
            t += seg.duration
        elif seg.kind == "freeride":
            # A free effort has no target, but this controller only speaks ERG,
            # so the block still needs a number. It is deliberately a FIXED,
            # modest resistance and NOT the segment's load-accounting estimate:
            # that figure is rider-derived (it can be 4.35x FTP) and using it
            # would hand a stronger rider a harder sprint block, which is
            # exactly the ERG-clamps-the-rider problem the freeride block
            # exists to avoid. 0 W is not the alternative either - it leaves
            # nothing to push against. The real fix is a resistance/slope mode
            # in the controller; until then this is a floor, not a goal, and
            # it is tagged "free" so the web layer can tell the two apart and
            # refuse to present it as the block's prescribed power.
            blocks.append(
                (t, t + seg.duration, "free", FREERIDE_ERG_FRACTION)
            )
            t += seg.duration
        else:  # steadystate
            blocks.append((t, t + seg.duration, "const", float(seg.power or 0.0)))
            t += seg.duration
    return blocks, t


# Public alias: the web layer reuses the flattened timeline for power profiles.
flatten_session = _flatten


class RideController:
    def __init__(
        self,
        session: Session,
        ftp: float,
        trainer=None,
        power_source=None,
        hr_source=None,
        user_id: Optional[int] = None,
        workout_id: Optional[int] = None,
        start_grace_s: float = _DEFAULT_START_GRACE_S,
        zero_grace_s: float = _DEFAULT_ZERO_GRACE_S,
        autosave: bool = True,
        started_at: Optional[_dt.datetime] = None,
        erg_enabled: Optional[bool] = None,
        manage_trainer_commands: bool = True,
        cadence_source=None,
        ride_id: Optional[str] = None,
        is_whole: Optional[Callable[[], bool]] = None,
    ) -> None:
        self.session = session
        self.ftp = float(ftp)
        self.trainer = trainer
        self.power_source = power_source
        self.cadence_source = cadence_source
        self.hr_source = hr_source
        self.user_id = user_id
        self.workout_id = workout_id
        self.start_grace_s = float(start_grace_s)
        self.zero_grace_s = float(zero_grace_s)
        self.autosave = autosave
        self.manage_trainer_commands = bool(manage_trainer_commands)

        self.blocks, self.total_s = _flatten(session)
        # Seconds during which the rider stopping is the RESULT rather than a
        # pause. A ramp test ends when the rider cannot hold the next step:
        # the ride has to FINISH, with its samples, because the last minute
        # they completed is the measurement. None for every other session, so
        # nothing else changes behaviour.
        self.failure_window = ramp_test_window(session)
        self.status = IDLE
        self.elapsed = 0.0
        self._positive_run = 0.0
        self._zero_run = 0.0
        self._ever_started = False
        self.erg_available = bool(
            trainer is not None and getattr(trainer, "erg_available", True)
        )
        self._erg_armed = bool(
            self.erg_available and getattr(trainer, "erg_enabled", False)
        )
        self.erg_enabled = bool(
            self.erg_available
            and (True if erg_enabled is None else erg_enabled)
        )

        self.current_power = 0
        self.current_cadence: Optional[float] = None
        self.current_hr: Optional[int] = None
        self.current_target = 0
        # A rider-set multiplier on the prescription for the rest of the ride.
        # 1.0 is "ride it as written". It multiplies the ORIGINAL fraction
        # every tick rather than the previously applied watts, so repeated
        # nudges add up linearly instead of compounding, and the prescription
        # itself stays readable through target_fraction.
        self.intensity_bias: float = 1.0

        self._samples = {"power": [], "cadence": [], "heartrate": []}
        self.started_at = started_at
        self.activity_id: Optional[int] = None
        self.saved_record: Optional[dict] = None
        # What a connector knows this ride by, if one records it too.
        self.ride_id = ride_id
        # Whether this copy may lack seconds that are in the connector's. Only
        # ``_save`` decides, as every ride ends there, however it does.
        self._is_whole = is_whole
        self.partial = False
        # Whether the ride is stored. ``activity_id`` may be None even so.
        self.saved = False
        # ``tick`` is deterministic for simulations and replay. Live polling
        # can additionally provide the monotonic time at which a sample was
        # read, so a slow event-loop iteration cannot make the workout clock
        # lose time.
        self._poll_clock: Optional[float] = None
        self._poll_power_positive = False

    # ---------------------------------------------------------- targets
    def target_fraction(self, t: float) -> float:
        """%FTP fraction at elapsed second `t`."""
        for (s, e, kind, val) in self.blocks:
            if s <= t < e:
                if kind in ("const", "free"):
                    return val
                lo, hi = val
                return lo + (hi - lo) * ((t - s) / (e - s)) if e > s else lo
        if self.blocks:  # past the end -> hold the final block's value
            s, e, kind, val = self.blocks[-1]
            return val if kind in ("const", "free") else val[1]
        return 0.0

    def target_watts(self, t: float) -> int:
        # A free block's fraction is ERG resistance to push against, not a
        # prescribed target: the UI shows MAX and no number, so biasing it
        # would move the flywheel with nothing on screen to account for it.
        # The bias is SUPPRESSED here, not cleared - it still applies to every
        # targeted block after the effort.
        bias = self.intensity_bias
        if bias != 1.0 and self.target_is_free(t):
            bias = 1.0
        return int(round(self.target_fraction(t) * self.ftp * bias))

    @property
    def intensity_locked(self) -> bool:
        """Is the rider barred from biasing this session's targets?

        True only for a ramp test, which ``failure_window`` already identifies.
        """
        return self.failure_window is not None

    def set_intensity_bias(self, value: float) -> float:
        """Set the ride-wide intensity multiplier, clamped to [0.5, 1.5].

        Anything that is not a finite number leaves the bias untouched: a
        malformed client message must not silently move the trainer.

        A ramp test refuses outright: the protocol is the measurement, so a
        biased ramp would measure something else. The controller is the
        authority - a client that sends the action anyway moves nothing.
        """
        if self.intensity_locked:
            return self.intensity_bias
        try:
            bias = float(value)
        except (TypeError, ValueError):
            return self.intensity_bias
        if not math.isfinite(bias):
            return self.intensity_bias
        bias = round(bias, 2)
        self.intensity_bias = min(INTENSITY_BIAS_MAX, max(INTENSITY_BIAS_MIN, bias))
        return self.intensity_bias

    def adjust_intensity_bias(self, delta_percent: int) -> float:
        """Nudge the bias by `delta_percent` percentage points of the original.

        Refused on a ramp test, like ``set_intensity_bias``.
        """
        if self.intensity_locked:
            return self.intensity_bias
        try:
            step = float(delta_percent) / 100.0
        except (TypeError, ValueError):
            return self.intensity_bias
        return self.set_intensity_bias(self.intensity_bias + step)

    def target_is_free(self, t: float) -> bool:
        """Is second ``t`` inside an untargeted (maximal-effort) block?"""
        for (s, e, kind, _val) in self.blocks:
            if s <= t < e:
                return kind == "free"
        return False

    def _failed(self) -> bool:
        """Is a stop right now the rider failing a test rather than pausing?

        Only INSIDE the ramp. Before it the rider is warming up and has
        answered nothing; after it they have already ridden every step, and a
        stop during the prescribed cooldown is an ordinary pause.
        """
        window = self.failure_window
        return window is not None and window[0] <= self.elapsed < window[1]

    def recorded_power(self) -> List[int]:
        """The power samples recorded so far, one per second of ride time."""
        return list(self._samples["power"])

    def _block_index(self, t: float) -> int:
        for i, (s, e, _k, _v) in enumerate(self.blocks):
            if s <= t < e:
                return i
        return max(0, len(self.blocks) - 1)

    # ------------------------------------------------------------ ticks
    def tick(
        self,
        power: int = 0,
        cadence: Optional[float] = None,
        hr: Optional[int] = None,
        dt: float = 1.0,
    ) -> dict:
        """Advance the state machine by `dt` seconds with a measured `power`."""
        if self.status == FINISHED:
            return self.state()

        p = int(power or 0)
        self.current_power = p
        self.current_cadence = cadence
        self.current_hr = hr

        if p > 0:
            if self.status in (IDLE, STARTING):
                self._positive_run += dt
                if self._positive_run < self.start_grace_s:
                    self.status = STARTING
                    self.current_target = self.target_watts(0)
                    return self.state()
                self.status = RUNNING
                if self.started_at is None:
                    self.started_at = utc_now()
                if self.erg_enabled and not self._erg_armed:
                    self._trainer_call("start_erg")
                    self._erg_armed = True
                if self.start_grace_s > 0:
                    # Countdown power proves the rider is ready but is not part
                    # of the prescribed workout or its saved samples.
                    self._positive_run = self.start_grace_s
                    self._zero_run = 0.0
                    self.current_target = self.target_watts(0)
                    if self.erg_enabled:
                        self._trainer_call("set_target_power", self.current_target)
                    return self.state()
            elif self.status == PAUSED:
                self.status = RUNNING
                # (Re-)arm ERG on every start AND resume (FTMS Request Control +
                # Start/Resume). When the rider stops, many trainers drop out of
                # ERG (or, after an FTMS Stop/Pause, refuse control until a fresh
                # Start/Resume). A bare set_target_power below does NOT put them
                # back in ERG, so on resume the trainer free-rides below target.
                # Request Control + Start is idempotent when already in ERG, so
                # re-issuing it on each resume is safe.
                if self.erg_enabled:
                    self._trainer_call("start_erg")
                    self._erg_armed = True
            self._positive_run = self.start_grace_s
            self._zero_run = 0.0
            self.elapsed += dt
            # Only real ride time counts as "started": completing the start gate
            # alone must never persist a zero-duration, zero-sample activity.
            self._ever_started = True

            # Set the ERG target for the current position. Sent every tick, so
            # it both follows segment/ramp changes and acts as a keepalive.
            self.current_target = self.target_watts(min(self.elapsed, self.total_s))
            if self.erg_enabled:
                self._trainer_call("set_target_power", self.current_target)

            # record a sample for the ride file
            self._samples["power"].append(p)
            self._samples["cadence"].append(cadence)
            self._samples["heartrate"].append(hr)

            # The prescribed workout is over but the rider may keep spinning:
            # enter COOLDOWN and keep clocking/recording until they stop. Only
            # RUNNING promotes - COOLDOWN never falls back into RUNNING.
            if self.status == RUNNING and self.elapsed >= self.total_s:
                self.status = COOLDOWN
        else:
            self._positive_run = 0.0
            if self.status == STARTING:
                self.status = IDLE
            # Do not pause on a dropped packet/brief coast. Long inactivity is
            # finalized by the WebSocket so device cleanup remains centralized.
            if self.status == RUNNING:
                self._zero_run += dt
                if self._zero_run >= self.zero_grace_s:
                    if self._failed():
                        # Same grace, third meaning: during a test, stopping
                        # ends the ride and keeps everything recorded so far.
                        # Pausing would leave the measurement waiting for a
                        # rider who has already given their answer.
                        self._finish()
                    else:
                        self.status = PAUSED
            elif self.status == COOLDOWN:
                # Same zero-power grace, opposite meaning: after the workout,
                # stopping ends the ride rather than pausing it.
                self._zero_run += dt
                if self._zero_run >= self.zero_grace_s:
                    self._finish()
        return self.state()

    def poll(
        self,
        dt: float = 1.0,
        *,
        now: Optional[float] = None,
        minimum_dt: float = 0.0,
        maximum_dt: Optional[float] = None,
    ) -> dict:
        """Read the attached sources (advancing simulated ones), then tick.

        When ``now`` is supplied it is a monotonic timestamp. The elapsed
        interval is measured between polls rather than assumed to be one
        second. ``minimum_dt`` preserves the old one-sample-per-second
        fallback for callers that intentionally run the loop faster than real
        time. ``maximum_dt`` bounds it from the other side: a poll that
        arrives after a stall did not observe the gap, so the gap is not
        charged to the workout. Idle and paused gaps are never charged to the
        workout when the first positive sample arrives.
        """
        advanced = set()
        for src in (self.power_source, self.cadence_source, self.hr_source):
            if src is None or id(src) in advanced:
                continue
            advanced.add(id(src))
            adv = getattr(src, "advance", None)
            if callable(adv):
                adv()
        p = self.power_source.latest_power() if self.power_source else 0
        cad = self.power_source.latest_cadence() if self.power_source else None
        if cad is None and self.cadence_source is not None:
            cad = self.cadence_source.latest_cadence()
        hr = self.hr_source.latest_hr() if self.hr_source else None
        p = int(p or 0)
        if now is None:
            # An explicit-dt poll is deterministic just like a direct tick.
            # Clear any previous wall-clock baseline so switching back to
            # deterministic replay cannot charge its elapsed time.
            self._poll_clock = None
            self._poll_power_positive = p > 0
            poll_dt = dt
        else:
            now = float(now)
            previous_positive = self._poll_power_positive
            if self._poll_clock is None:
                wall_dt = 0.0
            else:
                wall_dt = max(0.0, now - self._poll_clock)
            self._poll_clock = now
            self._poll_power_positive = p > 0

            floor_dt = max(0.0, float(minimum_dt))
            if maximum_dt is None:
                # Live callers pass their loop cadence; without one, allow a
                # couple of seconds of ordinary lateness but always stay
                # under the grace, so that no single poll can run the
                # zero-power timer out and end a ride by itself. The
                # protection comes from what is charged when the ceiling is
                # crossed (one ordinary sample, below), not from its value.
                ceiling_dt = min(2.0, self.zero_grace_s * 0.9)
            else:
                ceiling_dt = float(maximum_dt)
            ceiling_dt = max(ceiling_dt, floor_dt)
            elapsed_dt = max(wall_dt, floor_dt)
            if elapsed_dt > ceiling_dt:
                # Nothing was measured across the gap, so charge one ordinary
                # sample instead of the whole stall. Never charge nothing:
                # ``elapsed`` has to keep step with the one-per-poll sample
                # stream the ride file is built from.
                elapsed_dt = floor_dt or ceiling_dt or wall_dt
                _log.warning(
                    "ride poll stalled for %.3fs; charging %.3fs to the "
                    "workout clock",
                    wall_dt, elapsed_dt,
                )
            if p > 0 and (
                (self.status in (IDLE, STARTING) and not previous_positive)
                or self.status == PAUSED
            ):
                # There is no way to know how long the rider had been
                # pedalling before this sample, or how long they were paused.
                # Count only the normal sample floor on the transition, never
                # the entire idle/paused wall-clock gap.
                poll_dt = floor_dt
            else:
                poll_dt = elapsed_dt
        return self.tick(power=p, cadence=cad, hr=hr, dt=poll_dt)

    def sync_poll_clock(self, now: Optional[float] = None) -> None:
        """Reset the wall-clock polling baseline after an out-of-band replay."""
        self._poll_clock = None if now is None else float(now)
        self._poll_power_positive = self.current_power > 0

    def stop(self) -> dict:
        """Manual stop/finish."""
        if self.status != FINISHED:
            self._finish()
        return self.state()

    @property
    def has_started(self) -> bool:
        return self._ever_started

    def set_erg_enabled(self, enabled: bool, command_trainer: bool = True) -> bool:
        """Enable/disable ERG without changing prescribed-target display."""
        requested = bool(enabled)
        if requested and not self.erg_available:
            self.erg_enabled = False
            return False
        if (
            requested == self.erg_enabled
            and (not command_trainer or not requested or self._erg_armed)
        ):
            return self.erg_enabled
        self.erg_enabled = requested
        if not command_trainer:
            self._erg_armed = requested
            return self.erg_enabled
        if requested:
            self._trainer_call("start_erg")
            self._erg_armed = True
            target = self.target_watts(min(self.elapsed, self.total_s))
            self.current_target = target
            self._trainer_call("set_target_power", target)
        else:
            self._trainer_call("set_target_power", 0)
            self._trainer_call("stop_erg")
            self._erg_armed = False
        return self.erg_enabled

    def update_sources(
        self, trainer=None, power_source=None, hr_source=None, cadence_source=None
    ) -> None:
        """Replace live BLE role bindings after a per-device disconnect."""
        self.trainer = trainer
        self.power_source = power_source
        self.cadence_source = cadence_source
        self.hr_source = hr_source
        available = bool(
            trainer is not None and getattr(trainer, "erg_available", True)
        )
        if not available:
            self.erg_enabled = False
        self.erg_available = available
        self._erg_armed = bool(
            available and getattr(trainer, "erg_enabled", False)
        )

    def _trainer_call(self, method: str, *args) -> None:
        """Invoke a trainer command, degrading gracefully (no trainer / BLE error)."""
        if self.trainer is None or not self.manage_trainer_commands:
            return
        fn = getattr(self.trainer, method, None)
        if fn is None:
            return
        try:
            fn(*args)
        except Exception:
            _log.warning("trainer %s failed; continuing without ERG", method,
                         exc_info=True)

    # --------------------------------------------------------- finishing
    def _finish(self) -> None:
        self.status = FINISHED
        if self.trainer is not None:
            self._trainer_call("set_target_power", 0)
            self._trainer_call("stop_erg")
        self.erg_enabled = False
        self._erg_armed = False
        if self.autosave and self.user_id is not None and self._ever_started:
            try:
                self._save()
                self.saved = True
            except Exception:
                # Recording must never crash the ride; leave activity_id None.
                _log.warning("could not save the ride", exc_info=True)

    def _save(self) -> None:
        # Imported lazily: saving is the one thing this controller does that
        # needs the database. Keeping it out of module scope is what lets the
        # connector run the same state machine without pulling in
        # numpy/scipy/pandas (tests/test_connector_client.py enforces that).
        from .. import db
        from ..ingest import importer

        self.partial = self._is_whole is not None and not self._is_whole()
        self.activity_id, self.saved_record = importer.save_ride_record(
            user_id=self.user_id,
            started_at=self.started_at or utc_now(),
            duration_s=int(self.elapsed),
            samples=self._samples,
            session_name=self.session.name,
            ftp=self.ftp,
            workout_id=self.workout_id,
            ride_id=self.ride_id,
            partial=self.partial,
        )
        if self.activity_id is None and self.ride_id:
            # The connector's copy was first.
            self.activity_id = db.activity_id_for_hash(
                self.user_id, importer.ride_hash(self.ride_id, self.partial)
            )

    # ------------------------------------------------------------- state
    def state(self) -> dict:
        clamped = min(self.elapsed, self.total_s)
        return {
            "status": self.status,
            "elapsed": round(self.elapsed, 1),
            "total": self.total_s,
            "segment_index": self._block_index(clamped),
            "segment_count": len(self.blocks),
            "target_watts": self.current_target,
            # The rider's ride-wide intensity nudge, so the client can badge it.
            "intensity_bias": round(self.intensity_bias, 2),
            # True while the rider is inside an untargeted (maximal-effort)
            # block. target_watts still carries the ERG resistance the trainer
            # is holding, because the trainer needs a number - but the UI must
            # not present it as a target, or a "no target" sprint announces a
            # target anyway.
            "target_free": self.target_is_free(clamped),
            "power": self.current_power,
            "cadence": round(self.current_cadence, 1)
            if self.current_cadence is not None else None,
            "hr": self.current_hr,
            "progress": round(clamped / self.total_s, 3) if self.total_s else 0.0,
            "ftp": self.ftp,
            "name": self.session.name,
            "activity_id": self.activity_id,
            # Lets the ride page tell "finished, not saved" (autosave off, or
            # the save failed) from "ended before the first pedal stroke".
            "started": self._ever_started,
            "workout_id": self.workout_id,
            "erg_available": self.erg_available,
            "erg_enabled": self.erg_enabled,
            "start_countdown": round(
                max(0.0, self.start_grace_s - self._positive_run), 1
            ) if not self._ever_started else 0.0,
            "no_power_s": round(self._zero_run, 1),
            # Seconds of stillness left before a cooldown finalizes the ride, so
            # the client need not hardcode the grace period.
            "finish_countdown": round(
                max(0.0, self.zero_grace_s - self._zero_run), 1
            ) if self.status == COOLDOWN else 0.0,
        }
