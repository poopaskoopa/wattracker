"""Recompute stored activity metrics that depend on historical FTP."""
from __future__ import annotations

from typing import Callable, Optional, Sequence

from . import db
from .config import db_path
from .metrics.power import (
    intensity_factor,
    is_plausible_ftp,
    normalized_power,
    training_stress_score,
)
from .timeutil import parse_naive


def score_activity(row: dict, path: Optional[str] = None) -> Optional[dict]:
    """Rebase one row's FTP-dependent metrics, or None if it must be left alone.

    Used by the offline repair (:mod:`wattracker.ftp_backfill`). Power itself is
    never touched: a row with an active manual power correction keeps the
    corrected ``np``/``avg_power`` and only has IF and TSS rebased, and an
    uncorrected row has its stored NP re-derived from its own power stream so
    the repair does not propagate a stale summary.

    Returns None - meaning "skip, do not write" - when the row has no usable
    date, no usable duration, or when the FTP effective on that date is not an
    admissible scoring basis. Writing the 0.0 that the scoring rail would return
    in that last case would destroy a real stored value, which a repair tool
    must never do.
    """
    if parse_naive(row.get("start_time")) is None:
        return None
    try:
        ftp = float(row.get("ftp_watts"))
        duration_s = float(row.get("duration_s"))
    except (TypeError, ValueError, OverflowError):
        return None
    if duration_s < 0 or not is_plausible_ftp(ftp, path=path):
        return None
    try:
        np_value = float(row.get("np") or 0.0)
    except (TypeError, ValueError, OverflowError):
        np_value = 0.0
    if not row.get("has_correction"):
        streams = row.get("streams")
        power = streams.get("power") if isinstance(streams, dict) else None
        if isinstance(power, list) and power:
            np_value = normalized_power(power)
    return {
        "id": int(row["id"]),
        "if_": round(intensity_factor(np_value, ftp, path=path), 3),
        "tss": round(training_stress_score(duration_s, np_value, ftp, path=path), 1),
        "ftp_watts": ftp,
        "np": np_value,
        "has_correction": bool(row.get("has_correction")),
    }


def scoring_basis(
    user_id: int, path: Optional[str] = None,
    fallback_ftp: Optional[float] = None,
) -> Callable[[str], Optional[float]]:
    """``day -> FTP`` an imported ride dated ``day`` (YYYY-MM-DD) is scored at.

    - On or after the newest usable history row: the current training FTP,
      override included. An override is the rider's FTP from when it was set,
      and every setter writes it with a history row of the same date
      (``db.set_rider_ftp``); an older override with no row (one saved before
      that) is still newer than the history it outranks.
    - Before it: the newest usable row on or before that day, else the
      earliest usable row.
    - No usable row and no training FTP: ``fallback_ftp``.

    "Usable" is ``importer.history_ftp``'s rule, the one the training FTP
    uses: a legacy estimated row below the plausibility floor (0.64 W) is no
    FTP and is skipped, rather than scoring every ride IF 0 / TSS 0.
    """
    from .ingest import importer

    rows = []
    for row in db.ftp_history_all(user_id, path):
        value = importer.history_ftp(row, user_id=user_id)
        if value is not None:
            rows.append((str(row["date"]), value))
    current = importer.training_ftp(user_id, path=path)
    newest = rows[-1][0] if rows else None

    def ftp_on(day: str) -> Optional[float]:
        if current is not None and (newest is None or day >= newest):
            return current
        before = [value for date, value in rows if date <= day]
        if before:
            return before[-1]
        if rows:
            return rows[0][1]
        return fallback_ftp

    return ftp_on


def rescore_imported_activities(
    user_id: int, activity_ids: Sequence[int], path: Optional[str] = None,
    *, fallback_ftp: Optional[float] = None,
) -> int:
    """Refresh IF and TSS without retaining the whole import in memory.

    Each ride is scored against ``scoring_basis`` for its date.
    ``fallback_ftp`` scores rides for a rider with no FTP at all - a new rider
    importing past rides before entering an FTP or taking a ramp test. It is a
    scoring basis only: nothing here writes FTP history.
    """
    path = path or db_path()
    ftp_on = scoring_basis(user_id, path, fallback_ftp)
    updated = 0
    for rows in db.activities_for_ftp_rescore(user_id, activity_ids, path):
        updates = []
        for row in rows:
            ftp = ftp_on(str(row.get("start_time") or "")[:10])
            np_value = row.get("np")
            duration_s = row.get("duration_s")
            if ftp is None or np_value is None or duration_s is None:
                continue
            np_float = float(np_value)
            duration_float = float(duration_s)
            ifv = intensity_factor(np_float, ftp, path=path)
            tss = training_stress_score(duration_float, np_float, ftp, path=path)
            updates.append({
                "id": row["id"],
                "if_": round(ifv, 3),
                "tss": round(tss, 1),
            })
        if updates:
            updated += db.update_activity_ftp_metrics(user_id, updates, path)
    return updated
