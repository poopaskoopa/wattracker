"""Test-free FTP re-estimation from ordinary training rides (issue #539).

An FTP test costs the rider a day of training, so the weekly check estimates
FTP from what the rider already does. Four independent signals each look at
the last ``WINDOW_DAYS`` of rides and return an FTP estimate, a confidence in
[0, 1] and a one-line reason the rider can read:

1. **Power-duration** - a Critical Power fit over the best 2-20 minute
   efforts. The anchor: when it shows power above the current FTP, that is
   direct evidence. Training efforts are rarely maximal, though, so a fit well
   BELOW the current FTP is treated as uninformative rather than as a decline.
2. **Heart-rate efficiency** - heart rate at matched power on steady
   sub-threshold sections, recent fortnight against the five weeks before it.
   Lower HR for the same power means more aerobic power, and so does less HR
   drift (aerobic decoupling) on long steady rides. Rides with no HR are
   skipped; a ride whose HR is far above what its power predicts (heat,
   illness, fatigue) is discounted rather than trusted.
3. **RPE vs expected strain** - each rated ride's intensity factor and duration
   predict an RPE; a rider who keeps reporting easier than predicted has an
   FTP that is too low, and the reverse.
4. **Cadence stability near threshold** - steadier cadence and more time held
   near threshold. A small nudge only.

The blend weights each signal by confidence, shrinks the move toward the
current FTP when overall confidence is low, and caps the weekly change at
``WEEKLY_CAP``. Everything here is pure: no database, no clock.
"""
from __future__ import annotations

import datetime as _dt
import math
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

# Signal 1: power-duration
PD_DURATIONS = (120, 180, 300, 600, 900, 1200)
PD_AGE_DISCOUNT_PER_DAY = 0.0015  # an effort 7 weeks old counts ~7% lower
CP_TO_FTP = 0.96

# Signal 2: heart-rate efficiency
HR_BLOCK_S = 300
HR_WARMUP_S = 300
HR_STEADY_MIN_IF = 0.50
HR_STEADY_MAX_IF = 0.90
HR_STEADY_MAX_CV = 0.12
HR_ANOMALY_MIN_BPM = 8.0
HR_ANOMALY_WEIGHT = 0.2
HR_MAX_SHIFT = 0.08
DECOUPLING_MIN_S = 2400
DECOUPLING_STEADY_FRACTION = 0.7
DECOUPLING_GAIN = 0.003   # +0.3% FTP per point of decoupling improvement
DECOUPLING_MAX_NUDGE = 0.015

# Signal 3: RPE vs expected strain. Expected RPE = 9.5 * IF^2.32 * hours^0.19,
# calibrated so an hour at IF 0.65 reads ~3.5, at 0.85 ~6.5 and at 1.0 ~9.5,
# and three hours at IF 0.75 ~6.
RPE_SCALE = 9.5
RPE_IF_EXPONENT = 2.32
RPE_HOURS_EXPONENT = 0.19
RPE_MIN_DURATION_S = 1200
RPE_MIN_IF = 0.5
RPE_RIDE_CLAMP = 0.15

# Signal 4: cadence stability
CAD_BLOCK_S = 180
CAD_MIN_IF = 0.88
CAD_MAX_IF = 1.05
CAD_MAX_NUDGE = 0.01

# Relative weight of each signal in the blend, on top of its confidence.
SIGNAL_WEIGHTS = {
    "power_duration": 1.0,
    "hr_efficiency": 0.7,
    "rpe": 0.7,
    "cadence": 0.3,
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


@dataclass(frozen=True)
class Signal:
    name: str
    estimate: Optional[float]
    confidence: float
    reason: str

    @property
    def weight(self) -> float:
        if self.estimate is None:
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


# ------------------------------------------------------- 1. power-duration
def power_duration_signal(
    rides: Sequence[Ride], current: float, now: _dt.datetime
) -> Signal:
    best = {}
    for ride in rides:
        power = list(ride.power or ())
        if len(power) < PD_DURATIONS[0]:
            continue
        factor = 1.0 - PD_AGE_DISCOUNT_PER_DAY * _age_days(ride, now)
        for d in PD_DURATIONS:
            if len(power) >= d:
                value = best_rolling_power(power, d) * factor
                if value > best.get(d, 0.0):
                    best[d] = value
    if len(best) < 3:
        return Signal("power_duration", None, 0.0,
                      "Not enough 2-20 minute efforts in the last 7 weeks "
                      "to fit a power-duration curve.")
    try:
        cp, _ = fit_cp_wprime(best)
        est = cp * CP_TO_FTP
        basis = f"best efforts fit a critical power of {cp:.0f} W"
    except ValueError:
        if 1200 not in best:
            return Signal("power_duration", None, 0.0,
                          "Recent best efforts do not fit a critical-power curve.")
        est = best[1200] * 0.95
        basis = f"best 20 minutes of {best[1200]:.0f} W"
    coverage = len(best) / float(len(PD_DURATIONS))
    ratio = est / current if current > 0 else 1.0
    if ratio >= 1.0:
        return Signal("power_duration", est, 0.85 * coverage,
                      f"Power: {basis}, an FTP of about {est:.0f} W - "
                      f"above your current {current:.0f} W.")
    if ratio >= 0.95:
        return Signal("power_duration", est, 0.6 * coverage,
                      f"Power: {basis}, an FTP of about {est:.0f} W - "
                      f"in line with your current {current:.0f} W.")
    # Training efforts are a lower bound on what the rider can do; a fit well
    # below FTP usually means they did not go all out, not that FTP fell.
    return Signal("power_duration", None, 0.0,
                  f"Power: no near-maximal 2-20 minute efforts recently "
                  f"(best fit about {est:.0f} W), so power alone cannot tell "
                  f"whether FTP dropped.")


# --------------------------------------------------- 2. heart-rate efficiency
def _steady_blocks(ride: Ride, current: float):
    """(power, hr) per steady sub-threshold 5-minute block of one ride."""
    p = _arr(ride.power)
    h = _arr(ride.heartrate)
    n = min(p.size, h.size)
    blocks = []
    for start in range(HR_WARMUP_S, n - HR_BLOCK_S + 1, HR_BLOCK_S):
        bp = p[start:start + HR_BLOCK_S]
        bh = h[start:start + HR_BLOCK_S]
        valid = ~np.isnan(bp) & ~np.isnan(bh) & (bh > 0)
        if valid.mean() < 0.9:
            continue
        mp = float(np.mean(bp[valid]))
        mh = float(np.mean(bh[valid]))
        if mp <= 0 or not 60 <= mh <= 215:
            continue
        if not HR_STEADY_MIN_IF * current <= mp <= HR_STEADY_MAX_IF * current:
            continue
        if float(np.std(bp[valid])) / mp > HR_STEADY_MAX_CV:
            continue
        blocks.append((mp, mh))
    return blocks, max(0, n - HR_WARMUP_S) // HR_BLOCK_S


def _ride_decoupling(ride: Ride, steady: int, possible: int) -> Optional[float]:
    if possible <= 0 or steady / possible < DECOUPLING_STEADY_FRACTION:
        return None
    p = list(ride.power)[HR_WARMUP_S:]
    h = list(ride.heartrate)[HR_WARMUP_S:]
    return aerobic_decoupling(p, h, min_seconds=DECOUPLING_MIN_S)


def hr_efficiency_signal(
    rides: Sequence[Ride], current: float, now: _dt.datetime
) -> Signal:
    base = []                      # (power, hr, weight)
    recent_rides = []              # (age, [(p, hr)])
    base_dec, recent_dec = [], []
    for ride in rides:
        if not (_has_channel(ride.heartrate) and _has_channel(ride.power)):
            continue
        blocks, possible = _steady_blocks(ride, current)
        age = _age_days(ride, now)
        dec = _ride_decoupling(ride, len(blocks), possible)
        if age > RECENT_DAYS:
            base.extend((p, h, recency_weight(age)) for p, h in blocks)
            if dec is not None:
                base_dec.append(dec)
        elif blocks:
            recent_rides.append((age, blocks))
            if dec is not None:
                recent_dec.append(dec)
    n_recent = sum(len(b) for _, b in recent_rides)
    if len(base) < 6 or n_recent < 3:
        return Signal("hr_efficiency", None, 0.0,
                      "Heart rate: not enough steady rides with heart rate in "
                      "both the last 2 weeks and the 5 weeks before to compare.")
    bp = np.array([b[0] for b in base])
    bh = np.array([b[1] for b in base])
    bw = np.array([b[2] for b in base])
    slope = intercept = None
    if float(np.std(bp)) >= 8.0:
        slope, intercept = np.polyfit(bp, bh, 1, w=np.sqrt(bw))
        if not 0.05 <= slope <= 1.5:
            slope = intercept = None
    anomalous = 0
    shifts, weights, resids = [], [], []
    if slope is not None:
        resid_sd = max(2.0, float(np.sqrt(np.average(
            (bh - (intercept + slope * bp)) ** 2, weights=bw))))
        threshold = max(2.5 * resid_sd, HR_ANOMALY_MIN_BPM)
        for age, blocks in recent_rides:
            rp = np.array([b[0] for b in blocks])
            rh = np.array([b[1] for b in blocks])
            resid = float(np.mean(rh - (intercept + slope * rp)))
            w = recency_weight(age) * len(blocks)
            if resid > threshold:
                anomalous += 1
                w *= HR_ANOMALY_WEIGHT
            # bpm lower at matched power -> watts more at matched HR
            shifts.append((-resid / slope) / float(np.mean(rp)))
            weights.append(w)
            resids.append(resid)
        mean_resid = float(np.average(resids, weights=weights))
        detail = (f"at matched power your heart rate is "
                  f"{abs(mean_resid):.0f} bpm {'lower' if mean_resid < 0 else 'higher'} "
                  f"than 2-7 weeks ago")
        conf_scale = 1.0
    else:
        ef_base = float(np.average(bp / bh, weights=bw))
        for age, blocks in recent_rides:
            ef = float(np.mean([p / h for p, h in blocks]))
            shifts.append(ef / ef_base - 1.0)
            weights.append(recency_weight(age) * len(blocks))
        detail = "power per heartbeat compared with 2-7 weeks ago"
        conf_scale = 0.8
    shift = float(np.average(shifts, weights=weights))
    shift = max(-HR_MAX_SHIFT, min(HR_MAX_SHIFT, shift))
    nudge = 0.0
    dec_note = ""
    if base_dec and recent_dec:
        improvement = float(np.mean(base_dec)) - float(np.mean(recent_dec))
        nudge = max(-DECOUPLING_MAX_NUDGE,
                    min(DECOUPLING_MAX_NUDGE, DECOUPLING_GAIN * improvement))
        if abs(improvement) >= 0.5:
            dec_note = (f"; HR drift on long steady rides "
                        f"{float(np.mean(recent_dec)):.1f}% vs "
                        f"{float(np.mean(base_dec)):.1f}% before")
    est = current * (1.0 + shift + nudge)
    conf = 0.6 * conf_scale * min(1.0, n_recent / 12.0) * min(1.0, len(base) / 12.0)
    anomaly_note = ""
    if anomalous:
        anomaly_note = (f"; {anomalous} ride{'s' if anomalous != 1 else ''} with "
                        f"unusually high heart rate for the power (heat, illness "
                        f"or fatigue?) counted less")
    return Signal("hr_efficiency", est, conf,
                  f"Heart rate: {detail} ({(shift + nudge) * 100:+.1f}%)"
                  f"{dec_note}{anomaly_note}.")


# ------------------------------------------------------ 3. RPE vs strain
def expected_rpe(intensity: float, duration_s: float) -> float:
    """The RPE a ride of this intensity factor and duration should feel like."""
    hours = max(duration_s, 1.0) / 3600.0
    value = RPE_SCALE * max(intensity, 0.0) ** RPE_IF_EXPONENT * hours ** RPE_HOURS_EXPONENT
    return max(1.0, min(10.0, value))


def implied_intensity(rpe: float, duration_s: float) -> float:
    """Inverse of ``expected_rpe``: the IF a reported RPE says the ride was."""
    hours = max(duration_s, 1.0) / 3600.0
    return (float(rpe) / (RPE_SCALE * hours ** RPE_HOURS_EXPONENT)) ** (1.0 / RPE_IF_EXPONENT)


def rpe_signal(rides: Sequence[Ride], current: float, now: _dt.datetime) -> Signal:
    ratios, weights, gaps = [], [], []
    for ride in rides:
        if ride.rpe is None or not 1 <= int(ride.rpe) <= 10:
            continue
        if ride.duration_s < RPE_MIN_DURATION_S or not _has_channel(ride.power):
            continue
        npw = normalized_power([0.0 if v is None else v for v in ride.power])
        intensity = npw / current if current > 0 else 0.0
        if intensity < RPE_MIN_IF:
            continue
        implied_ftp = npw / implied_intensity(int(ride.rpe), ride.duration_s)
        ratio = max(1 - RPE_RIDE_CLAMP, min(1 + RPE_RIDE_CLAMP, implied_ftp / current))
        w = recency_weight(_age_days(ride, now))
        w *= min(1.0, (intensity - RPE_MIN_IF) / 0.25)
        if int(ride.rpe) in (1, 10):   # the scale's ends are censored
            w *= 0.5
        if w <= 0:
            continue
        ratios.append(ratio)
        weights.append(w)
        gaps.append(expected_rpe(intensity, ride.duration_s) - int(ride.rpe))
    if len(ratios) < 2:
        return Signal("rpe", None, 0.0,
                      "Effort ratings: fewer than 2 rated rides of 20+ minutes "
                      "with real intensity in the last 7 weeks.")
    r = np.array(ratios)
    w = np.array(weights)
    mean = float(np.average(r, weights=w))
    spread = float(np.sqrt(np.average((r - mean) ** 2, weights=w)))
    conf = 0.6 * min(1.0, len(r) / 6.0) * max(0.3, 1.0 - spread / 0.1)
    gap = float(np.average(gaps, weights=w))
    est = current * mean
    if abs(gap) < 0.3:
        feel = "about as hard as their intensity and duration predict"
    elif gap > 0:
        feel = f"{gap:.1f} points easier than their intensity and duration predict"
    else:
        feel = f"{-gap:.1f} points harder than their intensity and duration predict"
    return Signal("rpe", est, conf,
                  f"Effort ratings: {len(r)} rated rides felt {feel} "
                  f"(FTP about {est:.0f} W).")


# ------------------------------------------------ 4. cadence stability
def _threshold_cadence_cvs(ride: Ride, current: float) -> List[float]:
    p = _arr(ride.power)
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


# ------------------------------------------------------------- blend
def blend(current: float, signals: Sequence[Signal], rides: int = 0) -> Estimate:
    usable = [s for s in signals if s.weight > 0]
    if usable:
        total = sum(s.weight for s in usable)
        blended = sum(s.weight * s.estimate for s in usable) / total
        confidence = 1.0 - float(np.prod([1.0 - s.confidence for s in usable]))
    else:
        blended, confidence = float(current), 0.0
    shrink = min(1.0, confidence / FULL_CONFIDENCE)
    raw = current + (blended - current) * shrink
    limit = current * WEEKLY_CAP
    capped = abs(raw - current) > limit
    proposed = current + max(-limit, min(limit, raw - current))
    proposed_w = int(round(proposed))
    current_w = int(round(current))
    if proposed_w > current_w:
        direction = "up"
    elif proposed_w < current_w:
        direction = "down"
    else:
        direction = "unchanged"
        proposed_w = current_w
    ranked = sorted(usable, key=lambda s: s.weight, reverse=True)
    reasons = [s.reason for s in ranked[:3]]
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
    window = in_window(rides, now)
    signals = [
        power_duration_signal(window, current_ftp, now),
        hr_efficiency_signal(window, current_ftp, now),
        rpe_signal(window, current_ftp, now),
        cadence_signal(window, current_ftp, now),
    ]
    return blend(current_ftp, signals, rides=len(window))
