"""Test-free FTP re-estimation from ordinary training rides (issue #539).

An FTP test costs the rider a day of training, so the weekly check estimates
FTP from what the rider already does. Four independent signals each look at
the last ``WINDOW_DAYS`` of rides and return an FTP estimate, a confidence in
[0, 1] and a one-line reason the rider can read:

1. **Power-duration** - a Critical Power fit over the best 2-20 minute
   efforts. The anchor: when it shows power at or above the current FTP, that
   is direct evidence. Training efforts are rarely maximal, so they are only a
   lower bound: a fit BELOW the current FTP is uninformative, never a decline,
   and two separate rides must each reach the current FTP's curve, so a single
   ride (or a sensor glitch inside one) cannot raise FTP on its own.
2. **Heart-rate efficiency** - heart rate at matched power on steady
   sub-threshold sections, recent fortnight against the five weeks before it:
   a line fitted through the baseline, or, when its rides are too alike in
   power to fit one, baseline blocks within ``HR_MATCH_TOLERANCE_W``.
   Lower HR for the same power means more aerobic power, and so does less HR
   drift (aerobic decoupling) on long steady rides: drift changes the size of a
   move, and one it leaves too small to count holds. Rides with no HR are
   skipped, but HR that was recorded and is unusable is never read as a rider
   without HR; a ride more than ``HR_IMPLAUSIBLE_BPM`` off its prediction is left
   out as a sensor fault or illness, and one well above it but inside that
   limit (heat, fatigue) is discounted and never counts toward agreement.
3. **RPE vs expected strain** - each rated ride's intensity factor and duration
   predict an RPE; a rider who keeps reporting easier than predicted has an
   FTP that is too low, and the reverse. The prediction is anchored to the
   same neutral RPE as the per-workout feedback (``importer._neutral_rpe``:
   RPE 8 for a full-dose threshold session).
4. **Cadence stability near threshold** - steadier cadence and more time held
   near threshold. Computed and logged with every check, but weighted 0 in the
   blend until real ramp tests show it predicts anything.

Power samples above ``POWER_SPIKE_W`` (dropouts and spikes such as a 65535 W
reading) are discarded, and isolated samples far above the 30 s around them
are replaced by that local median, before any signal or the floor reads the
stream. An effort far above what the current FTP makes possible is treated as
a sensor fault. A signal that moves FTP needs at least two rides that agree on
the direction.

The blend weights each signal by confidence, shrinks the move toward the
current FTP when overall confidence is low, and caps the weekly change at
``WEEKLY_CAP``. One floor sits under it: holding P watts for 20 minutes shows
an FTP of at least ``FLOOR_FRACTION`` * P, so the result cannot go below that
for the second-best 20-minute hold of the last ``RECENT_DAYS`` (the second
best, so one ride cannot set it alone), and never above the current FTP: the
floor only blocks drops. A drop also needs both kinds of evidence to agree -
effort ratings that felt harder and heart rate higher at matched power (see
``drop_held_back``). Everything here is pure: no database, no clock.
"""
from __future__ import annotations

import datetime as _dt
import math
import warnings
from dataclasses import asdict, dataclass, field
from typing import Iterable, List, Optional, Sequence

import numpy as np

from .metrics.curve import best_rolling_power, fit_cp_wprime
from .metrics.decoupling import aerobic_decoupling
from .metrics.power import normalized_power

WINDOW_DAYS = 49            # seven weeks of rides
HALF_LIFE_DAYS = 21.0       # a three-week-old ride counts half as much
RECENT_DAYS = 14            # "recent" vs "baseline" split for trend signals
WEEKLY_CAP = 0.03           # +/-3% per weekly check
LOW_CONFIDENCE = 0.35       # combined confidence below this is flagged
FULL_CONFIDENCE = 0.6       # combined confidence at which no shrinkage applies
MIN_AGREEING_RIDES = 2      # rides that must point the same way to move FTP
# A drop needs effort ratings AND heart rate pointing down. A rider with no
# heart rate recorded may drop on ratings alone, but only with this many rides
# agreeing; heart rate that was recorded but is faulty or cannot be compared is
# missing confirmation, not a rider without heart rate, and blocks the drop.
RPE_ONLY_DROP_RIDES = 3
# The 20-minute floor: holding P for FLOOR_HOLD_S shows an FTP of at least
# FLOOR_FRACTION * P (the standard 20-minute-test conversion). The floor uses
# the second-best recent hold, so it takes MIN_AGREEING_RIDES rides.
FLOOR_FRACTION = 0.95
FLOOR_HOLD_S = 1200
FLOOR_MIN_VALID = 0.95      # share of the 20 minutes that must be real samples

# No human sustains this for even a second inside a 2-20 minute effort; a
# sample above it is a dropout spike (a 16-bit 65535 W reading) or a fault.
POWER_SPIKE_W = 2000.0
# Under that cutoff, a sample this many times the median of the 30 s around it
# is a spike, not an effort. The median is taken as at least
# SPIKE_MEDIAN_MIN_W so a pedal stroke after coasting (median 0 W) is kept.
SPIKE_MEDIAN_RATIO = 2.5
SPIKE_MEDIAN_WINDOW_S = 31
SPIKE_MEDIAN_MIN_W = 100.0

# Signal 1: power-duration
PD_DURATIONS = (120, 180, 300, 600, 900, 1200)
PD_AGE_DISCOUNT_PER_DAY = 0.0015  # an effort 7 weeks old counts ~7% lower
CP_TO_FTP = 0.96
# A best effort above this multiple of the current FTP for its duration is a
# sensor fault, not a breakthrough: even a badly underestimated FTP is not off
# by this much, and the weekly cap means the truth is reached anyway.
PD_MAX_RATIO = {120: 2.5, 180: 2.2, 300: 2.0, 600: 1.7, 900: 1.6, 1200: 1.5}

# Signal 2: heart-rate efficiency
HR_BLOCK_S = 300
HR_WARMUP_S = 300
HR_STEADY_MIN_IF = 0.50
HR_STEADY_MAX_IF = 0.90
HR_STEADY_MAX_CV = 0.12
HR_MIN_BASE_BLOCKS = 6      # baseline blocks a comparison needs
HR_MIN_RECENT_BLOCKS = 3    # recent blocks, over MIN_AGREEING_RIDES rides
HR_ANOMALY_MIN_BPM = 8.0
HR_ANOMALY_WEIGHT = 0.2
# Heart rate at matched power does not move this far in a fortnight from
# fitness: a ride this far off is a strap fault, illness or heat, and is left
# out (per ride, before averaging) rather than read as a change in FTP.
HR_IMPLAUSIBLE_BPM = 12.0
# A ride's own offset must round to at least 1 bpm before it counts as pointing
# a direction.
HR_POINT_MIN_BPM = 0.5
# The signal's mean offset must be at least this before heart rate points a
# direction at all; below it the reason says "the same" and the signal holds.
HR_NEUTRAL_BPM = 1.0
# With no usable line through the baseline, a recent block is compared only with
# baseline blocks at most this many watts away (inclusive), and among those only
# with the nearest: the ones within HR_MATCH_TIE_W of the closest.
HR_MATCH_TOLERANCE_W = 5.0
HR_MATCH_TIE_W = 1.0
# Those matched powers can still differ by a few watts, and a few watts more
# explain a few bpm more. So there power per heartbeat must also change by at
# least this share, for the signal and for each ride's vote.
HR_POINT_MIN_EF = 0.003
HR_MAX_SHIFT = 0.05
DECOUPLING_MIN_S = 2400
DECOUPLING_STEADY_FRACTION = 0.7
DECOUPLING_GAIN = 0.003   # +0.3% FTP per point of decoupling improvement
DECOUPLING_MAX_NUDGE = 0.015

# Signal 3: RPE vs expected strain. Expected RPE = SCALE * IF^2.32 * hours^0.19.
# SCALE is pinned to the per-workout feedback's own neutral: the planner's
# full-dose 60-minute threshold session (36 min in zone, IF 0.844) is RPE 8,
# exactly as ``importer._neutral_rpe`` has it. That puts an hour at IF 0.65 at
# ~4.4 and a 60-minute VO2max session (IF 0.877) at ~8.8 (neutral 9). A ride
# linked to a typed hard workout uses ``_neutral_rpe`` itself (``Ride.neutral_rpe``).
RPE_THRESHOLD_SESSION_IF = 0.844
RPE_NEUTRAL_THRESHOLD = 8.0
RPE_IF_EXPONENT = 2.32
RPE_SCALE = RPE_NEUTRAL_THRESHOLD / RPE_THRESHOLD_SESSION_IF ** RPE_IF_EXPONENT
RPE_HOURS_EXPONENT = 0.19
RPE_MIN_DURATION_S = 1200
RPE_MIN_IF = 0.5
RPE_RIDE_CLAMP = 0.15
# Ratings must sit at least this far (weighted mean, in RPE points) from what
# the rides' intensity and duration predict before they point a direction;
# closer than that is rounding noise ("about as hard"), and the signal holds.
# One ride's rating must clear the same bar (inclusive) to count as agreeing.
RPE_MIN_EFFECT_POINTS = 0.5

# Signal 4: cadence stability
CAD_BLOCK_S = 180
CAD_MIN_IF = 0.88
CAD_MAX_IF = 1.05
CAD_MAX_NUDGE = 0.01

# Relative weight of each signal in the blend, on top of its confidence.
# Retuned after a three-ride backtest against ramp tests (n=3: reasoned priors,
# not proof). Cadence is 0 - still computed and logged per check so future
# ramp tests can say whether it deserves a weight.
SIGNAL_WEIGHTS = {
    "power_duration": 1.0,
    "hr_efficiency": 0.5,
    "rpe": 0.7,
    "cadence": 0.0,
}


@dataclass(frozen=True)
class Ride:
    """One ride, reduced to what the estimator reads. Streams are 1 Hz."""
    when: _dt.datetime
    duration_s: int
    power: Sequence = ()
    heartrate: Sequence = ()
    cadence: Sequence = ()
    rpe: Optional[int] = None
    # The RPE the per-workout feedback expects of this ride at the current
    # FTP (``importer._neutral_rpe``), when it is a typed hard workout.
    neutral_rpe: Optional[float] = None


@dataclass(frozen=True)
class Signal:
    name: str
    estimate: Optional[float]
    confidence: float
    reason: str
    rides: int = 0           # rides behind the estimate
    # Rides that point the signal's way (RPE and heart rate). A drop on RPE
    # alone needs ``RPE_ONLY_DROP_RIDES`` of them.
    agreeing: int = 0
    # Why an abstaining signal (estimate None) abstained. For heart rate:
    # "no_data" (none recorded in the window - the only one that lets ratings
    # drop FTP on their own), "insufficient" (recorded, but not enough to
    # compare) or "anomalous" (set aside as heat, illness or a sensor fault).
    # Empty when the signal did not abstain.
    abstain: str = ""

    @property
    def weight(self) -> float:
        # A NaN or infinite estimate or confidence is a broken signal, not a
        # vote: left in, NaN fails every comparison in the blend and its cap
        # and comes out as a full +3% step.
        if self.estimate is None or not math.isfinite(self.estimate):
            return 0.0
        if not math.isfinite(self.confidence) or self.confidence <= 0:
            return 0.0
        return self.confidence * SIGNAL_WEIGHTS.get(self.name, 0.0)


@dataclass(frozen=True)
class Estimate:
    current_ftp: float
    estimate: float          # blended, before shrinkage and the weekly cap
    proposed_ftp: float      # what the check proposes, whole watts
    direction: str           # 'up' | 'down' | 'unchanged'
    confidence: float
    low_confidence: bool
    capped: bool
    rides: int
    reasons: List[str] = field(default_factory=list)
    signals: List[Signal] = field(default_factory=list)

    def to_dict(self) -> dict:
        out = asdict(self)
        out["signals"] = [asdict(s) for s in self.signals]
        return out


def _arr(values: Iterable) -> np.ndarray:
    return np.array(
        [np.nan if v is None else float(v) for v in (values or ())], dtype=float
    )


def _age_days(ride: Ride, now: _dt.datetime) -> float:
    return max(0.0, (now - ride.when).total_seconds() / 86400.0)


def recency_weight(age_days: float) -> float:
    return 0.5 ** (max(0.0, age_days) / HALF_LIFE_DAYS)


def in_window(rides: Iterable[Ride], now: _dt.datetime) -> List[Ride]:
    cutoff = now - _dt.timedelta(days=WINDOW_DAYS)
    return [r for r in rides if r.when is not None and cutoff <= r.when <= now]


def _has_channel(values: Sequence) -> bool:
    arr = _arr(values)
    return arr.size > 0 and bool(np.nanmax(np.nan_to_num(arr, nan=0.0)) > 0)


def _hr_recorded(values: Sequence) -> bool:
    """Did a heart-rate device report anything on this ride, good or bad?

    A FIT file or in-app ride without heart rate is stored as ``None`` samples
    (or an empty stream), never as zeros: a 0 is a reading some device sent
    (a strap without skin contact), so it is faulty heart rate, not absent.
    """
    return bool((~np.isnan(_arr(values))).any())


def _rolling_median(arr: np.ndarray, window: int) -> np.ndarray:
    """Centred NaN-aware rolling median; NaN where the window holds no sample."""
    half = window // 2
    padded = np.concatenate((np.full(half, np.nan), arr, np.full(half, np.nan)))
    view = np.lib.stride_tricks.sliding_window_view(padded, 2 * half + 1)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)   # all-NaN windows
        return np.nanmedian(view, axis=1)


def clean_power(values: Iterable) -> np.ndarray:
    """A power stream with dropouts as NaN and spikes replaced.

    Missing, non-finite, negative and above-``POWER_SPIKE_W`` samples are all
    unusable; NaN keeps them out of block means, and ``np.nan_to_num`` turns
    them into 0 W where a rolling window needs a number.

    A sample more than ``SPIKE_MEDIAN_RATIO`` times the median of the
    ``SPIKE_MEDIAN_WINDOW_S`` around it is a spike under the absolute cutoff
    (1999 W in a 150 W ride), and is replaced by that median. A real effort
    longer than half the window carries its own median with it, so only
    isolated samples are touched; every signal and the floor read this stream.
    """
    arr = _arr(values)
    with np.errstate(invalid="ignore"):
        bad = ~np.isfinite(arr) | (arr < 0) | (arr > POWER_SPIKE_W)
    arr[bad] = np.nan
    if arr.size:
        med = _rolling_median(arr, SPIKE_MEDIAN_WINDOW_S)
        with np.errstate(invalid="ignore"):
            spike = arr > SPIKE_MEDIAN_RATIO * np.maximum(med, SPIKE_MEDIAN_MIN_W)
        arr[spike] = med[spike]
    return arr


def _zeroed(power: np.ndarray) -> list:
    return np.nan_to_num(power, nan=0.0).tolist()


def _require_ftp(current: float) -> float:
    value = float(current)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"current FTP must be a positive number, not {current!r}")
    return value


# ------------------------------------------------------- 1. power-duration
def _ride_bests(ride: Ride, current: float, now: _dt.datetime) -> dict:
    """{duration: age-discounted best power} for one ride, faults removed."""
    power = clean_power(ride.power or ())
    if power.size < PD_DURATIONS[0]:
        return {}
    stream = _zeroed(power)
    factor = 1.0 - PD_AGE_DISCOUNT_PER_DAY * _age_days(ride, now)
    best = {}
    for d in PD_DURATIONS:
        if power.size < d:
            continue
        raw = best_rolling_power(stream, d)
        if raw <= 0 or raw > current * PD_MAX_RATIO[d]:
            continue   # nothing there, or a sensor fault rather than an effort
        best[d] = raw * factor
    return best


def _combine_bests(per_ride: Sequence[dict]) -> dict:
    """Best power per duration across rides."""
    best: dict = {}
    for bests in per_ride:
        for d, value in bests.items():
            if value > best.get(d, 0.0):
                best[d] = value
    return best


def _pd_fit(best: dict):
    """(FTP estimate, W' joules or None, basis text) from best efforts, or None."""
    if len(best) < 3:
        return None
    try:
        cp, wprime = fit_cp_wprime(best)
        return (cp * CP_TO_FTP, wprime,
                f"best efforts fit a critical power of {cp:.0f} W")
    except ValueError:
        if 1200 not in best:
            return None
        return best[1200] * 0.95, None, f"best 20 minutes of {best[1200]:.0f} W"


def _ride_reaches(bests: dict, current: float, wprime: Optional[float]) -> bool:
    """Did this ride alone hold power the current FTP says is out of reach?

    Against the fitted curve moved down to the current FTP (same W', CP at
    ``current / CP_TO_FTP``); without a curve, the 20-minute rule.
    """
    if wprime is None:
        return bests.get(1200, 0.0) * 0.95 >= current
    floor_cp = current / CP_TO_FTP
    return any(value >= floor_cp + wprime / d for d, value in bests.items())


def power_duration_signal(
    rides: Sequence[Ride], current: float, now: _dt.datetime
) -> Signal:
    """FTP from the power-duration curve: evidence up, never evidence down.

    Training efforts are a lower bound on what the rider can do - an interval
    at FTP says FTP is at least that, not that it is exactly that - so the fit
    counts only when it is AT OR ABOVE the current FTP. Below it, the rider
    simply did not go all out, and the signal abstains.

    It also takes ``MIN_AGREEING_RIDES`` separate rides that each reached the
    current FTP's curve on their own, so one hard day, or one ride with a
    power-meter fault, cannot move FTP by itself.
    """
    per_ride = [b for b in (_ride_bests(r, current, now) for r in rides) if b]
    best = _combine_bests(per_ride)
    fit = _pd_fit(best)
    if fit is None:
        return Signal("power_duration", None, 0.0,
                      "Power: not enough 2-20 minute efforts in the last 7 weeks "
                      "to fit a power-duration curve.")
    est, wprime, basis = fit
    if est < current:
        return Signal("power_duration", None, 0.0,
                      f"Power: no efforts at or above your current {current:.0f} W "
                      f"FTP recently (best fit about {est:.0f} W). Training "
                      f"efforts are rarely all-out, so this is not read as a drop.")
    agreeing = sum(1 for b in per_ride if _ride_reaches(b, current, wprime))
    if agreeing < MIN_AGREEING_RIDES:
        return Signal("power_duration", None, 0.0,
                      f"Power: best efforts fit an FTP of about {est:.0f} W, but "
                      f"only {agreeing} ride reached your current {current:.0f} W "
                      f"on its own; it takes {MIN_AGREEING_RIDES} that agree.",
                      rides=agreeing)
    coverage = len(best) / float(len(PD_DURATIONS))
    return Signal("power_duration", est, 0.85 * coverage,
                  f"Power: {basis}, an FTP of about {est:.0f} W - at or above "
                  f"your current {current:.0f} W ({agreeing} rides).",
                  rides=agreeing)


# --------------------------------------------------- 2. heart-rate efficiency
def _suitable_blocks(ride: Ride, current: float) -> list:
    """(power, hr) per 5-minute block with steady sub-threshold power and heart
    rate recorded; hr is None where the readings are not a heart's (zeros, or a
    mean outside 60-215 bpm).
    """
    p = clean_power(ride.power)
    h = _arr(ride.heartrate)
    n = min(p.size, h.size)
    blocks = []
    for start in range(HR_WARMUP_S, n - HR_BLOCK_S + 1, HR_BLOCK_S):
        bp = p[start:start + HR_BLOCK_S]
        bh = h[start:start + HR_BLOCK_S]
        recorded = ~np.isnan(bp) & ~np.isnan(bh)
        if recorded.mean() < 0.9:
            continue
        used = recorded & (bh > 0)
        mh = float(np.mean(bh[used])) if used.mean() >= 0.9 else None
        if mh is None or not 60 <= mh <= 215:
            used, mh = recorded, None
        mp = float(np.mean(bp[used]))
        if mp <= 0:
            continue
        if not HR_STEADY_MIN_IF * current <= mp <= HR_STEADY_MAX_IF * current:
            continue
        if float(np.std(bp[used])) / mp > HR_STEADY_MAX_CV:
            continue
        blocks.append((mp, mh))
    return blocks


def _steady_blocks(ride: Ride, current: float):
    """The usable ``_suitable_blocks``, and how many the ride has room for."""
    n = min(len(ride.power or ()), len(ride.heartrate or ()))
    blocks = [b for b in _suitable_blocks(ride, current) if b[1] is not None]
    return blocks, max(0, n - HR_WARMUP_S) // HR_BLOCK_S


def _enough_to_compare(base_blocks: int, recent_blocks: Sequence[int]) -> bool:
    """``recent_blocks`` is the block count of each recent ride that has any."""
    return (base_blocks >= HR_MIN_BASE_BLOCKS
            and sum(recent_blocks) >= HR_MIN_RECENT_BLOCKS
            and len(recent_blocks) >= MIN_AGREEING_RIDES)


def _ride_decoupling(ride: Ride, steady: int, possible: int) -> Optional[float]:
    if possible <= 0 or steady / possible < DECOUPLING_STEADY_FRACTION:
        return None
    p = _zeroed(clean_power(ride.power))[HR_WARMUP_S:]
    h = list(ride.heartrate)[HR_WARMUP_S:]
    return aerobic_decoupling(p, h, min_seconds=DECOUPLING_MIN_S)


def _no_comparison(
    recorded: Sequence[Ride], current: float, now: _dt.datetime
) -> Signal:
    """Why recorded heart rate cannot be compared: faulty, or too little.

    Faulty when the rejected readings are all that stands between these rides
    and a comparison.
    """
    base_n, recent_n, faulty = 0, [], 0
    for ride in recorded:
        blocks = _suitable_blocks(ride, current)
        faulty += any(hr is None for _, hr in blocks)
        if _age_days(ride, now) > RECENT_DAYS:
            base_n += len(blocks)
        elif blocks:
            recent_n.append(len(blocks))
    if faulty and _enough_to_compare(base_n, recent_n):
        return Signal("hr_efficiency", None, 0.0,
                      f"Heart rate: {faulty} ride{'s' if faulty != 1 else ''} "
                      f"had readings no heart produces (a sensor fault?), which "
                      f"leaves too little to compare; heart rate is not used "
                      f"this week.", abstain="anomalous")
    return Signal("hr_efficiency", None, 0.0,
                  "Heart rate: not enough steady rides with heart rate in "
                  "both the last 2 weeks and the 5 weeks before to compare.",
                  abstain="insufficient")


def _matched_baseline(watts: float, bp: np.ndarray, bh: np.ndarray,
                      bw: np.ndarray) -> Optional[tuple]:
    """(power, hr, indices): the means of the baseline blocks nearest
    ``watts``, and which blocks those are. None when none is within
    ``HR_MATCH_TOLERANCE_W``."""
    off = np.abs(bp - watts)
    nearest = float(off.min())
    if nearest > HR_MATCH_TOLERANCE_W:
        return None
    use = off <= min(HR_MATCH_TOLERANCE_W, nearest + HR_MATCH_TIE_W)
    return (float(np.average(bp[use], weights=bw[use])),
            float(np.average(bh[use], weights=bw[use])),
            np.flatnonzero(use).tolist())


def _baseline_used(rides: Iterable[tuple]) -> int:
    """Baseline blocks behind these ``per_ride`` comparisons, each counted
    once however many recent blocks were compared with it."""
    return len(set().union(*(r[6] for r in rides)))


def hr_efficiency_signal(
    rides: Sequence[Ride], current: float, now: _dt.datetime
) -> Signal:
    """FTP from heart rate at matched power, recent fortnight vs before.

    Each recent ride gets its own offset from the baseline. A ride more than
    ``HR_IMPLAUSIBLE_BPM`` off (either way) is left out as a sensor fault or
    illness before anything is averaged, so two opposite faults cannot cancel
    into a clean-looking mean. A ride well above its prediction but inside
    that limit is anomalous: it counts at ``HR_ANOMALY_WEIGHT`` and never
    toward the rides that must agree on a direction. A mean offset that rounds
    to 0 bpm is neutral, and so is one the clean rides do not show on their own.
    HR drift then adjusts the size of the move; direction, agreement and the
    ``HR_MAX_SHIFT`` cap are judged again on what is left.

    The offset is always bpm at matched power. When the baseline gives no
    usable line, recent blocks with no baseline block near their power are left
    out, and with too few left the signal abstains: power per heartbeat at
    different powers says which powers were ridden, not how fit the rider is.
    Only recent rides that are neither left out nor anomalous, and the baseline
    blocks they were compared with, count toward the minimums and confidence.
    """
    base = []                      # (power, hr, weight)
    recent_rides = []              # (age, [(p, hr)], decoupling or None)
    base_dec = []
    recorded = [r for r in rides if _hr_recorded(r.heartrate)]
    if not recorded:
        return Signal("hr_efficiency", None, 0.0,
                      "Heart rate: none recorded in the last 7 weeks.",
                      abstain="no_data")
    for ride in recorded:
        blocks, possible = _steady_blocks(ride, current)
        age = _age_days(ride, now)
        dec = _ride_decoupling(ride, len(blocks), possible)
        if age > RECENT_DAYS:
            base.extend((p, h, recency_weight(age)) for p, h in blocks)
            if dec is not None:
                base_dec.append(dec)
        elif blocks:
            recent_rides.append((age, blocks, dec))
    if not _enough_to_compare(len(base), [len(b) for _, b, _ in recent_rides]):
        return _no_comparison(recorded, current, now)
    bp = np.array([b[0] for b in base])
    bh = np.array([b[1] for b in base])
    bw = np.array([b[2] for b in base])
    slope = intercept = None
    if float(np.std(bp)) >= 8.0:
        slope, intercept = np.polyfit(bp, bh, 1, w=np.sqrt(bw))
        if not 0.05 <= slope <= 1.5:
            slope = intercept = None

    def _status(resid: float) -> str:
        if abs(resid) > HR_IMPLAUSIBLE_BPM:
            return "excluded"
        return "anomalous" if resid > threshold else "clean"

    def _too_little(unused: int = 0) -> Signal:
        without = (f", leaving out {unused} recent "
                   f"ride{'s' if unused != 1 else ''} with heart rate far from "
                   f"what the power predicts (heat, illness or a strap fault?)"
                   if unused else "")
        # A line is fitted through enough baseline, so only recent riding can
        # fall short of it.
        what = ("too little steady riding in the last 2 weeks to compare with "
                "the 5 weeks before" if slope is not None else
                f"too little steady riding at closely matched power between "
                f"the last 2 weeks and the 5 weeks before to compare (only the "
                f"closest within {HR_MATCH_TOLERANCE_W:.0f} W counts)")
        return Signal("hr_efficiency", None, 0.0,
                      f"Heart rate: {what}{without}.", abstain="insufficient")

    # Per recent ride: (age, blocks, dec, offset bpm, shift, status, indices of
    # the baseline blocks it was compared with)
    per_ride = []
    if slope is not None:
        resid_sd = max(2.0, float(np.sqrt(np.average(
            (bh - (intercept + slope * bp)) ** 2, weights=bw))))
        threshold = max(2.5 * resid_sd, HR_ANOMALY_MIN_BPM)
        for age, blocks, dec in recent_rides:
            rp = np.array([b[0] for b in blocks])
            rh = np.array([b[1] for b in blocks])
            resid = float(np.mean(rh - (intercept + slope * rp)))
            # bpm lower at matched power -> watts more at matched HR
            shift = (-resid / slope) / float(np.mean(rp))
            # The line goes through every baseline block.
            per_ride.append((age, blocks, dec, resid, shift, _status(resid),
                             range(len(base))))
    else:
        threshold = HR_ANOMALY_MIN_BPM
        for age, blocks, dec in recent_rides:
            matched = [(p, h, m) for p, h in blocks
                       if (m := _matched_baseline(p, bp, bh, bw)) is not None]
            if not matched:
                continue
            resid = float(np.mean([h - mh for _, h, (_, mh, _) in matched]))
            # Power per beat against the same matched blocks. Up to the
            # tolerance the powers still differ, and a few watts more explain a
            # few bpm more; then this is about zero (the band below holds) or
            # points the other way from the bpm offset (the sign gate holds).
            shift = float(np.mean([(p / h) / (mp / mh)
                                   for p, h, (mp, mh, _) in matched])) - 1.0
            per_ride.append((age, [(p, h) for p, h, _ in matched], dec, resid,
                             shift, _status(resid),
                             {i for _, _, (_, _, idx) in matched for i in idx}))
        # Hold the comparable part to the minimums the whole window met.
        if not _enough_to_compare(_baseline_used(per_ride),
                                  [len(r[1]) for r in per_ride]):
            return _too_little()

    total = len(per_ride)
    kept = [r for r in per_ride if r[5] != "excluded"]
    excluded = total - len(kept)
    anomalous = sum(1 for r in kept if r[5] == "anomalous")
    clean = len(kept) - anomalous
    limit = f"{HR_IMPLAUSIBLE_BPM:.0f} bpm"
    if len(kept) < MIN_AGREEING_RIDES:
        return Signal("hr_efficiency", None, 0.0,
                      f"Heart rate: {excluded} of {total} recent rides were "
                      f"more than {limit} off what their power predicts - more "
                      f"than fitness changes in two weeks, so they read as a "
                      f"sensor fault or illness; heart rate is not used this "
                      f"week.", rides=total, abstain="anomalous")
    if anomalous and (anomalous * 2 > len(kept) or clean < MIN_AGREEING_RIDES):
        off = (f" and {excluded} more {'were' if excluded != 1 else 'was'} more "
               f"than {limit} off" if excluded else "")
        return Signal("hr_efficiency", None, 0.0,
                      f"Heart rate: {anomalous} of {total} recent rides had "
                      f"heart rate well above what their power predicts{off} "
                      f"(heat, illness or a strap fault?); heart rate is not "
                      f"used this week.", rides=total, abstain="anomalous")
    # Only clean rides support the comparison: one left out or discounted above
    # adds nothing to the minimums or confidence, nor do the baseline blocks
    # only it was compared with.
    supporting = [r for r in kept if r[5] == "clean"]
    n_base = _baseline_used(supporting)
    if not _enough_to_compare(n_base, [len(r[1]) for r in supporting]):
        return _too_little(total - clean)

    def _discount(r) -> float:
        return HR_ANOMALY_WEIGHT if r[5] == "anomalous" else 1.0

    def _means(rides) -> tuple:
        """Weighted mean (bpm offset, shift) of these rides."""
        weights = [recency_weight(r[0]) * len(r[1]) * _discount(r) for r in rides]
        return (float(np.average([r[3] for r in rides], weights=weights)),
                float(np.average([r[4] for r in rides], weights=weights)))

    mean_resid, shift = _means(kept)
    clean_resid, clean_shift = _means(supporting)
    # The fitted line already allows for the power difference.
    min_shift = HR_POINT_MIN_EF if slope is None else 0.0
    disagree = None
    if abs(mean_resid) < HR_NEUTRAL_BPM:
        shift = 0.0
        detail = "at matched power your heart rate is the same as 2-7 weeks ago"
    elif abs(shift) < min_shift:
        shift = 0.0
        detail = "your power per heartbeat is the same as 2-7 weeks ago"
    elif -mean_resid * shift <= 0:
        # The mean bpm offset and the mean per-ride shift in watts can disagree
        # on the sign: each ride's bpm is turned into a share of its own power,
        # so rides at different powers weigh differently in the two. A signal
        # must not say "lower" and point down: hold.
        disagree = (f"the {len(kept)} recent rides do not agree on a direction "
                    f"at matched power")
    elif (abs(clean_resid) < HR_NEUTRAL_BPM or abs(clean_shift) < min_shift
          or clean_resid * mean_resid <= 0 or clean_shift * shift <= 0):
        # Anomalous rides may change the size of a move, never supply its
        # direction: without them this is no change, or one the other way.
        disagree = (f"on their own, the {clean} recent rides with normal heart "
                    f"rate do not show the change the average does")
    else:
        detail = (f"at matched power your heart rate is "
                  f"{abs(mean_resid):.0f} bpm "
                  f"{'lower' if mean_resid < 0 else 'higher'} than 2-7 "
                  f"weeks ago")
    # Left-out and anomalous rides cut confidence too, not only their weight
    # relative to the other recent rides. Matching blocks without a fitted line
    # is the weaker comparison.
    conf_scale = (1.0 if slope is not None else 0.8) * clean / float(total)
    n_recent = sum(len(r[1]) for r in supporting)
    conf = 0.6 * conf_scale * min(1.0, n_recent / 12.0) * min(1.0, n_base / 12.0)

    notes = ""
    if anomalous:
        # True by construction: anomalous rides carry HR_ANOMALY_WEIGHT of
        # their weight in the mean above.
        notes += (f"; {anomalous} ride{'s' if anomalous != 1 else ''} with "
                  f"unusually high heart rate for the power (heat, illness or "
                  f"fatigue?) counted less")
    if excluded:
        notes += (f"; {excluded} ride{'s' if excluded != 1 else ''} more than "
                  f"{limit} off left out as a sensor fault or illness")

    if disagree:
        return Signal("hr_efficiency", float(current), 0.5 * conf,
                      f"Heart rate: {disagree}; holding{notes}.",
                      rides=total, agreeing=0)

    # Only rides with normal heart rate can agree on a direction, and only
    # when their own offset is big enough to point one (it rounds to >= 1 bpm).
    def _points(r) -> bool:
        # The ride's own bpm offset on the same side as the mean's, and its own
        # shift with the signal's and outside the same band.
        return (r[5] == "clean" and abs(r[3]) >= HR_POINT_MIN_BPM
                and r[3] * mean_resid > 0 and r[4] * shift > 0
                and abs(r[4]) >= min_shift)

    agreeing = sum(1 for r in kept if _points(r))
    if shift != 0 and agreeing < MIN_AGREEING_RIDES:
        # One ride pointing a direction is a day, not a trend.
        return Signal("hr_efficiency", float(current), 0.5 * conf,
                      f"Heart rate: {detail}, but only {agreeing} of the "
                      f"{clean} rides with normal heart rate point that way; "
                      f"holding{notes}.", rides=total, agreeing=agreeing)

    def _after_drift(rides, offset: float, move: float) -> tuple:
        """(change in bpm offset, nudge, final shift, drift or None): ``move``
        capped and adjusted for these rides' HR drift. The offset shrinks or
        grows in step with the move. Both changes are exactly 0 when drift
        adjusts nothing, so adding them cannot move a value off a threshold."""
        # Capped before the nudge too: drift never makes up for the part of a
        # move the cap took off.
        capped = max(-HR_MAX_SHIFT, min(HR_MAX_SHIFT, move))
        recent = [(r[2], _discount(r)) for r in rides if r[2] is not None]
        if not base_dec or not recent:
            return 0.0, 0.0, capped, None
        # Heat or illness raises drift too, so an anomalous ride's drift is
        # discounted like its heart rate. The mean alone would not do it: with
        # only anomalous rides the discount cancels out, so the nudge is also
        # scaled by the share of the evidence left after discounting.
        weights = [w for _, w in recent]
        drift = float(np.average([d for d, _ in recent], weights=weights))
        nudge = DECOUPLING_GAIN * (float(np.mean(base_dec)) - drift)
        nudge = max(-DECOUPLING_MAX_NUDGE, min(DECOUPLING_MAX_NUDGE, nudge))
        nudge *= sum(weights) / len(weights)
        # Nor may it flip the direction heart rate points: at most it cancels.
        if (move + nudge) * move < 0:
            nudge = -move
        final = max(-HR_MAX_SHIFT, min(HR_MAX_SHIFT, capped + nudge))
        return offset * (nudge / move), nudge, final, drift

    dec_note = ""
    # Drift adjusts the size of a move heart rate already points to; it never
    # sets the direction alone (no move when heart rate is the same). What is
    # left is held to the same bars as the move was: outside the neutral bands,
    # also for the clean rides on their own drift, and with enough of them
    # still pointing that way.
    if shift != 0:
        resid_nudge, _, final, drift = _after_drift(kept, mean_resid, shift)
        clean_resid_nudge, clean_nudge, clean_final, clean_drift = _after_drift(
            supporting, clean_resid, clean_shift)

        def _drift_note(value: Optional[float], where: str) -> str:
            if value is None:
                return ""
            before = float(np.mean(base_dec))
            if abs(before - value) < 0.5:
                return ""
            return f"; HR drift on {where} {value:.1f}% vs {before:.1f}% before"

        dec_note = _drift_note(drift, "long steady rides")
        # A hold the clean rides decide quotes their drift, not the average
        # with the anomalous rides in it.
        clean_note = _drift_note(clean_drift, "those rides")

        def _still_points(r) -> bool:
            resid = r[3] + clean_resid_nudge
            move = r[4] + clean_nudge
            return (_points(r) and abs(resid) >= HR_POINT_MIN_BPM
                    and resid * mean_resid > 0 and move * shift > 0
                    and abs(move) >= min_shift)

        less_more = "less" if shift < 0 else "more"
        agreeing = sum(1 for r in supporting if _still_points(r))
        held = None
        if abs(mean_resid + resid_nudge) < HR_NEUTRAL_BPM or abs(final) < min_shift:
            held = (f"with {less_more} HR drift on long steady rides that is "
                    f"too small to count")
        elif (abs(clean_resid + clean_resid_nudge) < HR_NEUTRAL_BPM
              or abs(clean_final) < min_shift):
            held = (f"with {less_more} HR drift on long steady rides that is "
                    f"too small to count on the {clean} rides with normal "
                    f"heart rate")
            dec_note = clean_note
        elif agreeing < MIN_AGREEING_RIDES:
            held = (f"allowing for HR drift only {agreeing} of the {clean} "
                    f"rides with normal heart rate point that way")
            dec_note = clean_note
        if held:
            return Signal("hr_efficiency", float(current), 0.5 * conf,
                          f"Heart rate: {detail}, but {held}; "
                          f"holding{dec_note}{notes}.", rides=total,
                          agreeing=agreeing)
        shift = final
    est = current * (1.0 + shift)
    pct = f" ({shift * 100:+.1f}%)" if abs(shift) >= 0.0005 else ""
    return Signal("hr_efficiency", est, conf,
                  f"Heart rate: {detail}{pct}{dec_note}{notes}.", rides=total,
                  agreeing=agreeing)


# ------------------------------------------------------ 3. RPE vs strain
def expected_rpe(intensity: float, duration_s: float, scale: float = RPE_SCALE) -> float:
    """The RPE a ride of this intensity factor and duration should feel like."""
    hours = max(duration_s, 1.0) / 3600.0
    value = scale * max(intensity, 0.0) ** RPE_IF_EXPONENT * hours ** RPE_HOURS_EXPONENT
    return max(1.0, min(10.0, value))


def implied_intensity(rpe: float, duration_s: float, scale: float = RPE_SCALE) -> float:
    """Inverse of ``expected_rpe``: the IF a reported RPE says the ride was."""
    hours = max(duration_s, 1.0) / 3600.0
    return (float(rpe) / (scale * hours ** RPE_HOURS_EXPONENT)) ** (1.0 / RPE_IF_EXPONENT)


def rpe_intensity(
    duration_s: float, power: Sequence, current: float
) -> Optional[float]:
    """The ride's IF if its rating can enter ``rpe_signal``, else None.

    A rating counts only on a ride of 20+ minutes with a power channel and real
    intensity against the training FTP. Shared with the ride-rating replies so
    they say "feeds the weekly check" exactly when it will.
    """
    if duration_s < RPE_MIN_DURATION_S or not _has_channel(power):
        return None
    intensity = normalized_power(_zeroed(clean_power(power))) / current
    return intensity if intensity >= RPE_MIN_IF else None


def rpe_signal(rides: Sequence[Ride], current: float, now: _dt.datetime) -> Signal:
    """FTP from how hard rides felt against how hard they should have felt.

    A ride linked to a typed hard workout is expected to feel like its own
    ``neutral_rpe`` (the per-workout feedback's number); the curve is rescaled
    for that ride so its neutral rating implies exactly the current FTP. Any
    other ride uses the curve as calibrated, which agrees with that neutral
    for a full-dose threshold session.

    Past a full threshold dose the curve keeps climbing, but the per-workout
    feedback never expects more than its neutral there ("extra time in zone is
    a different stimulus, not proof"). So for such a ride every rating from
    that neutral up to the curve's value reads as neutral: below it says FTP is
    low, above the curve says it is high.
    """
    ratios, weights, gaps = [], [], []
    for ride in rides:
        if ride.rpe is None or not 1 <= int(ride.rpe) <= 10:
            continue
        intensity = rpe_intensity(ride.duration_s, ride.power, current)
        if intensity is None:
            continue
        rpe = int(ride.rpe)
        hours = ride.duration_s / 3600.0
        # Unclamped, so it inverts exactly.
        curve = RPE_SCALE * intensity ** RPE_IF_EXPONENT * hours ** RPE_HOURS_EXPONENT
        if ride.neutral_rpe is not None and 1 <= float(ride.neutral_rpe) <= 10:
            low = high = float(ride.neutral_rpe)
        else:
            low, high = min(curve, RPE_NEUTRAL_THRESHOLD), curve
        if rpe < low:
            expected = low
        elif rpe > high:
            expected = high
        else:
            expected = float(rpe)        # inside the neutral band
        # The curve rescaled through ``expected`` at this ride's intensity,
        # inverted at the reported RPE: the FTP that makes it feel like that.
        implied = (expected / rpe) ** (1.0 / RPE_IF_EXPONENT)
        ratio = max(1 - RPE_RIDE_CLAMP, min(1 + RPE_RIDE_CLAMP, implied))
        w = recency_weight(_age_days(ride, now))
        w *= min(1.0, (intensity - RPE_MIN_IF) / 0.25)
        if rpe in (1, 10):   # the scale's ends are censored
            w *= 0.5
        if w <= 0:
            continue
        ratios.append(ratio)
        weights.append(w)
        gaps.append(expected - rpe)
    if len(ratios) < 2:
        return Signal("rpe", None, 0.0,
                      "Effort ratings: fewer than 2 rated rides of 20+ minutes "
                      "with real intensity in the last 7 weeks.",
                      abstain="no_data")
    r = np.array(ratios)
    w = np.array(weights)
    mean = float(np.average(r, weights=w))
    spread = float(np.sqrt(np.average((r - mean) ** 2, weights=w)))
    conf = 0.6 * min(1.0, len(r) / 6.0) * max(0.3, 1.0 - spread / 0.1)
    gap = float(np.average(gaps, weights=w))
    # Neutral ratings stay in the mean but are not votes for a direction.
    side = 1.0 if mean > 1.0 else -1.0
    agreeing = sum(1 for g, x in zip(gaps, ratios)
                   if g * side >= RPE_MIN_EFFECT_POINTS and (x - 1.0) * side > 0)
    if abs(gap) < RPE_MIN_EFFECT_POINTS:
        # Too close to the prediction to point anywhere: hold.
        return Signal("rpe", float(current), conf,
                      f"Effort ratings: {len(r)} rated rides felt about as "
                      f"hard as their intensity and duration predict.",
                      rides=len(r), agreeing=0)
    if (gap > 0) != (mean > 1.0) or mean == 1.0:
        # The effect size and the clamped per-ride ratios disagree on the
        # direction (a few far-off rides can outweigh the rest in one and not
        # the other). A signal must not say "easier" and point down: hold.
        return Signal("rpe", float(current), 0.5 * conf,
                      f"Effort ratings: {len(r)} rated rides do not agree on a "
                      f"direction; holding.",
                      rides=len(r), agreeing=0)
    if mean != 1.0 and agreeing < MIN_AGREEING_RIDES:
        return Signal("rpe", float(current), 0.5 * conf,
                      f"Effort ratings: only {agreeing} of {len(r)} rated rides "
                      f"point {'up' if mean > 1 else 'down'}; holding.",
                      rides=len(r), agreeing=agreeing)
    est = current * mean
    if gap > 0:
        feel = f"{gap:.1f} points easier than their intensity and duration predict"
    else:
        feel = f"{-gap:.1f} points harder than their intensity and duration predict"
    return Signal("rpe", est, conf,
                  f"Effort ratings: {len(r)} rated rides felt {feel} "
                  f"(FTP about {est:.0f} W).", rides=len(r), agreeing=agreeing)


# ------------------------------------------------ 4. cadence stability
def _threshold_cadence_cvs(ride: Ride, current: float) -> List[float]:
    p = clean_power(ride.power)
    c = _arr(ride.cadence)
    n = min(p.size, c.size)
    out = []
    for start in range(0, n - CAD_BLOCK_S + 1, CAD_BLOCK_S):
        bp = p[start:start + CAD_BLOCK_S]
        bc = c[start:start + CAD_BLOCK_S]
        valid = ~np.isnan(bp) & ~np.isnan(bc) & (bc > 20)
        if valid.mean() < 0.9:
            continue
        mp = float(np.mean(bp[valid]))
        if not CAD_MIN_IF * current <= mp <= CAD_MAX_IF * current:
            continue
        mc = float(np.mean(bc[valid]))
        out.append(float(np.std(bc[valid])) / mc)
    return out


def cadence_signal(rides: Sequence[Ride], current: float, now: _dt.datetime) -> Signal:
    base, recent = [], []
    for ride in rides:
        if not _has_channel(ride.cadence):
            continue
        cvs = _threshold_cadence_cvs(ride, current)
        (recent if _age_days(ride, now) <= RECENT_DAYS else base).extend(cvs)
    if len(base) < 3 or len(recent) < 3:
        return Signal("cadence", None, 0.0,
                      "Cadence: not enough time near threshold with cadence "
                      "data to compare.")
    base_cv = float(np.mean(base))
    recent_cv = float(np.mean(recent))
    steadier = (base_cv - recent_cv) / base_cv if base_cv > 0 else 0.0
    # Time held near threshold per week, recent fortnight vs the weeks before.
    base_weeks = (WINDOW_DAYS - RECENT_DAYS) / 7.0
    time_ratio = (len(recent) / (RECENT_DAYS / 7.0)) / (len(base) / base_weeks)
    nudge = 0.1 * steadier + 0.004 * max(-1.0, min(1.0, math.log2(time_ratio)))
    nudge = max(-CAD_MAX_NUDGE, min(CAD_MAX_NUDGE, nudge))
    conf = 0.25 * min(1.0, len(recent) / 6.0) * min(1.0, len(base) / 6.0)
    word = "steadier" if recent_cv <= base_cv else "less steady"
    return Signal("cadence", current * (1.0 + nudge), conf,
                  f"Cadence: {word} near threshold (variation "
                  f"{recent_cv * 100:.1f}% vs {base_cv * 100:.1f}% before) "
                  f"({nudge * 100:+.1f}%).")


# ------------------------------------------------------ threshold floor
def held_for_20(ride: Ride) -> float:
    """Best 20-minute average power of one ride, dropouts left out.

    A dropout (a missing, zero or spiked sample) is not the rider easing off,
    so it is excluded from the mean instead of averaged in as 0 W; a window
    counts only when ``FLOOR_MIN_VALID`` of it is real samples.
    """
    p = clean_power(ride.power or ())
    if p.size < FLOOR_HOLD_S:
        return 0.0
    valid = np.isfinite(p) & (p > 0)
    vals = np.where(valid, p, 0.0)
    sums = np.concatenate(([0.0], np.cumsum(vals)))
    counts = np.concatenate(([0], np.cumsum(valid)))
    win_sum = sums[FLOOR_HOLD_S:] - sums[:-FLOOR_HOLD_S]
    win_n = counts[FLOOR_HOLD_S:] - counts[:-FLOOR_HOLD_S]
    ok = win_n >= FLOOR_MIN_VALID * FLOOR_HOLD_S
    if not ok.any():
        return 0.0
    return float(np.max(win_sum[ok] / win_n[ok]))


def threshold_holds(
    rides: Sequence[Ride], current: float, now: _dt.datetime
) -> List[float]:
    """Best 20-minute hold of each ride in the last ``RECENT_DAYS``.

    Any hold counts, whatever its share of the current FTP: the floor it sets
    (``threshold_floor``) is relative to the hold, not to the FTP. A hold
    above the 20-minute sensor-fault ratio is left out like any other
    implausible effort.
    """
    current = _require_ftp(current)
    holds = []
    for ride in rides:
        if _age_days(ride, now) > RECENT_DAYS:
            continue
        held = held_for_20(ride)
        if 0 < held <= PD_MAX_RATIO[1200] * current:
            holds.append(held)
    return holds


def _usable_holds(holds: Iterable[float]) -> List[float]:
    out = []
    for h in holds or ():
        try:
            value = float(h)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value) and value > 0:
            out.append(value)
    return sorted(out, reverse=True)


def threshold_floor(holds: Iterable[float], current: float) -> Optional[float]:
    """The lowest FTP the recent 20-minute holds allow, or None.

    ``FLOOR_FRACTION`` of the second-best hold: one ride cannot set the floor
    on its own. NaN, infinite and non-positive holds are ignored.

    Capped at ``current``: the floor only ever blocks a drop, it never raises
    FTP. Holds above FTP reach the estimate through the power-duration signal.
    """
    usable = _usable_holds(holds)
    if len(usable) < MIN_AGREEING_RIDES:
        return None
    return min(float(current), FLOOR_FRACTION * usable[MIN_AGREEING_RIDES - 1])


# ------------------------------------------------------------- blend
def _points_down(signal: Optional[Signal], current: float) -> bool:
    """A signal counts toward a drop only with weight, an estimate below
    current FTP, and ``MIN_AGREEING_RIDES`` rides pointing that way. Each
    signal holds at current FTP (no direction) below its minimum effect size:
    ``HR_NEUTRAL_BPM`` (and ``HR_POINT_MIN_EF`` without a fitted line) and
    ``RPE_MIN_EFFECT_POINTS``."""
    return (signal is not None and signal.weight > 0
            and signal.estimate < current
            and signal.agreeing >= MIN_AGREEING_RIDES)


def drop_held_back(signals: Sequence[Signal], current: float) -> Optional[str]:
    """Why a drop is not allowed, or None when it is.

    A drop needs both kinds of evidence: effort ratings that felt harder AND
    heart rate higher at matched power. A rider with no heart rate recorded may
    drop on ratings alone with ``RPE_ONLY_DROP_RIDES`` agreeing rides. Heart
    rate that was recorded but abstained for any other reason - set aside as
    anomalous, too little to compare, or a reason not known here - is missing
    confirmation and holds the drop back. Raises are not gated here.
    """
    by_name = {s.name: s for s in signals}
    rpe, hr = by_name.get("rpe"), by_name.get("hr_efficiency")
    rpe_down, hr_down = _points_down(rpe, current), _points_down(hr, current)
    if rpe_down and hr_down:
        return None
    # A missing heart-rate signal is no heart-rate data, not an anomaly.
    if hr is None:
        hr_abstain = "no_data"
    else:
        hr_abstain = hr.abstain if hr.estimate is None else ""
    if rpe_down:
        if hr_abstain == "no_data":
            if rpe.agreeing >= RPE_ONLY_DROP_RIDES:
                return None
            return (f"Rides felt harder on {rpe.agreeing}, but with no heart "
                    f"rate to confirm it a drop needs {RPE_ONLY_DROP_RIDES} "
                    f"— no drop.")
        if hr_abstain == "anomalous":
            return ("Rides felt harder, but heart rate was set aside this week "
                    "(heat, illness or a sensor fault?), so nothing confirms "
                    "it — no drop.")
        if hr_abstain == "insufficient":
            return ("Rides felt harder, but there is not enough comparable "
                    "heart rate to confirm it — no drop.")
        if hr.estimate is not None and hr.estimate > current:
            return ("Rides felt harder, but heart rate is lower at matched "
                    "power — no drop.")
        return "Rides felt harder, but heart rate does not confirm it — no drop."
    if hr_down:
        if rpe is None or rpe.estimate is None:
            return ("Heart rate is higher at matched power, but there are not "
                    "enough effort ratings to confirm it — no drop.")
        return ("Heart rate is higher at matched power, but rides did not feel "
                "harder — no drop.")
    return ("Neither effort ratings nor heart rate point down together "
            "— no drop.")


def blend(current: float, signals: Sequence[Signal], rides: int = 0,
          holds: Sequence[float] = ()) -> Estimate:
    """Blend the signals into one proposal.

    ``holds`` are the recent 20-minute holds, one per ride
    (``threshold_holds``); the result cannot go below ``threshold_floor`` of
    them, which is never above ``current``.
    """
    current = _require_ftp(current)
    usable = [s for s in signals if s.weight > 0]
    if usable:
        total = sum(s.weight for s in usable)
        blended = sum(s.weight * s.estimate for s in usable) / total
        confidence = 1.0 - float(np.prod([1.0 - s.confidence for s in usable]))
    else:
        blended, confidence = float(current), 0.0
    shrink = min(1.0, confidence / FULL_CONFIDENCE)
    raw = current + (blended - current) * shrink
    floor = threshold_floor(holds, current)
    floored = floor is not None and raw < floor
    if floored:
        raw = floor
        ranked_holds = _usable_holds(holds)
        held = ranked_holds[MIN_AGREEING_RIDES - 1]
        on = sum(1 for h in ranked_holds if h >= held)
    limit = current * WEEKLY_CAP
    capped = abs(raw - current) > limit
    proposed = current + max(-limit, min(limit, raw - current))
    # Whole watts, rounded INSIDE the cap: 217 W + 3% is 223.5, and rounding
    # that to 224 would be a 3.2% step.
    # And at or above the floor: 0.95 * 190 W is 180.5, and round() makes
    # that 180.
    # The floor never reaches above the whole-watt current FTP: at 250.4 W,
    # ceil(250.4) is 251, which would turn a floored drop into a raise.
    current_w = int(round(current))
    hi = math.floor(current + limit)
    lo = math.ceil(current - limit)
    if floor is not None:
        lo = max(lo, min(hi, current_w, math.ceil(floor - 1e-9)))
    proposed_w = min(hi, max(lo, int(round(proposed))))
    held_back = (drop_held_back(signals, current)
                 if proposed_w < current_w else None)
    if held_back:
        proposed_w, capped = current_w, False
    if proposed_w > current_w:
        direction = "up"
    elif proposed_w < current_w:
        direction = "down"
    else:
        direction = "unchanged"
        proposed_w = current_w
    ranked = sorted(usable, key=lambda s: s.weight, reverse=True)
    reasons = [s.reason for s in ranked[:3]]
    # Only the reason that decided the result: a held-back drop is computed
    # after the floor, so when both apply the hold-back is what decided, and
    # the floor (which still allowed some drop) goes unmentioned.
    if held_back:
        reasons.insert(0, held_back)
    elif floored:
        reasons.insert(0, f"Held {held:.0f} W for 20 min on {on} rides "
                          f"→ FTP at least {floor:.0f} W.")
    if capped:
        reasons.append(f"Change limited to {WEEKLY_CAP * 100:.0f}% per week "
                       f"(the evidence points to about {raw:.0f} W).")
    if not usable:
        reasons.extend(s.reason for s in signals[:2])
    return Estimate(
        current_ftp=float(current),
        estimate=round(float(blended), 1),
        proposed_ftp=float(proposed_w),
        direction=direction,
        confidence=round(confidence, 3),
        low_confidence=confidence < LOW_CONFIDENCE,
        capped=capped,
        rides=rides,
        reasons=reasons,
        signals=list(signals),
    )


def estimate_ftp_from_rides(
    rides: Iterable[Ride], current_ftp: float, now: _dt.datetime
) -> Estimate:
    """Run all four signals over the window and blend them."""
    current_ftp = _require_ftp(current_ftp)
    window = in_window(rides, now)
    holds = threshold_holds(window, current_ftp, now)
    signals = [
        power_duration_signal(window, current_ftp, now),
        hr_efficiency_signal(window, current_ftp, now),
        rpe_signal(window, current_ftp, now),
        cadence_signal(window, current_ftp, now),
    ]
    return blend(current_ftp, signals, rides=len(window), holds=holds)
