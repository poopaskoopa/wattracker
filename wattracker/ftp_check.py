"""The weekly test-free FTP check (issue #539): when it runs and what it records.

The estimate itself is in :mod:`wattracker.ftp_estimate`. This module feeds it
the rider's recent rides, runs it once every ``CHECK_INTERVAL_DAYS`` from the
daily maintenance sweep, and records every result in ``ftp_checks`` - up, down
or unchanged - so the rider can always see that a check happened. An up/down
result is filed as an ``ftp_suggestions`` row the rider accepts or dismisses;
nothing here changes the training FTP.

The rider overwriting FTP themselves (a typed value, an accepted suggestion, an
accepted ramp test) restarts the clock via :func:`note_rider_set_ftp`.
"""
from __future__ import annotations

import datetime as _dt
import logging
from contextlib import closing
from typing import Dict, List, Optional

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


def _ride_ratings(user_id: int) -> Dict[int, int]:
    """activity id -> the RPE its linked workout was rated (workouts win)."""
    ratings: Dict[int, int] = {}
    with closing(db.connect(read_only=True)) as conn:
        for workout in db.completed_workouts_for_ratings(
            conn, user_id, pending_only=False
        ):
            if workout.get("rpe") is not None:
                ratings[int(workout["completed_activity_id"])] = int(workout["rpe"])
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
    cutoff = now - _dt.timedelta(days=WINDOW_DAYS)
    ratings = _ride_ratings(user_id)
    rides: List[Ride] = []
    for activity in db.iter_full_activities_desc(user_id):
        when = parse_naive(activity.get("start_time"))
        if when is None or when > now:
            continue
        if when < cutoff:
            break
        if is_declared_ftp_test(activity):
            continue
        streams = activity.get("streams") or {}
        rpe = ratings.get(int(activity["id"]), activity.get("rpe"))
        rides.append(Ride(
            when=when,
            duration_s=int(activity.get("duration_s") or 0),
            power=streams.get("power") or (),
            heartrate=streams.get("heartrate") or (),
            cadence=streams.get("cadence") or (),
            rpe=int(rpe) if rpe is not None else None,
        ))
    return rides


def run_weekly_check(
    user_id: int, now: Optional[_dt.datetime] = None, *, force: bool = False
) -> Optional[dict]:
    """Run the check if it is due (or ``force``); return the recorded row."""
    now = now or utc_now()
    if not force and not weekly_check_due(user_id, now):
        return None
    current = float(importer.current_ftp(user_id, now=now))
    result = estimate_ftp_from_rides(rides_for_estimate(user_id, now), current, now)
    row = db.record_ftp_check(
        user_id,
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
    )
    _log.info(
        "weekly FTP check for user %s: %s %.0f -> %.0f W (confidence %.2f)",
        user_id, result.direction, result.current_ftp, result.proposed_ftp,
        result.confidence,
    )
    return row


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
