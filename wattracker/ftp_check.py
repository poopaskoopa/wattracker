"""The weekly test-free FTP check (issue #539): when it runs and what it records.

The estimate itself is in :mod:`wattracker.ftp_estimate`. This module feeds it
the rider's recent rides, runs it once every ``CHECK_INTERVAL_DAYS`` from the
daily maintenance sweep, and records every result in ``ftp_checks`` - up, down
or unchanged - so the rider can always see that a check happened. An up/down
result is filed as an ``ftp_suggestions`` row the rider accepts or dismisses:
"wattracker's suggestion", the only FTP suggestion there is. Nothing here
changes the training FTP.

The per-workout RPE feedback no longer files suggestions of its own; ratings
reach FTP through the check's RPE signal. What that feedback WOULD have
proposed is still computed and stored with each check (``rpe_feedback``),
beside every signal's own estimate, so a later ramp test can score the two.

Every FTP change restarts the clock: the rider's own (a typed value, an
accepted suggestion, an accepted ramp test) via :func:`note_rider_set_ftp`,
the passive estimate and RPE feedback batches inside ``importer``/``db``.
"""
from __future__ import annotations

import datetime as _dt
import logging
import math
from contextlib import closing
from typing import Dict, List, Optional, Tuple

from . import db
from .ftp_estimate import WINDOW_DAYS, Ride, estimate_ftp_from_rides
from .ingest import importer
from .ramp_test import is_declared_ftp_test
from .timeutil import parse_naive, to_user_timezone, utc_now

_log = logging.getLogger(__name__)

CHECK_INTERVAL_DAYS = 7


def weekly_check_due(user_id: int, now: Optional[_dt.datetime] = None) -> bool:
    """True when 7+ days have passed since the last check or FTP reset."""
    now = now or utc_now()
    latest = db.latest_ftp_check(user_id)
    if latest is None:
        return True
    last = parse_naive(latest.get("checked"))
    if last is None:
        return True
    return (now.date() - last.date()).days >= CHECK_INTERVAL_DAYS


def next_check_at(
    user_id: int, now: Optional[_dt.datetime] = None, path: Optional[str] = None,
) -> _dt.datetime:
    """The latest moment the next weekly check can run at.

    ``weekly_check_due`` compares dates, so the check after one on day D runs
    during day D + ``CHECK_INTERVAL_DAYS``; this is that day's end (today's
    when the check is already due). Late, not early, so a ride said to be in
    the next check's window still is when it runs.
    """
    now = now or utc_now()
    latest = db.latest_ftp_check(user_id, path=path)
    last = parse_naive(latest.get("checked")) if latest else None
    day = now.date()
    if last is not None:
        day = max(day, last.date() + _dt.timedelta(days=CHECK_INTERVAL_DAYS))
    return _dt.datetime.combine(day, _dt.time.max)


def in_estimate_window(when: _dt.datetime, now: _dt.datetime) -> bool:
    """Whether a ride at ``when`` is one ``rides_for_estimate(now=now)`` reads.

    The one definition of the window (``WINDOW_DAYS`` back from ``now``), so
    the weekly check and the rating hint (``importer.rating_feeds_weekly_check``)
    cannot drift apart.
    """
    return now - _dt.timedelta(days=WINDOW_DAYS) <= when <= now


_TYPED_HARD = ("threshold", "sweet_spot", "vo2max")


def _ride_ratings(user_id: int) -> Dict[int, Tuple[int, Optional[int]]]:
    """activity id -> (RPE its linked workout was rated, that workout's neutral).

    Workouts win over the activity's own rating. The neutral is the per-workout
    feedback's own (``importer._neutral_rpe``), for the hard types it judges.
    """
    ratings: Dict[int, Tuple[int, Optional[int]]] = {}
    with closing(db.connect(read_only=True)) as conn:
        for workout in db.completed_workouts_for_ratings(
            conn, user_id, pending_only=False
        ):
            if workout.get("rpe") is None:
                continue
            neutral = None
            if workout.get("type") in _TYPED_HARD:
                neutral = importer._neutral_rpe(
                    workout["type"],
                    importer._zwo_hard_seconds(workout.get("zwo_or_segments")),
                )
            ratings[int(workout["completed_activity_id"])] = (
                int(workout["rpe"]), neutral,
            )
    return ratings


def rides_for_estimate(
    user_id: int, now: Optional[_dt.datetime] = None
) -> List[Ride]:
    """The rider's rides in the estimate window, newest first.

    A declared ramp test is left out, exactly as the passive estimator leaves
    it out (see ``importer.passive_ftp_evidence``): its result reaches FTP only
    through the rider accepting it.
    """
    now = now or utc_now()
    ratings = _ride_ratings(user_id)
    rides: List[Ride] = []
    for activity in db.iter_full_activities_desc(user_id):
        when = parse_naive(activity.get("start_time"))
        if when is None or when > now:
            continue
        if not in_estimate_window(when, now):
            break
        if is_declared_ftp_test(activity):
            continue
        streams = activity.get("streams") or {}
        rpe, neutral = ratings.get(int(activity["id"]), (activity.get("rpe"), None))
        rides.append(Ride(
            when=when,
            duration_s=int(activity.get("duration_s") or 0),
            power=streams.get("power") or (),
            heartrate=streams.get("heartrate") or (),
            cadence=streams.get("cadence") or (),
            rpe=int(rpe) if rpe is not None else None,
            neutral_rpe=neutral,
        ))
    return rides


def rpe_feedback_baseline(user_id: int, now: _dt.datetime) -> dict:
    """What the per-workout RPE feedback alone would propose now (logged only)."""
    proposal = importer.rpe_feedback_proposal(user_id, now)
    if proposal is None:
        return {"proposed_ftp": None,
                "reason": "fewer than 2 unconsumed ratings agree on a direction"}
    current = float(proposal["current"])
    proposed = float(proposal["proposed"])
    return {
        "current_ftp": round(current, 1),
        "proposed_ftp": proposed,
        "direction": ("up" if proposed > current + 0.05 else
                      "down" if proposed < current - 0.05 else "unchanged"),
        "workouts": proposal["summary"],
    }


def run_weekly_check(
    user_id: int, now: Optional[_dt.datetime] = None, *, force: bool = False
) -> Optional[dict]:
    """Run the check if it is due (or ``force``); return the recorded row.

    A rider with no FTP of their own yet (nothing entered, no ramp test) is
    skipped: the only number available is the placeholder, and a check against
    it would describe nothing. Setup and the ride page make sure that rider
    enters one or takes a ramp test first.

    None also when FTP changed, or another sweep recorded a check, while this
    one was estimating: the result describes an FTP the rider may no longer be
    on, and the row that landed has already restarted the clock.
    """
    now = now or utc_now()
    # Read before the due check and before the current FTP: anything recorded
    # from here on makes record_ftp_check refuse. Taken after the due check,
    # two sweeps could both find it due and both record.
    latest_id = db.latest_ftp_check_id(user_id)
    if not force and not weekly_check_due(user_id, now):
        return None
    current = importer.training_ftp(user_id)
    if current is None:
        return None
    current = float(current)
    if not math.isfinite(current) or current <= 0:
        return None
    result = estimate_ftp_from_rides(rides_for_estimate(user_id, now), current, now)
    try:
        baseline = rpe_feedback_baseline(user_id, now)
    except Exception:
        _log.warning("could not compute the RPE feedback baseline for user %s",
                     user_id, exc_info=True)
        baseline = {"proposed_ftp": None, "reason": "error"}
    row = db.record_ftp_check(
        user_id,
        expected_latest_id=latest_id,
        current_ftp=result.current_ftp,
        estimate_ftp=result.estimate,
        proposed_ftp=result.proposed_ftp,
        direction=result.direction,
        confidence=result.confidence,
        low_confidence=result.low_confidence,
        reasons=result.reasons,
        signals=result.to_dict()["signals"],
        rides=result.rides,
        checked=now,
        rpe_feedback=baseline,
    )
    if row is None:
        _log.info(
            "weekly FTP check for user %s discarded: FTP changed or another "
            "check was recorded while it ran", user_id,
        )
        return None
    _log.info(
        "weekly FTP check for user %s: %s %.0f -> %.0f W (confidence %.2f)",
        user_id, result.direction, result.current_ftp, result.proposed_ftp,
        result.confidence,
    )
    return row


# Sources that do not make the FTP the rider's own: clearing the override
# ("reset") falls back to history, and "estimated" is the passive estimator.
_NOT_THE_RIDERS = ("reset", "estimated")


def note_rider_set_ftp(user_id: int, watts: float, source: str) -> None:
    """The rider overwrote FTP: record it and restart the weekly clock.

    Never allowed to fail the request that set the FTP - the FTP itself is
    already saved, and a missing reset only means the next check comes on the
    old schedule.
    """
    try:
        db.record_ftp_clock_reset(user_id, float(watts), source)
    except Exception:
        _log.warning("could not reset the FTP check clock for user %s",
                     user_id, exc_info=True)
    if source not in _NOT_THE_RIDERS:
        # The rider has now set an FTP of their own, so the one-time prompt
        # to confirm an estimated one (``confirm_prompt``) is answered.
        try:
            db.answer_ftp_confirm(user_id)
        except Exception:
            _log.warning("could not retire the FTP confirm prompt for user %s",
                         user_id, exc_info=True)


def confirm_prompt(user_id: int) -> Optional[dict]:
    """The one-time "confirm your FTP" prompt, or None.

    Setup used to offer "use the estimate from past rides" as an FTP of its
    own, which left the training FTP auto-estimated rather than the rider's.
    Setup now pre-fills the estimate and stores what the rider confirms as
    their own. A rider who chose the old option keeps that estimate for rides,
    frozen - nothing updates it any more (#540, owner decision A) - and is
    asked to confirm it or enter a different FTP. The prompt stays until they
    do one or the other; there is no "keep it automatic".

    A legacy estimate below the plausibility floor is no FTP at all, so there
    is nothing to confirm: ``{"ftp": None}`` asks that rider to take a ramp
    test or enter one instead.
    """
    if not db.onboarding_complete(user_id) or db.ftp_confirm_answered(user_id):
        return None
    if importer.rider_owns_ftp(user_id):
        return None
    latest = db.latest_ftp(user_id) or {}
    if latest.get("source") != "estimated":
        return None
    watts = importer.training_ftp(user_id)
    if watts is None:
        return {"ftp": None}
    watts = float(watts)
    if not math.isfinite(watts) or watts <= 0:
        return {"ftp": None}
    return {"ftp": int(round(watts))}


def _local_date(stamp: Optional[str], timezone: object) -> Optional[_dt.date]:
    when = parse_naive(stamp)
    if when is None:
        return None
    try:
        return to_user_timezone(when, timezone).date()
    except (OverflowError, OSError, ValueError):
        return when.date()


def dashboard_context(user_id: int, timezone: object = None) -> dict:
    """What the dashboard banner and FTP tile badge show about checks.

    ``notice`` is the newest weekly check while it is still undismissed and no
    reset has come after it; ``badge`` describes the newest row of either kind
    so the tile always says when FTP was last checked or set.
    """
    latest = db.latest_ftp_check(user_id)
    if latest is None:
        return {"notice": None, "badge": None}
    day = _local_date(latest.get("checked"), timezone)
    latest["checked_date"] = day.isoformat() if day else ""
    latest["checked_label"] = f"{day:%b} {day.day}" if day else ""
    nxt = day + _dt.timedelta(days=CHECK_INTERVAL_DAYS) if day else None
    latest["next_check"] = nxt.isoformat() if nxt else ""
    latest["next_check_label"] = f"{nxt:%b} {nxt.day}" if nxt else ""
    latest["delta"] = int(round(latest["proposed_ftp"])) - int(round(latest["current_ftp"]))
    latest["suggestion_pending"] = False
    if latest.get("suggestion_id") is not None:
        pending = db.pending_ftp_suggestion_by_id(user_id, int(latest["suggestion_id"]))
        latest["suggestion_pending"] = pending is not None
    notice = latest if latest["kind"] == "check" and not latest["dismissed"] else None
    return {"notice": notice, "badge": latest}


def chart_markers(user_id: int, since: Optional[str] = None) -> List[dict]:
    """One marker per weekly check, for the FTP chart."""
    return [
        {
            "date": (parse_naive(row["checked"]) or utc_now()).date().isoformat(),
            "current_ftp": row["current_ftp"],
            "proposed_ftp": row["proposed_ftp"],
            "direction": row["direction"],
            "low_confidence": row["low_confidence"],
        }
        for row in db.ftp_checks_list(user_id, since=since)
    ]
