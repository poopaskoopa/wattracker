"""Local SQLite snapshots and durable publication state for cloud sync."""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import math
import os
import pickle
import sqlite3
import threading
import zlib
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterator, Optional
from urllib.parse import quote

from .. import db
from ..ingest import importer
from ..analysis import zones
from ..metrics.curve import MMP_DURATIONS, fit_cp_wprime, mean_maximal_power
from ..metrics.decoupling import aerobic_decoupling
from ..metrics.load import compute_load, daily_tss_series
from ..metrics import profile_store
from ..prescribe import goals
from ..prescribe import profile as workout_profile
from ..prescribe.planner import build_workout
from ..prescribe import zwo
from ..timeutil import parse_naive, to_user_timezone, utc_now
from .models import (
    MAX_BATCH_OBJECTS,
    MAX_PAYLOAD_ARRAY_ITEMS,
    MAX_PAYLOAD_BYTES,
    CloudObject,
    ModelError,
    SyncBatch,
)

DETAIL_MAX_POINTS = 1500
MAX_STREAM_DECODED = 512 * 1024
# Stream publication may recover a source ride that is larger than the normal
# derived-object decode guard, but only within a separate bounded budget.  The
# recovered mapping is downsampled immediately and is never fed to the other
# derived-object calculations.
MAX_STREAM_PUBLISH_DECODED = 4 * 1024 * 1024
# Keep generated request bodies below the cloud API's default QuotaPolicy and
# CloudConfig request ceiling. Object validation alone is not enough: dozens
# of valid 512 KiB objects can still form an invalid request.
MAX_SYNC_REQUEST_BYTES = 8 * 1024 * 1024
# Compressed results of per-ride stream calculations, kept between builds.
RIDE_CACHE_MAX_BYTES = 64 * 1024 * 1024
_AUTO_BATCH_ID_PLACEHOLDER = "snapshot-" + ("0" * 64)

_DANGEROUS_KEYS = {
    "account_id", "azure_account", "blob_path", "command", "file", "filename",
    "installation_id", "installation", "local_user_id", "local_user_scope",
    "namespace", "partition_key", "path", "sas", "sas_token", "storage_account",
    "storage_url", "table_partition_key", "tenant", "url", "user_id", "user_name",
    "username",
}
_DANGEROUS_NORMALIZED = {
    "".join(ch for ch in key if ch.isalnum()) for key in _DANGEROUS_KEYS
}
_ACTIVITY_FIELDS = (
    "start_time", "duration_s", "distance_m", "avg_power", "avg_hr", "np",
    "if_", "tss", "rpe",
)
_PLOTTABLE_STREAM_KEYS = ("power", "heartrate", "cadence", "altitude")


def _safe_data(value: Any) -> Any:
    """Copy accessor data while dropping local selectors and non-finite values."""
    if isinstance(value, Mapping):
        out = {}
        for key, child in value.items():
            if not isinstance(key, str):
                continue
            normalized = "".join(ch for ch in key.lower() if ch.isalnum())
            if key.lower() in _DANGEROUS_KEYS or normalized in _DANGEROUS_NORMALIZED:
                continue
            out[key] = _safe_data(child)
        return out
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_safe_data(child) for child in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }


def _query(
    conn: sqlite3.Connection, sql: str, args: tuple = (),
) -> list[sqlite3.Row]:
    try:
        return conn.execute(sql, args).fetchall()
    except sqlite3.Error:
        return []


def _finite(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _settings(conn: sqlite3.Connection, user_id: int) -> dict:
    rows = _query(conn, "SELECT * FROM user_settings WHERE user_id = ?", (user_id,))
    return dict(rows[0]) if rows else {}


def _local_date(start_time: Any, settings: Mapping[str, Any]) -> Optional[str]:
    started = parse_naive(start_time)
    if started is None:
        return None
    return to_user_timezone(started, settings.get("timezone")).date().isoformat()


def _utc_date(start_time: Any) -> Optional[str]:
    started = parse_naive(start_time)
    return started.date().isoformat() if started is not None else None


def _visible_activity(row: sqlite3.Row, settings: Mapping[str, Any]) -> bool:
    cutoff = settings.get("history_start_date")
    if not cutoff:
        return True
    local_date = _local_date(row["start_time"], settings)
    return local_date is not None and local_date >= str(cutoff)


def _decode_streams(
    blob: Any, ranges: Sequence[tuple[int, int]],
    max_decoded: int = MAX_STREAM_DECODED,
) -> Any:
    """Inflate one stream blob under a hard bound and apply active corrections."""
    if blob is None:
        return {}
    try:
        decoder = zlib.decompressobj()
        decoded = decoder.decompress(blob, max_decoded + 1)
        if len(decoded) > max_decoded or decoder.unconsumed_tail:
            return {}
        tail = decoder.flush(max_decoded - len(decoded) + 1)
        decoded += tail
        if (
            len(decoded) > max_decoded
            or not decoder.eof
            or decoder.unused_data
            or decoder.unconsumed_tail
        ):
            return {}
        value = json.loads(
            decoded.decode("utf-8"), parse_constant=_reject_json_constant
        )
        if isinstance(value, dict):
            return db._effective_stream_mapping(value, ranges)
        return value
    except (
        TypeError, ValueError, UnicodeDecodeError, zlib.error, RecursionError,
    ):
        return {}


def _downsample(values: Any, target: int = DETAIL_MAX_POINTS) -> list:
    """Block-average a sequence to at most ``target`` points."""
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes, bytearray)):
        return []
    values = list(values)
    if not values:
        return []
    if len(values) <= target:
        return [
            round(float(value), 1)
            if isinstance(value, (int, float)) and math.isfinite(float(value))
            else None
            for value in values
        ]
    out = []
    size = len(values)
    for index in range(target):
        lo = (index * size) // target
        hi = ((index + 1) * size) // target
        if hi <= lo:
            hi = lo + 1
        bucket = [
            float(value)
            for value in values[lo:hi]
            if isinstance(value, (int, float)) and math.isfinite(float(value))
        ]
        out.append(round(sum(bucket) / len(bucket), 1) if bucket else None)
    return out


def _has_plottable_stream(values: Any) -> bool:
    if not isinstance(values, Sequence) or isinstance(
        values, (str, bytes, bytearray)
    ):
        return False
    return any(
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        for value in values
    )


class _RideCache:
    """Byte-bounded results of pure stream calculations, shared by builds.

    A build visits every ride in order, so plain LRU eviction would discard
    each entry just before it is needed again once the history outgrows the
    bound. Entries the current build has used are therefore never evicted:
    when only those remain, a new result is simply not kept.
    """

    # Covers a key (one digest, a name and at most one number) and bookkeeping.
    _ENTRY_OVERHEAD = 512

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple, tuple[bytes, int]] = OrderedDict()
        self._bytes = 0
        self._build = 0

    def begin_build(self) -> int:
        with self._lock:
            self._build += 1
            return self._build

    def get(self, key: tuple, build: int) -> Optional[bytes]:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            self._entries[key] = (entry[0], build)
            self._entries.move_to_end(key)
            return entry[0]

    def put(self, key: tuple, payload: bytes, build: int) -> None:
        size = len(payload) + self._ENTRY_OVERHEAD
        with self._lock:
            if key in self._entries:
                return
            while self._entries and self._bytes + size > self.max_bytes:
                oldest = next(iter(self._entries))
                old_payload, last_build = self._entries[oldest]
                if last_build >= build:
                    return
                del self._entries[oldest]
                self._bytes -= len(old_payload) + self._ENTRY_OVERHEAD
            if self._bytes + size > self.max_bytes:
                return
            self._entries[key] = (payload, build)
            self._bytes += size

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._bytes = 0


_ride_cache = _RideCache(RIDE_CACHE_MAX_BYTES)


class _RideStreams:
    """One ride's streams, decoded only when a calculation needs them.

    ``derive`` keeps results between builds. Its key is one digest of the
    stored blob and the active correction ranges, plus every other input the
    calculation takes, so it may only be given pure functions of those. All
    database-dependent parts of a payload (summary, FTP and weight as of the
    ride, sources, workout links) are read afresh by each build instead.
    """

    def __init__(
        self, blob: Any, ranges: Sequence[tuple[int, int]], build: int,
    ) -> None:
        self._blob = blob
        self._ranges = tuple(ranges)
        self._build = build
        self._decoded: Any = None
        # One fixed-size digest, so the cache can account for its keys however
        # many corrections a ride has. The blob's own digest is fixed-length
        # and the ranges are integer pairs, so the encoding is unambiguous.
        self._digest = (
            hashlib.sha256(
                hashlib.sha256(blob).digest() + repr(self._ranges).encode("ascii")
            ).digest()
            if isinstance(blob, bytes) else None
        )

    def decoded(self) -> Any:
        if self._decoded is None:
            self._decoded = _decode_streams(self._blob, self._ranges)
        return self._decoded

    def mapping(self) -> Mapping[str, Any]:
        value = self.decoded()
        return value if isinstance(value, Mapping) else {}

    def publishable(self) -> Mapping[str, Any]:
        """Streams for publication, retrying oversized rides at a wider bound."""
        value = self.mapping() or _decode_streams(
            self._blob, self._ranges, max_decoded=MAX_STREAM_PUBLISH_DECODED,
        )
        return value if isinstance(value, Mapping) else {}

    def derive(
        self, name: str, compute: Callable[..., Any], *inputs: Any,
    ) -> Any:
        """Return ``compute(self, *inputs)``, reusing an identical result."""
        if self._digest is None:
            return compute(self, *inputs)
        key = (self._digest, name, *inputs)
        payload = _ride_cache.get(key, self._build)
        if payload is not None:
            return pickle.loads(zlib.decompress(payload))
        value = compute(self, *inputs)
        _ride_cache.put(
            key, zlib.compress(pickle.dumps(value, protocol=5), 1), self._build,
        )
        return value


def _activity_rows(
    conn: sqlite3.Connection, user_id: int, settings: Mapping[str, Any],
    *, decode: bool, chronological: bool,
) -> list[dict]:
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(activities)")}
    duplicate_filter = " AND duplicate_of IS NULL" if "duplicate_of" in columns else ""
    order_by = "start_time ASC, id ASC" if chronological else "id ASC"
    rows = conn.execute(
        "SELECT * FROM activities WHERE user_id = ?"
        f"{duplicate_filter} ORDER BY {order_by}",
        (user_id,),
    ).fetchall()
    ids = [int(row["id"]) for row in rows]
    ranges = {}
    if decode and ids and _correction_schema_available(conn):
        ranges = db._correction_ranges(conn, user_id, ids)
    build = _ride_cache.begin_build()
    records = []
    for row in rows:
        if not _visible_activity(row, settings):
            continue
        summary = {
            key: row[key]
            for key in _ACTIVITY_FIELDS
            if key in row.keys() and row[key] is not None
        }
        activity_id = int(row["id"])
        target = importer.resolve_rpe_target(user_id, activity_id, conn=conn)
        if target and target.tunes_ftp:
            summary["rpe_tunes_ftp"] = True
            if target.current is None:
                summary.pop("rpe", None)
            else:
                summary["rpe"] = target.current
        summary["id"] = int(row["id"])
        records.append({
            "row": row,
            "summary": summary,
            "streams": _RideStreams(
                row["streams"] if decode and "streams" in row.keys() else None,
                ranges.get(activity_id, ()), build,
            ),
        })
    return records


def _ftp_as_of(
    conn: sqlite3.Connection, user_id: int, date_iso: Optional[str],
) -> Optional[float]:
    if "ftp_history" not in _tables(conn):
        return None
    if date_iso:
        row = conn.execute(
            "SELECT ftp_watts FROM ftp_history WHERE user_id = ? AND date <= ? "
            "ORDER BY date DESC LIMIT 1",
            (user_id, date_iso),
        ).fetchone()
    else:
        row = None
    if row is None:
        row = conn.execute(
            "SELECT ftp_watts FROM ftp_history WHERE user_id = ? ORDER BY date ASC LIMIT 1"
            if date_iso else
            "SELECT ftp_watts FROM ftp_history WHERE user_id = ? ORDER BY date DESC LIMIT 1",
            (user_id,),
        ).fetchone()
    return _finite(row["ftp_watts"]) if row else None


def _ftp_state(
    conn: sqlite3.Connection, user_id: int, settings: Mapping[str, Any],
    profile: Mapping[str, Any],
) -> dict:
    value = _finite(settings.get("ftp"))
    source = "Manual Training FTP setting" if value and value > 0 else None
    if not value or value <= 0:
        value = _ftp_as_of(conn, user_id, None)
        source = "Training FTP history" if value and value > 0 else None
    if not value or value <= 0:
        value = _finite(profile.get("ftp"))
        source = "Stored rider profile" if value and value > 0 else None
    if not value or value <= 0:
        value = None
        source = "No personalized FTP available"
    return {
        "available": value is not None,
        "value": value,
        "source": source,
    }


def _hr_state(
    settings: Mapping[str, Any], profile: Mapping[str, Any],
) -> dict:
    value = _finite(settings.get("hr_max"))
    source = "Manual HRmax" if value and 80 <= value <= 230 else None
    if not source:
        value = _finite(profile.get("hr_max"))
        source = "Stored rider profile" if value and 80 <= value <= 230 else None
    if not source:
        value = None
        source = "Insufficient FIT heart-rate data"
    return {
        "available": value is not None,
        "value": int(value) if value is not None else None,
        "source": source,
    }


def _weight_resolution(
    conn: sqlite3.Connection, user_id: int, date_iso: Optional[str],
) -> Optional[dict]:
    row = None
    if "weight_history" in _tables(conn):
        if date_iso:
            row = conn.execute(
                "SELECT date, weight_kg, source FROM weight_history "
                "WHERE user_id = ? AND date <= ? ORDER BY date DESC LIMIT 1",
                (user_id, date_iso),
            ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT date, weight_kg, source FROM weight_history "
                "WHERE user_id = ? ORDER BY date ASC LIMIT 1"
                if date_iso else
                "SELECT date, weight_kg, source FROM weight_history "
                "WHERE user_id = ? ORDER BY date DESC LIMIT 1",
                (user_id,),
            ).fetchone()
    value = _finite(row["weight_kg"]) if row else None
    if value is not None and value > 0:
        return {
            "date": row["date"], "weight_kg": value, "source": row["source"],
        }
    settings = _query(conn, "SELECT weight_kg FROM user_settings WHERE user_id = ?", (user_id,))
    value = _finite(settings[0]["weight_kg"]) if settings else None
    if value is not None and value > 0:
        return {"date": date_iso, "weight_kg": value, "source": "settings"}
    return None


def _profile_row(conn: sqlite3.Connection, user_id: int) -> dict:
    rows = _query(conn, "SELECT * FROM rider_profile WHERE user_id = ?", (user_id,))
    return dict(rows[0]) if rows else {}


def _profile_object(
    conn: sqlite3.Connection, user_id: int, settings: Mapping[str, Any],
    profile: Mapping[str, Any],
) -> CloudObject:
    users = _query(conn, "SELECT username FROM users WHERE id = ?", (user_id,))
    display_name = users[0]["username"] if users else None
    ftp = _ftp_state(conn, user_id, settings, profile)
    hr = _hr_state(settings, profile)
    if ftp["available"]:
        power_zones = zones.zone_ranges(ftp["value"], zones.POWER_ZONES)
    else:
        power_zones = []
    if hr["available"]:
        hr_zones = zones.zone_ranges(hr["value"], zones.HR_ZONES)
    else:
        hr_zones = []
    weight = _weight_resolution(conn, user_id, None)
    return CloudObject(
        object_id="profile",
        kind="profile",
        revision=1,
        data=_safe_data({
            "display_name": display_name,
            "ftp": ftp["value"],
            "power": {**ftp, "zones": power_zones},
            "heart_rate": {**hr, "zones": hr_zones},
            "zones": {"power": power_zones, "heart_rate": hr_zones},
            "weight_kg": weight["weight_kg"] if weight else None,
            "weight_date": weight["date"] if weight else None,
            "weight_source": weight["source"] if weight else None,
        }),
    )


def _ftp_history_objects(
    conn: sqlite3.Connection, user_id: int,
) -> list[CloudObject]:
    if "ftp_history" not in _tables(conn):
        return []
    objects = []
    for row in conn.execute(
        "SELECT date, ftp_watts, source FROM ftp_history "
        "WHERE user_id = ? ORDER BY date ASC",
        (user_id,),
    ):
        objects.append(
            CloudObject(
                object_id=f"ftp-history-{row['date']}",
                kind="ftp_history",
                revision=1,
                data=_safe_data({
                    "date": row["date"],
                    "ftp_watts": _finite(row["ftp_watts"]),
                    "source": row["source"],
                }),
            )
        )
    return objects


def _load_points(
    records: Sequence[Mapping[str, Any]], settings: Mapping[str, Any],
) -> list[dict]:
    daily: dict[_dt.date, float] = {}
    for record in records:
        day = _utc_date(record["row"]["start_time"])
        if day is None:
            continue
        parsed = _dt.date.fromisoformat(day)
        daily[parsed] = daily.get(parsed, 0.0) + float(
            record["row"]["tss"] or 0.0
        )
    cutoff = settings.get("history_start_date")
    if cutoff:
        try:
            cutoff_day = _dt.date.fromisoformat(str(cutoff))
        except (TypeError, ValueError):
            pass
        else:
            daily.setdefault(cutoff_day, 0.0)
    return compute_load(daily_tss_series(daily))


def _ride_mmp(streams: _RideStreams) -> Optional[dict[int, float]]:
    """One ride's power curve, or ``None`` when it has no power stream."""
    power = streams.mapping().get("power")
    if not isinstance(power, Sequence) or isinstance(power, (str, bytes, bytearray)):
        return None
    clean = []
    for value in power:
        number = _finite(value)
        clean.append(number if number is not None else 0.0)
    if not clean:
        return None
    return {
        duration: float(watts)
        for duration, watts in mean_maximal_power([clean], MMP_DURATIONS).items()
    }


def _merge_mmp(target: dict[int, float], mmp: Mapping[int, float]) -> None:
    for duration, watts in mmp.items():
        target[duration] = max(target.get(duration, 0.0), watts)


def _points(mmp: Mapping[int, float]) -> list[dict]:
    return [
        {"t": int(duration), "power": round(float(power), 1)}
        for duration, power in sorted(mmp.items())
    ]


def _curve_data(
    records: Sequence[Mapping[str, Any]],
) -> tuple[dict, Optional[float], Optional[float]]:
    all_time: dict[int, float] = {}
    measured: dict[int, float] = {}
    last_ride: dict[int, float] = {}
    latest_when: Optional[_dt.datetime] = None
    recent_since = utc_now() - _dt.timedelta(days=90)
    for record in records:
        mmp = record["streams"].derive("mmp", _ride_mmp)
        if mmp is None:
            continue
        _merge_mmp(all_time, mmp)
        when = parse_naive(record["row"]["start_time"])
        if when is None:
            continue
        if when >= recent_since:
            _merge_mmp(measured, mmp)
        if latest_when is None or when > latest_when:
            latest_when = when
            last_ride = mmp
    try:
        cp, wprime = fit_cp_wprime(measured)
    except ValueError:
        cp = wprime = None
    model = []
    if cp is not None and wprime is not None:
        durations = sorted(set(MMP_DURATIONS) | set(measured))
        model = [
            {"t": int(duration), "power": round(cp + wprime / duration, 1)}
            for duration in durations if duration > 0
        ]
    return (
        {
            "measured": _points(measured),
            "all_time": _points(all_time),
            "last_ride": _points(last_ride),
            "model": model,
            "cp": cp,
            "wprime": wprime,
        },
        cp,
        wprime,
    )


def _ride_decoupling(streams: _RideStreams) -> Optional[float]:
    source = streams.mapping()
    try:
        return aerobic_decoupling(
            source.get("power") or [], source.get("heartrate") or []
        )
    except (TypeError, ValueError, OverflowError):
        return None


def _training_state(
    records: Sequence[Mapping[str, Any]], settings: Mapping[str, Any],
    profile: Mapping[str, Any], ftp: Mapping[str, Any],
    curve: Mapping[str, Any],
) -> CloudObject:
    load = _load_points(records, settings)
    latest = load[-1] if load else {}
    cp = _finite(curve.get("cp"))
    wprime = _finite(curve.get("wprime"))
    if cp is None:
        cp = _finite(profile.get("cp"))
    if wprime is None:
        wprime = _finite(profile.get("wprime"))
    decoupling = None
    for record in reversed(records):
        decoupling = record["streams"].derive("decoupling", _ride_decoupling)
        if decoupling is not None:
            break
    return CloudObject(
        object_id="training-state",
        kind="training_state",
        revision=1,
        data=_safe_data({
            "ftp": ftp.get("value"),
            "cp": cp,
            "wprime": wprime,
            "ctl": latest.get("ctl", 0.0),
            "atl": latest.get("atl", 0.0),
            "tsb": latest.get("tsb", 0.0),
            "decoupling": decoupling,
        }),
    )


def _volume_objects(
    records: Sequence[Mapping[str, Any]], settings: Mapping[str, Any],
) -> list[CloudObject]:
    totals: dict[str, list[float]] = {}
    for record in records:
        row = record["row"]
        day = _utc_date(row["start_time"])
        if day is None:
            continue
        parsed = _dt.date.fromisoformat(day)
        monday = parsed - _dt.timedelta(days=parsed.weekday())
        values = totals.setdefault(monday.isoformat(), [0.0] * 4)
        values[0] += float(row["duration_s"] or 0.0) / 3600.0
        values[1] += float(row["tss"] or 0.0)
        values[2] += float(row["distance_m"] or 0.0) / 1000.0
        if row["avg_power"] is not None:
            values[3] += float(row["avg_power"]) * float(
                row["duration_s"] or 0.0
            ) / 1000.0
    return [
        CloudObject(
            object_id=f"volume-week-{week}",
            kind="volume_week",
            revision=1,
            data={
                "week_start": week,
                "hours": round(values[0], 2),
                "tss": round(values[1], 1),
                "distance_km": round(values[2], 1),
                "calories": round(values[3]),
            },
        )
        for week, values in sorted(totals.items())
    ]


def _workout_profile(
    raw: Any,
    payload: Mapping[str, Any],
    rider_profile,
) -> Optional[list[dict]]:
    """Rebuild the desktop session, using ZWO only for non-builder rows."""
    session = None
    duration_s = _finite(payload.get("duration_s"))
    workout_type = payload.get("type")
    if isinstance(workout_type, str) and duration_s is not None and duration_s > 0:
        try:
            session = build_workout(
                workout_type,
                max(1.0, duration_s / 60.0),
                payload.get("variant"),
                profile=rider_profile,
            )
        except (TypeError, ValueError, OverflowError):
            session = None
    if session is None and isinstance(raw, str):
        session = zwo.session_from_zwo(
            raw, workout_type=str(workout_type or "workout")
        )
    if session is None:
        return None
    profile = workout_profile.fraction_profile(session)
    return profile or None


def _row_payload(row: sqlite3.Row, rider_profile=None) -> dict:
    """Use the DB's normalized workout row and derive its mobile profile."""
    try:
        payload = db._plan_workout_row(row, include_zwo=True)
    except (AttributeError, KeyError, IndexError):
        payload = {
            key: row[key]
            for key in row.keys()
            if key not in {"user_id", "zwo"}
        }
    raw = payload.pop("zwo_or_segments", None)
    if raw is None:
        raw = payload.pop("zwo", None)
    profile = _workout_profile(raw, payload, rider_profile)
    if profile is not None:
        payload["profile"] = profile
    return payload


def _standalone_payload(row: sqlite3.Row, rider_profile=None) -> dict:
    try:
        payload = db._standalone_row(row, include_zwo=True)
    except (AttributeError, KeyError, IndexError):
        payload = {
            key: row[key]
            for key in row.keys()
            if key not in {"user_id", "export_key"}
        }
    raw = payload.pop("zwo", None)
    profile = _workout_profile(raw, payload, rider_profile)
    if profile is not None:
        payload["profile"] = profile
    return payload


def _calendar_day_objects(
    day: str,
    workouts: Sequence[Mapping[str, Any]],
    activities: Sequence[Mapping[str, Any]],
    race: Optional[Mapping[str, Any]],
    in_ooto: bool,
    phase: Optional[str],
) -> list[CloudObject]:
    """Build one day, splitting unusually high-cardinality days safely."""
    base = {
        "date": day,
        "race": race,
        "ooto": in_ooto,
        "phase": phase,
    }
    chunks: list[tuple[list[dict], list[dict]]] = []
    current_workouts: list[dict] = []
    current_activities: list[dict] = []

    def _json_size(value: Any) -> int:
        return len(json.dumps(
            value, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8"))

    # Size is additive because the two variable fields are JSON arrays. Keep a
    # small reserve for the part metadata added when a day is split.
    current_size = _json_size({
        **base, "workouts": [], "activities": [],
    })

    for key, item in (
        [("workouts", value) for value in workouts]
        + [("activities", value) for value in activities]
    ):
        item = _safe_data(dict(item))
        target = current_workouts if key == "workouts" else current_activities
        increment = _json_size(item) + (1 if target else 0)
        if (
            (current_workouts or current_activities)
            and (
                current_size + increment > MAX_PAYLOAD_BYTES - 128
                or len(target) >= MAX_PAYLOAD_ARRAY_ITEMS
            )
        ):
            chunks.append((current_workouts, current_activities))
            current_workouts = []
            current_activities = []
            current_size = _json_size({
                **base, "workouts": [], "activities": [],
            })
            target = current_workouts if key == "workouts" else current_activities
            increment = _json_size(item)
        target.append(item)
        current_size += increment

    if current_workouts or current_activities or not chunks:
        chunks.append((current_workouts, current_activities))

    total = len(chunks)
    objects = []
    for index, (day_workouts, day_activities) in enumerate(chunks, start=1):
        data = {
            **base,
            "workouts": day_workouts,
            "activities": day_activities,
        }
        if total > 1:
            data["part"] = index
            data["parts"] = total
        object_id = (
            f"calendar-day-{day}"
            if total == 1
            else f"calendar-day-{day}-part-{index}"
        )
        objects.append(
            CloudObject(
                object_id=object_id,
                kind="calendar_day",
                revision=1,
                data=_safe_data(data),
            )
        )
    return objects


def _calendar_objects(
    conn: sqlite3.Connection,
    user_id: int,
    records: Sequence[Mapping[str, Any]],
    settings: Mapping[str, Any],
    rider_profile=None,
) -> list[CloudObject]:
    workouts_by_date: dict[str, list[dict]] = {}
    activities_by_date: dict[str, list[dict]] = {}
    dates: set[str] = set()
    linked_activity_ids: set[int] = set()
    tables = _tables(conn)
    ooto: list[dict] = []
    if "ooto_ranges" in tables:
        ooto = [
            _safe_data(dict(row))
            for row in conn.execute(
                "SELECT id, start_date, end_date, note FROM ooto_ranges "
                "WHERE user_id = ? ORDER BY start_date, id",
                (user_id,),
            )
        ]
        for item in ooto:
            start, end = item.get("start_date"), item.get("end_date")
            try:
                current = _dt.date.fromisoformat(start)
                last = _dt.date.fromisoformat(end)
            except (TypeError, ValueError):
                continue
            if last < current:
                current, last = last, current
            span = min((last - current).days, 3660)
            for day_offset in range(span + 1):
                dates.add((current + _dt.timedelta(days=day_offset)).isoformat())

    def _in_ooto(day: str) -> bool:
        return any(
            item.get("start_date", "") <= day <= item.get("end_date", "")
            for item in ooto
        )

    today = utc_now().date().isoformat()
    if "plan_workouts" in tables:
        linked_activity_ids.update(
            int(row["completed_activity_id"])
            for row in conn.execute(
                "SELECT completed_activity_id FROM plan_workouts "
                "WHERE user_id = ? AND completed_activity_id IS NOT NULL",
                (user_id,),
            )
        )
    if "standalone_workouts" in tables:
        linked_activity_ids.update(
            int(row["completed_activity_id"])
            for row in conn.execute(
                "SELECT completed_activity_id FROM standalone_workouts "
                "WHERE user_id = ? AND completed_activity_id IS NOT NULL",
                (user_id,),
            )
        )
    for record in records:
        if int(record["summary"]["id"]) in linked_activity_ids:
            continue
        day = _local_date(record["row"]["start_time"], settings)
        if day is None:
            continue
        dates.add(day)
        activity = dict(record["summary"])
        activity["activity"] = True
        activities_by_date.setdefault(day, []).append(_safe_data(activity))

    if "plan_workouts" in tables:
        for row in conn.execute(
            "SELECT * FROM plan_workouts WHERE user_id = ? ORDER BY date, id",
            (user_id,),
        ):
            day = row["date"]
            if day:
                day = str(day)[:10]
                dates.add(day)
                item = _row_payload(row, rider_profile)
                completed = row["completed_activity_id"] is not None
                skipped = _in_ooto(day) and not completed
                item.update({
                    "adjustment_cancelled": row["adjustment_state"] in {
                        "ooto_canceled", "displaced",
                    } if "adjustment_state" in row.keys() else False,
                    "adjustment_replacement": row["adjustment_state"] in {
                        "rescheduled", "rebalanced",
                    } if "adjustment_state" in row.keys() else False,
                    "skipped": skipped,
                    "missed": day < today and not completed and not skipped,
                })
                workouts_by_date.setdefault(day, []).append(
                    _safe_data(item)
                )
    if "standalone_workouts" in tables:
        for row in conn.execute(
            "SELECT * FROM standalone_workouts WHERE user_id = ? "
            "ORDER BY scheduled_date, id",
            (user_id,),
        ):
            day = row["scheduled_date"]
            if day:
                day = str(day)[:10]
                dates.add(day)
                item = _standalone_payload(row, rider_profile)
                completed = row["completed_activity_id"] is not None
                item.update({
                    "date": day,
                    "standalone": True,
                    "adapted": None,
                    "skipped": False,
                    "missed": day < today and not completed,
                })
                workouts_by_date.setdefault(day, []).append(_safe_data(item))

    races: dict[str, dict] = {}
    if "race_dates" in tables:
        for row in conn.execute(
            "SELECT id, date, priority, name, duration_min FROM race_dates "
            "WHERE user_id = ? ORDER BY date, id",
            (user_id,),
        ):
            day = row["date"]
            if day:
                day = str(day)[:10]
                dates.add(day)
                races.setdefault(day, _safe_data(dict(row)))

    phase_by_date: dict[str, str] = {}
    if "plans" in tables:
        plan = conn.execute(
            "SELECT * FROM plans WHERE user_id = ? AND active = 1 "
            "ORDER BY created DESC LIMIT 1",
            (user_id,),
        ).fetchone()
        if plan is not None:
            plan_data = db._plan_row(plan)
            goal_key = (plan_data.get("recipe") or {}).get("goal")
            phase_by_date = goals.phase_by_date(
                plan_data.get("start_date"), plan_data.get("weeks"), goal_key
            )
            dates.update(phase_by_date)

    objects = []
    for day in sorted(dates):
        objects.extend(
            _calendar_day_objects(
                day,
                workouts_by_date.get(day, []),
                activities_by_date.get(day, []),
                races.get(day),
                _in_ooto(day),
                phase_by_date.get(day),
            )
        )
    return objects


def _activity_ftp(
    conn: sqlite3.Connection,
    user_id: int,
    summary: Mapping[str, Any],
    settings: Mapping[str, Any],
) -> dict:
    # FTP history follows the stored activity date, matching the activity
    # detail and zone accessors; weight history is the separate local-date
    # resolution below.
    date_iso = _utc_date(summary.get("start_time"))
    value = _ftp_as_of(conn, user_id, date_iso)
    source = f"Training FTP as of {date_iso}" if value else None
    if not value:
        np_value = _finite(summary.get("np"))
        intensity = _finite(summary.get("if_"))
        if np_value and intensity and np_value > 0 and intensity > 0:
            value = np_value / intensity
            source = "Recovered from activity NP / IF"
    if not value:
        profile = _profile_row(conn, user_id)
        value = _ftp_state(conn, user_id, settings, profile).get("value")
        source = "Current training FTP" if value else None
    return {"available": bool(value), "value": value, "source": source}


def _ride_power_zones(streams: _RideStreams, anchor: Optional[float]) -> dict:
    source = streams.mapping()
    return zones.time_in_zones(
        source.get("power") or [], source.get("time") or [],
        anchor, zones.POWER_ZONES, "power",
    )


def _ride_hr_zones(streams: _RideStreams, anchor: Optional[float]) -> dict:
    source = streams.mapping()
    return zones.time_in_zones(
        source.get("heartrate") or [], source.get("time") or [],
        anchor, zones.HR_ZONES, "heart-rate",
    )


def _zone_summary(
    streams: _RideStreams, ftp: Mapping[str, Any], hr: Mapping[str, Any],
) -> dict:
    power = streams.derive("power-zones", _ride_power_zones, ftp.get("value"))
    heart_rate = streams.derive("hr-zones", _ride_hr_zones, hr.get("value"))
    power["anchor"] = ftp.get("value")
    power["source"] = ftp.get("source")
    heart_rate["anchor"] = hr.get("value")
    heart_rate["source"] = hr.get("source")
    return {"power": power, "heart_rate": heart_rate}


def _ride_stream_data(streams: _RideStreams) -> Optional[dict]:
    """The downsampled chart streams, or ``None`` when nothing can be plotted."""
    source = streams.publishable()
    if not any(
        _has_plottable_stream(source.get(key)) for key in _PLOTTABLE_STREAM_KEYS
    ):
        return None
    return _safe_data({
        key: _downsample(source.get(key) or [])
        for key in ("time", "power", "heartrate", "cadence", "altitude")
        if isinstance(source.get(key), Sequence)
        and not isinstance(source.get(key), (str, bytes, bytearray))
    })


def _activity_detail(
    conn: sqlite3.Connection,
    user_id: int,
    record: Mapping[str, Any],
    settings: Mapping[str, Any],
    ftp: Mapping[str, Any],
    hr: Mapping[str, Any],
    *,
    include_streams: bool,
) -> tuple[CloudObject, Optional[CloudObject]]:
    summary = record["summary"]
    streams = record["streams"]
    activity_ftp = _activity_ftp(conn, user_id, summary, settings)
    weight = _weight_resolution(
        conn, user_id, _local_date(summary.get("start_time"), settings)
    )
    detail = {
        "id": summary.get("id"),
        **{key: summary.get(key) for key in _ACTIVITY_FIELDS if key in summary},
        "weight_kg": weight["weight_kg"] if weight else None,
        "weight_source": weight["source"] if weight else None,
        "weight_date": weight["date"] if weight else None,
        "zones": _zone_summary(streams, activity_ftp, hr),
    }
    detail_object = CloudObject(
        object_id=f"activity-detail-{int(summary['id'])}",
        kind="activity_detail",
        revision=max(1, int(summary["id"])),
        data=_safe_data(detail),
    )
    stream_object = None
    if include_streams:
        stream_data = streams.derive("chart-streams", _ride_stream_data)
        if stream_data:
            stream_object = CloudObject(
                object_id=f"stream-{int(summary['id'])}",
                kind="stream",
                revision=max(1, int(summary["id"])),
                data={"streams": stream_data},
            )
    return detail_object, stream_object


def _derived_objects(
    conn: sqlite3.Connection,
    user_id: int,
    records: Sequence[Mapping[str, Any]],
    settings: Mapping[str, Any],
) -> list[CloudObject]:
    profile = _profile_row(conn, user_id)
    ftp = _ftp_state(conn, user_id, settings, profile)
    hr = _hr_state(settings, profile)
    load = _load_points(records, settings)
    curve, _cp, _wprime = _curve_data(records)
    objects = [_profile_object(conn, user_id, settings, profile)]
    objects.append(_training_state(records, settings, profile, ftp, curve))
    objects.extend(_ftp_history_objects(conn, user_id))
    objects.extend(
        CloudObject(
            object_id=f"load-point-{point['date']}",
            kind="load_point",
            revision=1,
            data=_safe_data(point),
        )
        for point in load
    )
    objects.append(
        CloudObject(
            object_id="curve",
            kind="curve",
            revision=1,
            data=_safe_data(curve),
        )
    )
    objects.extend(_volume_objects(records, settings))
    objects.extend(
        _calendar_objects(
            conn, user_id, records, settings,
            rider_profile=profile_store.from_row(profile),
        )
    )
    return objects


class SnapshotError(RuntimeError):
    """The local database could not be opened as a read-only snapshot."""


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON constant: {value}")


def _correction_schema_available(conn: sqlite3.Connection) -> bool:
    required = {"activity_id", "user_id", "start_index", "end_index", "undone_at"}
    columns = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(power_sample_corrections)")
    }
    return required <= columns


@contextmanager
def readonly_connection(path: str | os.PathLike[str]) -> Iterator[sqlite3.Connection]:
    """Open the live DB read-only on a separate SQLite connection.

    The cloud path never shares the request connection or changes local
    schema/data.  SQLite's URI mode also prevents accidental database creation
    when a configured path is wrong.
    """
    resolved = Path(path).expanduser().resolve()
    if not resolved.is_file():
        raise SnapshotError("local database does not exist")
    uri = f"file:{quote(str(resolved), safe='/')}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    except sqlite3.Error as exc:
        raise SnapshotError("could not open local database read-only") from exc
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def snapshot_counts(path: str | os.PathLike[str], user_id: int) -> dict[str, int]:
    """Return bounded integrity counts without exposing local identifiers."""
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id < 1:
        raise ValueError("user_id must be positive")
    with readonly_connection(path) as conn:
        settings = _settings(conn, user_id)
        result: dict[str, int] = {}
        for table in ("activities", "streams", "race_results", "plan_workouts"):
            try:
                if table == "activities":
                    rows = conn.execute(
                        "SELECT start_time FROM activities WHERE user_id = ?",
                        (user_id,),
                    ).fetchall()
                    result[table] = sum(
                        1 for row in rows if _visible_activity(row, settings)
                    )
                else:
                    row = conn.execute(
                        f"SELECT COUNT(*) AS n FROM {table} WHERE user_id = ?",  # table is constant
                        (user_id,),
                    ).fetchone()
                    result[table] = int(row["n"] if row else 0)
            except sqlite3.Error:
                result[table] = 0
        return result


def pending_snapshot_objects(
    path: str | os.PathLike[str], user_id: int,
) -> int:
    """Count objects in the durable prepared batch, without creating one."""
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id < 1:
        raise ValueError("user_id must be positive")
    with readonly_connection(path) as conn:
        if not _publication_schema_available(conn):
            return 0
        rows = conn.execute(
            "SELECT objects_json FROM cloud_publication_pending "
            "WHERE user_id = ?", (user_id,),
        ).fetchall()
        total = 0
        for row in rows:
            try:
                objects = json.loads(row["objects_json"])
                if isinstance(objects, list):
                    total += len(objects)
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
        return total


def snapshot_change_token(
    conn: sqlite3.Connection, user_id: int,
) -> Optional[tuple[int, bool]]:
    """Return a cheap database-change token and pending-batch flag.

    ``PRAGMA data_version`` is meaningful across reads on this same connection
    and changes whenever another connection commits.  The caller keeps the
    connection open for the lifetime of its gate, so same-count edits and
    deletions cannot be mistaken for an unchanged snapshot.  A missing ledger,
    pending-table error, or malformed database returns ``None`` so callers
    rebuild conservatively.
    """
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id < 1:
        raise ValueError("user_id must be positive")
    try:
        if not _publication_schema_available(conn):
            return None
        row = conn.execute("PRAGMA data_version").fetchone()
        if row is None:
            return None
        pending = conn.execute(
            "SELECT 1 FROM cloud_publication_pending WHERE user_id = ? LIMIT 1",
            (user_id,),
        ).fetchone()
        return int(row[0]), pending is not None
    except (sqlite3.Error, TypeError, ValueError, OverflowError):
        return None


def snapshot_objects(
    path: str | os.PathLike[str],
    user_id: int,
    *,
    limit: int = MAX_BATCH_OBJECTS,
    include_streams: bool = False,
    include_derived: bool = True,
    offset: int = 0,
    derived_first: bool = False,
) -> list[CloudObject]:
    """Read a bounded, user-scoped object snapshot on a separate connection.

    ``offset`` is an object offset into one deterministic flattened snapshot,
    not a SQL row offset. This lets a caller page through derived objects and
    activity/detail/stream families without ever returning more than ``limit``
    objects. ``include_derived=False`` retains the legacy activity-only view.
    """
    if limit < 1 or limit > MAX_BATCH_OBJECTS:
        raise ValueError("limit is out of bounds")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset is out of bounds")
    objects = _all_snapshot_objects(
        path, user_id, include_streams=include_streams,
        include_derived=include_derived, derived_first=derived_first,
    )
    return objects[offset : offset + limit]


def _all_snapshot_objects(
    path: str | os.PathLike[str], user_id: int, *,
    include_streams: bool, include_derived: bool, derived_first: bool = False,
) -> list[CloudObject]:
    """Build the complete deterministic snapshot from one consistent read."""
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id < 1:
        raise ValueError("user_id must be positive")
    with readonly_connection(path) as conn:
        # One read transaction, so an import landing mid-build cannot pair one
        # ride's summary with its duplicate's detail. WAL readers do not block
        # writers; closing the connection ends the transaction.
        conn.execute("BEGIN")
        tables = _tables(conn)
        derived_enabled = bool(
            include_derived and {"users", "user_settings", "rider_profile"} & tables
        )
        records = _activity_rows(
            conn, user_id, _settings(conn, user_id),
            decode=(include_streams or derived_enabled),
            chronological=derived_enabled,
        )
        derived_objects: list[CloudObject] = []
        if derived_enabled:
            settings = _settings(conn, user_id)
            derived_objects = _derived_objects(conn, user_id, records, settings)
        else:
            settings = {}
        profile = _profile_row(conn, user_id) if derived_enabled else {}
        ftp = (
            _ftp_state(conn, user_id, settings, profile)
            if derived_enabled else {}
        )
        hr = _hr_state(settings, profile) if derived_enabled else {}
        activity_objects: list[CloudObject] = []
        detail_objects: list[CloudObject] = []
        publish_records = reversed(records) if derived_enabled else records
        for record in publish_records:
            data = dict(record["summary"])
            if include_streams and not derived_enabled:
                streams = record["streams"].decoded()
                if streams:
                    data["streams"] = streams
            safe_data = _safe_data(data)
            try:
                activity_object = CloudObject(
                    object_id=f"activity-{int(record['row']['id'])}",
                    kind="activity",
                    revision=max(1, int(record["row"]["id"])),
                    data=safe_data,
                )
            except ModelError:
                if "streams" not in safe_data:
                    raise
                safe_data.pop("streams")
                activity_object = CloudObject(
                    object_id=f"activity-{int(record['row']['id'])}",
                    kind="activity",
                    revision=max(1, int(record["row"]["id"])),
                    data=safe_data,
                )
            activity_objects.append(activity_object)
            if derived_enabled:
                detail, stream = _activity_detail(
                    conn, user_id, record, settings, ftp, hr,
                    include_streams=include_streams,
                )
                detail_objects.append(detail)
                if include_streams and stream is not None:
                    detail_objects.append(stream)
        if derived_first and derived_enabled:
            objects = derived_objects + activity_objects + detail_objects
        else:
            objects = activity_objects + detail_objects + derived_objects
        return objects


def snapshot_digest(objects: list[CloudObject]) -> str:
    """Return a stable integrity hash for a read-only snapshot."""
    material = json.dumps(
        [obj.wire() for obj in sorted(objects, key=lambda item: item.object_id)],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


_PUBLICATION_LEDGER_COLUMNS = {
    "user_id", "kind", "object_id", "published_revision", "content_digest",
    "deleted", "published_at",
}
_PUBLICATION_PENDING_COLUMNS = {
    "user_id", "batch_id", "revision", "options_digest", "objects_json",
    "created",
}
_PUBLICATION_STATE_COLUMNS = {"user_id", "last_revision"}


def _publication_schema_available(conn: sqlite3.Connection) -> bool:
    tables = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    if not {
        "cloud_publication_ledger", "cloud_publication_pending",
    } <= tables:
        return False
    for table, required in (
        ("cloud_publication_ledger", _PUBLICATION_LEDGER_COLUMNS),
        ("cloud_publication_pending", _PUBLICATION_PENDING_COLUMNS),
        ("cloud_publication_state", _PUBLICATION_STATE_COLUMNS),
    ):
        columns = {
            row["name"] for row in conn.execute(f"PRAGMA table_info({table})")
        }
        if not required <= columns:
            return False
    return True


def _content_digest(obj: CloudObject) -> str:
    material = {
        "id": obj.object_id,
        "kind": obj.kind,
        "data": dict(obj.data),
        "deleted": obj.deleted,
    }
    encoded = json.dumps(
        material, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _snapshot_options_digest(
    *, include_streams: bool, include_derived: bool, limit: int, offset: int,
    derived_first: bool = False,
) -> str:
    options = {
        "include_derived": bool(include_derived),
        "include_streams": bool(include_streams),
        "limit": limit,
        "offset": offset,
        "version": 1,
    }
    if derived_first:
        options["derived_first"] = True
    material = json.dumps(
        options,
        sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def _batch_identifier(
    objects: Sequence[CloudObject], revision: int, options_digest: str,
) -> str:
    material = json.dumps(
        {
            "objects": [
                {
                    "digest": _content_digest(obj),
                    "id": obj.object_id,
                    "kind": obj.kind,
                }
                for obj in sorted(objects, key=lambda item: (item.kind, item.object_id))
            ],
            "options": options_digest,
            "revision": revision,
            "version": 1,
        },
        sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    return "snapshot-" + hashlib.sha256(material).hexdigest()


def _pending_to_batch(row: sqlite3.Row) -> SyncBatch:
    raw_objects = json.loads(row["objects_json"])
    objects = tuple(
        CloudObject(
            object_id=raw["id"],
            kind=raw["kind"],
            revision=raw["revision"],
            data=raw.get("data", {}),
            deleted=raw.get("deleted", False),
        )
        for raw in raw_objects
    )
    return SyncBatch(
        batch_id=row["batch_id"], revision=int(row["revision"]), objects=objects,
    )


def _batch_objects_json(objects: Sequence[CloudObject]) -> str:
    return json.dumps(
        [obj.wire() for obj in objects],
        sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, allow_nan=False,
    )


def _batch_wire_size(
    batch_id: str, revision: int, objects: Sequence[CloudObject],
) -> int:
    return len(json.dumps(
        {
            "batch_id": batch_id,
            "revision": revision,
            "objects": [obj.wire() for obj in objects],
        },
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8"))


def _object_wire_size(obj: CloudObject) -> int:
    return len(json.dumps(
        obj.wire(), sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8"))


@contextmanager
def _publication_connection(
    path: str | os.PathLike[str], *, durable: bool = False,
) -> Iterator[sqlite3.Connection]:
    conn = db.connect(str(path), durable=durable)
    try:
        yield conn
    finally:
        conn.close()


def snapshot_batch(
    path: str | os.PathLike[str],
    user_id: int,
    *,
    batch_id: Optional[str] = None,
    revision: Optional[int] = None,
    limit: int = MAX_BATCH_OBJECTS,
    include_streams: bool = False,
    include_derived: bool = True,
    offset: int = 0,
    derived_first: bool = False,
    previously_published: Optional[Mapping[str, Mapping[str, object]]] = None,
    complete: Optional[bool] = None,
    republish: bool = False,
) -> Optional[SyncBatch]:
    """Prepare one resumable changed-object batch.

    A prepared batch is kept in the local pending table until the caller
    confirms a successful server response with :func:`commit_snapshot_batch`.
    That makes a lost response retry the exact same idempotency key and
    payload. ``republish`` bypasses the ledger for an explicit full snapshot;
    the high-level client clears the ledger once and then uses normal delta
    paging so committed pages are not sent again.
    """
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id < 1:
        raise ValueError("user_id must be positive")
    if limit < 1 or limit > MAX_BATCH_OBJECTS:
        raise ValueError("limit is out of bounds")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset is out of bounds")
    if (batch_id is None) != (revision is None):
        raise ValueError("batch_id and revision must be supplied together")
    if revision is not None and (revision < 1 or revision > (1 << 63) - 1):
        raise ValueError("revision is out of bounds")

    # Preserve the caller-owned convergence API used by the history-cutoff
    # publisher. It deliberately remains a pure read, while automatic delta
    # publication below owns its durable local ledger.
    if previously_published is not None:
        if batch_id is None or revision is None:
            raise ValueError(
                "batch_id and revision are required with previously_published"
            )
        objects = snapshot_objects(
            path, user_id, limit=limit, include_streams=include_streams,
            include_derived=include_derived, offset=offset,
            derived_first=derived_first,
        )
        if complete is None:
            complete = offset == 0 and len(objects) < limit
        objects = snapshot_convergence(
            previously_published, objects, complete=complete,
        )
        if not objects:
            return None
        if len(objects) > MAX_BATCH_OBJECTS:
            raise ValueError(
                "complete snapshot exceeds one sync batch; paginate before convergence"
            )
        versioned = tuple(replace(obj, revision=revision) for obj in objects)
        return SyncBatch(
            batch_id=batch_id, revision=revision, objects=versioned,
        )

    options_digest = _snapshot_options_digest(
        include_streams=include_streams, include_derived=include_derived,
        limit=limit, offset=offset, derived_first=derived_first,
    )

    # Resolve an already prepared batch before inflating the complete local
    # snapshot. A retry must send the durable payload verbatim; recomputing
    # every activity and derived object first only wastes work and can delay
    # recovery while the desktop is offline.
    with _publication_connection(path) as conn:
        if _publication_schema_available(conn):
            if republish:
                pending = conn.execute(
                    "SELECT batch_id FROM cloud_publication_pending "
                    "WHERE user_id = ? LIMIT 1",
                    (user_id,),
                ).fetchone()
                if pending is not None:
                    raise SnapshotError(
                        "another publication batch is still pending"
                    )
            elif batch_id is not None:
                pending = conn.execute(
                    "SELECT * FROM cloud_publication_pending "
                    "WHERE user_id = ? AND batch_id = ?",
                    (user_id, batch_id),
                ).fetchone()
                if pending is None:
                    other_pending = conn.execute(
                        "SELECT batch_id FROM cloud_publication_pending "
                        "WHERE user_id = ? LIMIT 1",
                        (user_id,),
                    ).fetchone()
                    if other_pending is not None:
                        raise SnapshotError(
                            "another publication batch is still pending"
                        )
                elif revision is not None and int(pending["revision"]) != revision:
                    raise SnapshotError("pending batch revision does not match")
                elif pending is not None:
                    return _pending_to_batch(pending)
            else:
                pending = conn.execute(
                    "SELECT * FROM cloud_publication_pending "
                    "WHERE user_id = ? ORDER BY revision ASC LIMIT 1",
                    (user_id,),
                ).fetchone()
                if pending is not None:
                    if revision is not None and int(pending["revision"]) != revision:
                        raise SnapshotError("pending batch revision does not match")
                    return _pending_to_batch(pending)

    current = _all_snapshot_objects(
        path, user_id, include_streams=include_streams,
        include_derived=include_derived, derived_first=derived_first,
    )
    current_by_key = {(obj.kind, obj.object_id): obj for obj in current}

    # A hand-built legacy fixture may not have the current schema. Preserve
    # the old pure-read behavior there; initialized application databases have
    # the ledger through migration 35 and sync state through migration 36.
    with _publication_connection(path) as conn:
        if not _publication_schema_available(conn):
            objects = current[offset : offset + limit]
            if not objects:
                return None
            resolved_revision = revision if revision is not None else 1
            resolved_batch_id = batch_id or _batch_identifier(
                objects, resolved_revision, options_digest,
            )
            versioned = tuple(
                replace(obj, revision=resolved_revision) for obj in objects
            )
            return SyncBatch(
                batch_id=resolved_batch_id,
                revision=resolved_revision,
                objects=versioned,
            )

        conn.execute("BEGIN IMMEDIATE")
        try:
            if republish:
                pending = conn.execute(
                    "SELECT batch_id FROM cloud_publication_pending "
                    "WHERE user_id = ? LIMIT 1",
                    (user_id,),
                ).fetchone()
                if pending is not None:
                    raise SnapshotError(
                        "another publication batch is still pending"
                    )
            else:
                if batch_id is not None:
                    pending = conn.execute(
                        "SELECT * FROM cloud_publication_pending "
                        "WHERE user_id = ? AND batch_id = ?",
                        (user_id, batch_id),
                    ).fetchone()
                    if pending is None:
                        other_pending = conn.execute(
                            "SELECT batch_id FROM cloud_publication_pending "
                            "WHERE user_id = ? LIMIT 1",
                            (user_id,),
                        ).fetchone()
                        if other_pending is not None:
                            raise SnapshotError(
                                "another publication batch is still pending"
                            )
                else:
                    pending = conn.execute(
                        "SELECT * FROM cloud_publication_pending "
                        "WHERE user_id = ? "
                        "ORDER BY revision ASC LIMIT 1",
                        (user_id,),
                    ).fetchone()
                if pending is not None:
                    if (
                        revision is not None
                        and int(pending["revision"]) != revision
                    ):
                        raise SnapshotError("pending batch revision does not match")
                    batch = _pending_to_batch(pending)
                    conn.rollback()
                    return batch

            ledger_rows = conn.execute(
                "SELECT * FROM cloud_publication_ledger WHERE user_id = ?",
                (user_id,),
            ).fetchall()
            ledger = {
                (row["kind"], row["object_id"]): row for row in ledger_rows
            }
            candidates = []
            for key, obj in current_by_key.items():
                prior = ledger.get(key)
                if (
                    republish
                    or prior is None
                    or prior["content_digest"] != _content_digest(obj)
                ):
                    candidates.append(obj)
            if not republish:
                for key, prior in ledger.items():
                    if key not in current_by_key and not bool(prior["deleted"]):
                        candidates.append(
                            CloudObject(
                                object_id=prior["object_id"],
                                kind=prior["kind"],
                                revision=max(1, int(prior["published_revision"])),
                                data={},
                                deleted=True,
                            )
                        )
            max_revision = max(
                [int(row["published_revision"]) for row in ledger_rows]
                + [
                    int(row["revision"])
                    for row in conn.execute(
                        "SELECT revision FROM cloud_publication_pending "
                        "WHERE user_id = ?", (user_id,),
                    ).fetchall()
                ]
                + [
                    int(state["last_revision"])
                    for state in conn.execute(
                        "SELECT last_revision FROM cloud_publication_state "
                        "WHERE user_id = ?", (user_id,),
                    ).fetchall()
                ]
                + [0]
            )
            resolved_revision = revision if revision is not None else max_revision + 1
            if revision is None and resolved_revision <= max_revision:
                raise ValueError("revision is not newer than the publication ledger")
            if revision is not None and resolved_revision <= max_revision:
                raise ValueError("revision is not newer than the publication ledger")

            if derived_first:
                current_order = {
                    (obj.kind, obj.object_id): index
                    for index, obj in enumerate(current)
                }
                candidates.sort(key=lambda obj: (
                    1 if obj.deleted else 0,
                    current_order.get(
                        (obj.kind, obj.object_id), len(current_order)
                    ),
                    obj.kind,
                    obj.object_id,
                ))
            else:
                candidates.sort(key=lambda obj: (obj.kind, obj.object_id))
            versioned_candidates = tuple(
                obj if obj.revision == resolved_revision
                else replace(obj, revision=resolved_revision)
                for obj in candidates
            )
            wire_batch_id = batch_id or _AUTO_BATCH_ID_PLACEHOLDER
            wire_size = _batch_wire_size(wire_batch_id, resolved_revision, ())
            objects = []
            for candidate in versioned_candidates[offset:]:
                if len(objects) >= limit:
                    break
                next_wire_size = wire_size + _object_wire_size(candidate)
                if objects:
                    next_wire_size += 1  # comma between JSON array entries
                if next_wire_size >= MAX_SYNC_REQUEST_BYTES:
                    if not objects:
                        raise SnapshotError("one snapshot object exceeds request limit")
                    break
                objects.append(candidate)
                wire_size = next_wire_size
            if not objects:
                conn.rollback()
                return None
            resolved_batch_id = batch_id or _batch_identifier(
                tuple(objects),
                resolved_revision, options_digest,
            )
            existing = conn.execute(
                "SELECT * FROM cloud_publication_pending "
                "WHERE user_id = ? AND batch_id = ?",
                (user_id, resolved_batch_id),
            ).fetchone()
            if existing is not None:
                batch = _pending_to_batch(existing)
                conn.rollback()
                return batch

            versioned = tuple(objects)
            batch = SyncBatch(
                batch_id=resolved_batch_id,
                revision=resolved_revision,
                objects=versioned,
            )
            conn.execute(
                "INSERT INTO cloud_publication_state (user_id, last_revision) "
                "VALUES (?, ?) ON CONFLICT(user_id) DO UPDATE SET "
                "last_revision = MAX(last_revision, excluded.last_revision)",
                (user_id, resolved_revision),
            )
            conn.execute(
                "INSERT INTO cloud_publication_pending "
                "(user_id, batch_id, revision, options_digest, objects_json, created) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    user_id, resolved_batch_id, resolved_revision, options_digest,
                    _batch_objects_json(versioned), utc_now().isoformat(),
                ),
            )
            conn.commit()
            return batch
        except Exception:
            conn.rollback()
            raise


def commit_snapshot_batch(
    path: str | os.PathLike[str], user_id: int, batch: SyncBatch,
) -> None:
    """Acknowledge a successfully uploaded batch in the local ledger."""
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id < 1:
        raise ValueError("user_id must be positive")
    if not isinstance(batch, SyncBatch):
        raise TypeError("batch must be a SyncBatch")
    with _publication_connection(path) as conn:
        if not _publication_schema_available(conn):
            raise SnapshotError("publication ledger is unavailable")
        conn.execute("BEGIN IMMEDIATE")
        try:
            pending = conn.execute(
                "SELECT * FROM cloud_publication_pending "
                "WHERE user_id = ? AND batch_id = ?",
                (user_id, batch.batch_id),
            ).fetchone()
            expected = _batch_objects_json(batch.objects)
            if pending is not None:
                if (
                    int(pending["revision"]) != batch.revision
                    or pending["objects_json"] != expected
                ):
                    raise SnapshotError("prepared batch payload does not match")
            else:
                for obj in batch.objects:
                    prior = conn.execute(
                        "SELECT published_revision, content_digest, deleted "
                        "FROM cloud_publication_ledger WHERE user_id = ? "
                        "AND kind = ? AND object_id = ?",
                        (user_id, obj.kind, obj.object_id),
                    ).fetchone()
                    if (
                        prior is None
                        or int(prior["published_revision"]) != batch.revision
                        or prior["content_digest"] != _content_digest(obj)
                    ):
                        raise SnapshotError("batch was not prepared")
                conn.rollback()
                return

            now = utc_now().isoformat()
            for obj in batch.objects:
                digest = _content_digest(obj)
                prior = conn.execute(
                    "SELECT published_revision, content_digest FROM "
                    "cloud_publication_ledger WHERE user_id = ? AND kind = ? "
                    "AND object_id = ?",
                    (user_id, obj.kind, obj.object_id),
                ).fetchone()
                if prior is not None:
                    old_revision = int(prior["published_revision"])
                    if old_revision > batch.revision:
                        raise SnapshotError("publication revision moved backwards")
                    if (
                        old_revision == batch.revision
                        and prior["content_digest"] != digest
                    ):
                        raise SnapshotError("publication revision has another payload")
                conn.execute(
                    "INSERT INTO cloud_publication_ledger "
                    "(user_id, kind, object_id, published_revision, "
                    "content_digest, deleted, published_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(user_id, kind, object_id) DO UPDATE SET "
                    "published_revision = excluded.published_revision, "
                    "content_digest = excluded.content_digest, "
                    "deleted = excluded.deleted, published_at = excluded.published_at",
                    (
                        user_id, obj.kind, obj.object_id, batch.revision, digest,
                        int(obj.deleted), now,
                    ),
                )
            conn.execute(
                "DELETE FROM cloud_publication_pending "
                "WHERE user_id = ? AND batch_id = ?",
                (user_id, batch.batch_id),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def clear_snapshot_publication(
    path: str | os.PathLike[str], user_id: int, *, reject_pending: bool = False,
    durable: bool = False,
) -> None:
    """Forget object acknowledgements while retaining the revision high-water mark."""
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id < 1:
        raise ValueError("user_id must be positive")
    with _publication_connection(path, durable=durable) as conn:
        if not _publication_schema_available(conn):
            raise SnapshotError("publication ledger is unavailable")
        conn.execute("BEGIN IMMEDIATE")
        try:
            if reject_pending and conn.execute(
                "SELECT 1 FROM cloud_publication_pending WHERE user_id = ? LIMIT 1",
                (user_id,),
            ).fetchone() is not None:
                raise SnapshotError("another publication batch is still pending")
            conn.execute(
                "DELETE FROM cloud_publication_pending WHERE user_id = ?",
                (user_id,),
            )
            conn.execute(
                "DELETE FROM cloud_publication_ledger WHERE user_id = ?",
                (user_id,),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise


reset_snapshot_publication = clear_snapshot_publication


def snapshot_convergence(
    previously_published: Mapping[str, Mapping[str, object]],
    current: list[CloudObject],
    *,
    complete: bool = False,
) -> list[CloudObject]:
    """Add explicit tombstones for objects absent from a new safe snapshot.

    The caller supplies its publication state because this branch has no local
    publication ledger. A tombstone is a convergence request, not a claim that
    the cloud API has deleted stored data; the existing API must apply it. The
    caller must assert that ``current`` contains the complete snapshot; a
    partial page is returned unchanged so it cannot create false tombstones.
    """
    if not isinstance(complete, bool):
        raise TypeError("complete must be a bool")
    if not complete:
        return list(current)
    current_ids = {obj.object_id for obj in current}
    tombstones = []
    for object_id, state in previously_published.items():
        if object_id in current_ids:
            continue
        if not isinstance(state, Mapping):
            raise ValueError("published state must contain kind and revision")
        kind = state.get("kind")
        revision = state.get("revision")
        if not isinstance(kind, str) or not isinstance(revision, int) or isinstance(revision, bool):
            raise ValueError("published state must contain kind and revision")
        if revision < 1:
            raise ValueError("published revision must be positive")
        tombstones.append(
            CloudObject(object_id=object_id, kind=kind, revision=revision + 1,
                        data={}, deleted=True)
        )
    return [*current, *tombstones]


# ---------------------------------------------------------------------------
# The ``profile`` object kind
# ---------------------------------------------------------------------------
# One object, one field: the rider's current FTP.  It exists so the walking
# skeleton (#171) has something real to carry end to end, and it is
# deliberately the smallest thing that can be.  Issue #154 owns the full
# object model, and a richer ``profile`` invented here would collide with it.
#
# Nothing else about the rider goes in.  Weight, heart-rate maxima, zones and
# provenance are all things #154 gets to shape; a number the phone renders is
# not.
PROFILE_OBJECT_ID = "profile"
PROFILE_KIND = "profile"


def _finite_positive(value: object) -> Optional[float]:
    """``value`` as a usable wattage, or ``None``.

    A NaN or an infinity would be refused by the wire model later, after the
    caller had already built a batch around it; a non-positive number is not
    an FTP.  Both are filtered here, at the read.
    """

    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if number != number or number in (float("inf"), float("-inf")) or number <= 0:
        return None
    return number


def _current_ftp_watts(conn: sqlite3.Connection, user_id: int) -> Optional[float]:
    """The FTP the desktop would show, read on a read-only connection.

    Precedence mirrors :func:`wattracker.ingest.importer.current_ftp` for its
    first two steps -- the rider's manual override, then the newest
    ``ftp_history`` row -- and deliberately stops there.  The third step is a
    live detraining-decayed *estimate*, which needs ``init_db()`` and a write
    connection, and an estimate is not a fact about the rider worth publishing
    to another device as though it were one.  A rider with neither a stated
    nor a recorded FTP publishes no profile at all, rather than a default that
    would arrive on the phone looking like a measurement.
    """

    try:
        row = conn.execute(
            "SELECT ftp FROM user_settings WHERE user_id = ?", (user_id,)
        ).fetchone()
    except sqlite3.Error:
        row = None
    if row is not None and row["ftp"] is not None:
        override = _finite_positive(row["ftp"])
        if override is not None:
            return override
    try:
        row = conn.execute(
            "SELECT ftp_watts FROM ftp_history WHERE user_id = ? "
            "ORDER BY date DESC LIMIT 1",
            (user_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return _finite_positive(row["ftp_watts"])


def profile_object(
    path: str | os.PathLike[str], user_id: int, *, revision: int = 1
) -> Optional[CloudObject]:
    """The rider's ``profile`` object, or ``None`` when there is no FTP.

    ``revision`` is the publisher's counter, not a database row id: the
    profile is a single mutable object, so there is no local row whose
    identity could supply a version.  Callers publishing it in a batch pass
    the batch revision, which is monotonic by construction.
    """

    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id < 1:
        raise ValueError("user_id must be positive")
    with readonly_connection(path) as conn:
        ftp_watts = _current_ftp_watts(conn, user_id)
    if ftp_watts is None:
        return None
    return CloudObject(
        object_id=PROFILE_OBJECT_ID,
        kind=PROFILE_KIND,
        revision=revision,
        data={"ftp_watts": ftp_watts},
    )


MAX_SNAPSHOT_PUBLISH_PAGES = 64


def snapshot_publish_pages(
    path: str | os.PathLike[str],
    user_id: int,
    *,
    batch_id: str,
    revision: int,
    limit: int = MAX_BATCH_OBJECTS,
    include_streams: bool = False,
    include_derived: bool = True,
    max_pages: int = MAX_SNAPSHOT_PUBLISH_PAGES,
) -> list[SyncBatch]:
    """Page the full read-only snapshot into publishable batches.

    ``snapshot_objects`` puts activity and activity-detail objects before
    derived ones (``profile``, ``training_state``, ``load_point``, ``curve``,
    ...), and other callers depend on that ordering and its offset contract,
    so it is not reordered here. A rider with enough activities pushes the
    derived objects past a single page's ``limit``; wrapping just the first
    page in one batch would silently drop them. Paging here returns one ``SyncBatch`` per page, each
    carrying at most ``limit`` objects, with a batch id derived from
    ``batch_id`` and a revision counting up from ``revision`` so a caller can
    post them as an ordered sequence of otherwise-independent batches.

    An empty list means there is nothing to publish. ``max_pages`` bounds the
    walk so a pathological database cannot page forever.
    """

    if max_pages < 1:
        raise ValueError("max_pages must be positive")
    if limit < 1 or limit > MAX_BATCH_OBJECTS:
        raise ValueError("limit is out of bounds")
    objects = _all_snapshot_objects(
        path, user_id, include_streams=include_streams,
        include_derived=include_derived,
    )
    batches: list[SyncBatch] = []
    for offset in range(0, len(objects), limit):
        if len(batches) == max_pages:
            raise SnapshotError(
                f"snapshot for user {user_id} exceeds {max_pages} pages "
                f"at limit={limit}"
            )
        batches.append(SyncBatch(
            batch_id=f"{batch_id}-{len(batches) + 1}",
            revision=revision + len(batches),
            objects=tuple(objects[offset : offset + limit]),
        ))
    return batches


def profile_batch(
    path: str | os.PathLike[str],
    user_id: int,
    *,
    batch_id: str,
    revision: int,
) -> Optional[SyncBatch]:
    """One batch carrying only the profile object.

    ``None`` when there is nothing to publish: a batch with no objects is
    invalid by model, so the absence is returned rather than an empty batch.
    """

    obj = profile_object(path, user_id, revision=revision)
    if obj is None:
        return None
    return SyncBatch(batch_id=batch_id, revision=revision, objects=(obj,))
