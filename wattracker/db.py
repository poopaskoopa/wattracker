"""SQLite storage (stdlib only) with per-user isolation.

Everything a user owns - activities, streams, ftp_history, settings - is scoped
by ``user_id``. Schema changes bump ``SCHEMA_VERSION``. Versions with an entry
in ``_MIGRATIONS`` are upgraded in place (no data loss); anything without a
migration chain falls back to a clean drop/recreate.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import logging
import math
import os
import sqlite3
import urllib.parse
import zlib
from typing import Callable, Dict, Iterator, List, Optional, Sequence, Union

from .config import db_path
from .config import _restrict
from .paths import safe_zwift_id
from .timeutil import (
    local_today,
    parse_naive,
    to_user_timezone,
    utc_now,
    valid_timezone,
)

_log = logging.getLogger(__name__)

SCHEMA_VERSION = 43


def _restrict_db_files(path: str) -> None:
    """Best-effort owner-only lockdown of the DB file and its WAL/SHM sidecars.

    The DB holds password hashes and encrypted Zwift credentials, so it must not
    be readable by other accounts. Delegates to ``config._restrict``: 0600 on
    POSIX, an owner-only ACL on Windows. Best-effort - filesystems that don't
    support either (some network mounts) must not crash the app.
    """
    for p in (path, path + "-wal", path + "-shm"):
        _restrict(p, 0o600, is_dir=False)

# In-app rides are named "Ride <ISO date> <workout name>" (ble/runner.py);
# imported rows carry the .fit file's basename. The distinction is what tells
# the two sources apart in SQL (the '_' are LIKE single-char wildcards).
IN_APP_FILENAME_SQL = "filename LIKE 'Ride ____-__-__ %' AND filename NOT LIKE '%.fit'"


def _add_duplicate_of_and_backfill_utc(conn: sqlite3.Connection) -> None:
    """v18 -> v19: add ``duplicate_of``, then rewrite in-app start_time as UTC.

    The two steps are one unit because the column doubles as the "already
    migrated" marker. Shifting timestamps is the only migration here that is
    not naturally repeatable - running it twice moves a ride another four or
    five hours - and the version counter alone does not protect a database
    that was left at v18 with the column already added. If the column is
    present, this version has already run and there is nothing to do.
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(activities)")}
    if "duplicate_of" in columns:
        return
    conn.execute("ALTER TABLE activities ADD COLUMN duplicate_of INTEGER")
    _backfill_inapp_utc(conn)


def _backfill_inapp_utc(conn: sqlite3.Connection) -> None:
    """Rewrite in-app rides' naive-local start_time as naive UTC.

    Until v19 an in-app ride stored ``datetime.now()`` (local) while an
    imported .fit stored UTC, so the same ride recorded by both landed hours
    apart. One UPDATE fixes every historical row: a CASE over the local
    timezone's offset ranges picks the offset that was actually in force at
    each timestamp (so historical DST is honored), and every row is shifted
    exactly once regardless of statement ordering.

    Not idempotent on its own - see ``_add_duplicate_of_and_backfill_utc``.
    """
    from .timeutil import local_offset_ranges

    now = _dt.datetime.now()  # local on purpose: bounds a local-offset scan
    ranges = local_offset_ranges(
        _dt.datetime(2000, 1, 1), now + _dt.timedelta(days=366)
    )
    prev = ranges[0][1]
    if len(ranges) == 1:
        # A timezone that has never observed DST (UTC, Tokyo, Phoenix) yields a
        # single range, and "CASE ELSE x END" with no WHEN is a syntax error.
        shift = str(-prev)
    else:
        case = "CASE "
        for boundary, offset in ranges[1:]:
            case += f"WHEN start_time < '{boundary.isoformat()}' THEN {-prev} "
            prev = offset
        shift = case + f"ELSE {-prev} END"
    conn.execute(
        # COALESCE keeps an unparseable timestamp as-is instead of nulling it;
        # substr(...,20) carries the original fractional seconds across, since
        # strftime would truncate them to milliseconds.
        "UPDATE activities SET start_time = COALESCE("
        f"strftime('%Y-%m-%dT%H:%M:%S', start_time, printf('%+d seconds', {shift}))"
        " || substr(start_time, 20), start_time) "
        f"WHERE start_time IS NOT NULL AND {IN_APP_FILENAME_SQL}"
    )


# One row per (user, local calendar date). ``source`` records who put the
# number there (manual | zwift_ride | zwift_profile) and ``record_weight``
# enforces the write priority, so the row that exists is the winner for that
# date; consumers never re-arbitrate. Dates are the rider's LOCAL dates while
# activity timestamps stay UTC - see timeutil.to_user_timezone - EXCEPT that a
# race with no matching imported ride has no instant to convert, so both
# _weight_date and _backfill_weight_history deliberately file it under its
# UTC event_date instead.
_WEIGHT_HISTORY_DDL = """
CREATE TABLE IF NOT EXISTS weight_history (
    user_id    INTEGER NOT NULL,
    date       TEXT NOT NULL,          -- user's LOCAL calendar date (YYYY-MM-DD),
                                        -- or the UTC event_date when no ride matched
    weight_kg  REAL NOT NULL,
    source     TEXT NOT NULL DEFAULT 'manual',
    PRIMARY KEY(user_id, date),
    FOREIGN KEY(user_id) REFERENCES users(id)
);
"""


def _user_timezones(conn: sqlite3.Connection) -> Dict[int, Optional[str]]:
    """Each user's saved IANA timezone, for migrations that date rows locally.

    Missing column/table (a database old enough to predate either) yields an
    empty map, and every caller then falls back to UTC - a migration must
    still complete on such a database rather than abort the upgrade.
    """
    try:
        rows = conn.execute(
            "SELECT user_id, timezone FROM user_settings"
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {r["user_id"]: r["timezone"] for r in rows}


def _promote_weight_scalar(conn: sqlite3.Connection) -> None:
    """v33 -> v34: file the rider's typed weight as a manual weigh-in today.

    ``user_settings.weight_kg`` is the number the rider typed, and before this
    version it WAS the divisor for every W/kg on the site. Left as a bare
    scalar it would be shadowed the moment any history row existed
    (``weight_resolution`` prefers history), so an archived race weight would
    become the divisor for today's rides and today's numbers would silently
    change at upgrade. Promoting it to a dated row keeps it the latest word:
    it is dated the rider's local upgrade day, so it wins for current rides,
    and it is ``manual``, so no Zwift-derived write can ever displace it.

    Runs BEFORE _backfill_weight_history: both insert with ON CONFLICT DO
    NOTHING, so writing the manual row first is what makes it win the upgrade
    day against a race ridden the same day - which is the precedence
    record_weight enforces everywhere else (manual > zwift_ride). A row that
    somehow already exists for that date is left alone. A missing, unusable or
    non-positive scalar promotes nothing: there is no measurement to file.
    """
    conn.execute(_WEIGHT_HISTORY_DDL)
    zones = _user_timezones(conn)
    try:
        rows = conn.execute(
            "SELECT user_id, weight_kg FROM user_settings "
            "WHERE weight_kg IS NOT NULL"
        ).fetchall()
    except sqlite3.OperationalError:
        return
    now = utc_now()
    for row in rows:
        weight = _positive_finite(row["weight_kg"])
        if weight is None:
            continue
        date = local_today(zones.get(row["user_id"]), now).isoformat()
        conn.execute(
            "INSERT INTO weight_history (user_id, date, weight_kg, source) "
            "VALUES (?, ?, ?, 'manual') "
            "ON CONFLICT(user_id, date) DO NOTHING",
            (row["user_id"], date, weight),
        )


def _backfill_weight_history(conn: sqlite3.Connection) -> None:
    """v33 -> v34: seed weight_history from the per-ride Zwift weights.

    The table is brand new, so its DDL runs HERE as well as in _SCHEMA: the
    migration executes before _SCHEMA on a database upgrading from v33, and a
    bare INSERT would hit a table that does not exist yet (and init_db swallows
    "no such table" as an upgrade quirk, which would silently skip the
    backfill). Running it here is what makes the upgrade keep data.

    Each Zwift race already carried the rider's weight for its own date, so
    reusing those values as the first history rows re-uses a measurement Zwift
    actually reported, one per date (ON CONFLICT keeps one).

    The dates need converting: ``race_results.event_date`` is a UTC date while
    this table is keyed on the rider's LOCAL date, so a race ridden at 05:30Z
    west of Greenwich would be filed a day late and disagree with the ride
    page. A date alone cannot be converted - only an instant can - so the
    matching imported ride supplies the time of day and the conversion is the
    same one pipeline.py and power_profile.py do. A race with no imported ride
    keeps its own date: there is no instant to convert, and no other page
    resolves that ride, so nothing can disagree about it.

    Rows are taken oldest first, so when two UTC dates collapse onto one local
    date the earlier race wins deterministically; the rider's own typed weight
    is filed first (see _promote_weight_scalar) and outranks all of this.

    Matching the ride must follow the same precedence the runtime resolver
    (``races._weight_date``) uses, or the two can disagree about which ride a
    race belongs to: when the race row carries ``activity_id``, that specific
    activity is used (if it still exists and has a parseable start_time);
    only when it is unset or does not resolve does this fall back to the
    duration-closest match on the event date.
    """
    conn.execute(_WEIGHT_HISTORY_DDL)
    zones = _user_timezones(conn)
    try:
        rows = conn.execute(
            "SELECT user_id, event_date, weight_kg, duration_s, activity_id "
            "FROM race_results WHERE weight_kg IS NOT NULL "
            "ORDER BY event_date ASC, rowid ASC"
        ).fetchall()
    except sqlite3.OperationalError:
        rows = conn.execute(
            "SELECT user_id, event_date, weight_kg, duration_s FROM race_results "
            "WHERE weight_kg IS NOT NULL ORDER BY event_date ASC, rowid ASC"
        ).fetchall()
    for row in rows:
        date = row["event_date"]
        if not date:
            continue
        ride = None
        activity_id = row["activity_id"] if "activity_id" in row.keys() else None
        if activity_id:
            try:
                ride = conn.execute(
                    "SELECT start_time FROM activities WHERE user_id = ? "
                    "AND id = ?",
                    (row["user_id"], activity_id),
                ).fetchone()
            except sqlite3.OperationalError:
                ride = None
        if ride is None or ride["start_time"] is None:
            try:
                ride = conn.execute(
                    "SELECT start_time FROM activities WHERE user_id = ? "
                    "AND start_time LIKE ? "
                    "ORDER BY ABS(COALESCE(duration_s, 0) - ?) ASC, start_time ASC "
                    "LIMIT 1",
                    (row["user_id"], date + "%", row["duration_s"] or 0),
                ).fetchone()
            except sqlite3.OperationalError:
                ride = None
        started = parse_naive(ride["start_time"]) if ride is not None else None
        if started is not None:
            date = to_user_timezone(
                started, zones.get(row["user_id"])
            ).date().isoformat()
        conn.execute(
            "INSERT INTO weight_history (user_id, date, weight_kg, source) "
            "VALUES (?, ?, ?, 'zwift_ride') "
            "ON CONFLICT(user_id, date) DO NOTHING",
            (row["user_id"], date, row["weight_kg"]),
        )


def _backfill_plan_completion_dates(conn: sqlite3.Connection) -> None:
    """v36 -> v37: reconcile UTC-prefix completion dates with rider-local dates."""
    zones = _user_timezones(conn)
    rows = conn.execute(
        "SELECT w.id, w.user_id, w.completed_date, a.start_time "
        "FROM plan_workouts w JOIN activities a "
        "ON a.id = w.completed_activity_id AND a.user_id = w.user_id"
    ).fetchall()
    for row in rows:
        started = parse_naive(row["start_time"])
        if started is None:
            continue
        try:
            completed = to_user_timezone(
                started, zones.get(row["user_id"])
            ).date().isoformat()
        except (OverflowError, OSError, ValueError):
            # A syntactically valid but unrepresentable instant is not safe
            # evidence for a date correction; leave the completion untouched.
            continue
        if row["completed_date"] != completed:
            conn.execute(
                "UPDATE plan_workouts SET completed_date=? WHERE id=?",
                (completed, row["id"]),
            )


def _migrate_cloud_sync_endpoints(conn: sqlite3.Connection) -> None:
    """v37 -> v38: split the desktop cloud endpoint by deployment plane."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(cloud_sync_state)")}
    if "read_endpoint" not in columns:
        conn.execute("ALTER TABLE cloud_sync_state ADD COLUMN read_endpoint TEXT")
    if "sync_endpoint" not in columns:
        conn.execute("ALTER TABLE cloud_sync_state ADD COLUMN sync_endpoint TEXT")
    if "endpoint" in columns:
        conn.execute(
            "UPDATE cloud_sync_state SET read_endpoint = endpoint "
            "WHERE read_endpoint IS NULL AND endpoint IS NOT NULL"
        )


def _retire_rpe_suggestions(conn: sqlite3.Connection) -> None:
    """v42 -> v43: supersede what the retired RPE feedback left pending.

    The weekly check is the only source of FTP suggestions (#540). A pending
    'rpe' row never passed its evidence gates or its cap, so it must not be
    accepted. Only the status and its timestamp change: the row and its
    evidence stay as history, and no FTP, check or resolved row is touched.
    """
    conn.execute(
        "UPDATE ftp_suggestions SET status='superseded',resolved=? "
        "WHERE status='pending' AND source='rpe'",
        (utc_now().isoformat(),),
    )


# In-place migrations: version N -> N+1 statement lists. A database whose
# version has an unbroken chain here is upgraded without losing live data.
# (Brand-new tables need no ALTERs - init_db runs _SCHEMA after migrating - but
# each version still needs an entry, even an empty list, to keep the chain.)
# An entry may also be a callable taking the open connection, for a migration
# whose SQL has to be computed (see _backfill_inapp_utc).
_MIGRATIONS: Dict[int, Sequence[Union[str, Callable[[sqlite3.Connection], None]]]] = {
    3: [
        "ALTER TABLE plan_workouts ADD COLUMN completed_activity_id INTEGER",
        "ALTER TABLE plan_workouts ADD COLUMN completed_date TEXT",
    ],
    4: [
        "ALTER TABLE plan_workouts ADD COLUMN adapted TEXT",
        "ALTER TABLE plan_workouts ADD COLUMN adapted_at TEXT",
    ],
    5: [
        "ALTER TABLE user_settings ADD COLUMN zwift_email TEXT",
        "ALTER TABLE user_settings ADD COLUMN zwift_password_enc TEXT",
        "ALTER TABLE race_sync ADD COLUMN auth_failed INTEGER NOT NULL DEFAULT 0",
    ],
    6: [
        "ALTER TABLE user_settings ADD COLUMN weight_kg REAL",
    ],
    7: [
        "ALTER TABLE race_results ADD COLUMN source_type TEXT",
    ],
    8: [
        # New table ooto_ranges is created by _SCHEMA after migrating.
    ],
    9: [
        "ALTER TABLE race_results ADD COLUMN distance_km REAL",
    ],
    10: [
        "ALTER TABLE plan_workouts ADD COLUMN rpe INTEGER",
        "ALTER TABLE plans ADD COLUMN model TEXT",
    ],
    11: [
        # New table scanned_files is created by _SCHEMA after migrating.
    ],
    12: [
        "ALTER TABLE plan_workouts ADD COLUMN variant TEXT",
    ],
    13: [
        "ALTER TABLE race_results ADD COLUMN zp_event_id TEXT",
    ],
    14: [
        "ALTER TABLE plan_workouts ADD COLUMN compliance REAL",
        "ALTER TABLE plan_workouts ADD COLUMN effective_ftp REAL",
        "ALTER TABLE plan_workouts ADD COLUMN feedback_applied INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE plan_workouts ADD COLUMN feedback_batch_id INTEGER",
        # New standalone_workouts and ftp_feedback_batches tables are created
        # by _SCHEMA after migrating.
    ],
    15: [
        "ALTER TABLE race_results ADD COLUMN avg_hr REAL",
        "ALTER TABLE race_results ADD COLUMN max_hr REAL",
        "ALTER TABLE race_results ADD COLUMN weight_kg REAL",
    ],
    16: [
        "ALTER TABLE user_settings ADD COLUMN hr_max INTEGER",
    ],
    17: [
        "ALTER TABLE activities ADD COLUMN rpe INTEGER",
    ],
    18: [
        _add_duplicate_of_and_backfill_utc,
    ],
    19: [
        # The generator inputs a plan was built from ("the recipe"), so a plan
        # can be recomputed from scratch instead of incrementally patched.
        # Deliberately NOT backfilled: a guessed recipe would silently rewrite
        # a user's plan into something they never asked for. recipe IS NULL
        # marks a legacy plan, which reflow refuses to touch.
        "ALTER TABLE plans ADD COLUMN recipe TEXT",
        "ALTER TABLE plans ADD COLUMN active INTEGER NOT NULL DEFAULT 0",
        # Provenance: 'generated' rows are the ones the recipe owns and may
        # rewrite. Legacy rows stay NULL and are never reflowed.
        "ALTER TABLE plan_workouts ADD COLUMN origin TEXT",
    ],
    20: [
        # New table race_dates is created by _SCHEMA after migrating.
    ],
    21: [
        # New table rider_profile is created by _SCHEMA after migrating.
        # Deliberately not backfilled: an absent row means "not computed yet",
        # which prescribes the population constants - the same thing the app
        # did before profiles existed - and the next maintenance sweep fills
        # it in. Guessing a profile at migration time would be both slow (it
        # decompresses months of streams per user) and wrong for any user
        # whose data has since changed.
    ],
    22: [
        # The unattended nightly reflow now leaves a note behind when it changed
        # a rider's upcoming workouts. NULL means "nothing to tell them", which
        # is the correct state for every plan that existed before this column.
        "ALTER TABLE plans ADD COLUMN reflow_notice TEXT",
    ],
    23: [
        # New table power_sample_corrections is created by _SCHEMA after
        # migrating. Activity stream BLOBs remain immutable.
    ],
    24: [
        "ALTER TABLE user_settings ADD COLUMN timezone TEXT",
    ],
    25: [
        # Per-user bearer token for the read-only /calendar.ics feed. Only the
        # sha256 hex digest is stored - a phone calendar client sends the
        # plaintext in a URL, so the database must not be a second copy of it
        # (same reasoning as password_hash). NULL means "no feed link yet".
        # The UNIQUE constraint cannot ride on ALTER TABLE ADD COLUMN in
        # SQLite; _SCHEMA creates idx_users_calendar_token_hash right after
        # this runs, and a UNIQUE INDEX permits many NULLs, which is what we
        # want for the users who never generate a link.
        "ALTER TABLE users ADD COLUMN calendar_token_hash TEXT",
    ],
    26: [
        # The FTP a plan workout's fractions were generated against, so a
        # completion match can sanity-check the wattage it fitted - standalone
        # exports have carried this since they existed, plan rows never did,
        # which left plan completions (the primary evidence for RPE -> FTP
        # feedback) on the loose absolute 50-600W fallback.
        # Deliberately NOT backfilled: today's FTP is not the FTP a row from
        # six months ago was built at, and guessing one would retro-reject
        # completions that already matched. NULL keeps the old fallback.
        "ALTER TABLE plan_workouts ADD COLUMN export_ftp REAL",
    ],
    27: [
        # New table ftp_suggestions is created by _SCHEMA after migrating. It
        # holds what the RPE evidence implies for a rider who has set a manual
        # FTP - the one case where the feedback loop must never write the
        # training FTP itself. Nothing to backfill: the evidence that would
        # have produced past suggestions was never consumed, so the next
        # rating (or the next scan) computes one from it.
    ],
    28: [
        # The column default must match the fresh _SCHEMA (0 = onboarding not
        # done), because SQLite cannot ALTER a default later: whatever this
        # ALTER bakes into the users DDL is what a future column-omitting
        # INSERT would get on every upgraded install. Legacy semantics are
        # carried by the backfill below, not by the default - existing
        # accounts have already lived through the first-hour setup.
        "ALTER TABLE users ADD COLUMN onboarding_complete INTEGER NOT NULL DEFAULT 0",
        "UPDATE users SET onboarding_complete = 1",
    ],
    29: [
        # New table connector_devices is created by _SCHEMA after migrating.
        # Nothing to backfill: no device has been paired before this version
        # exists, and an empty table is exactly the right starting state for
        # every install that upgrades into it.
    ],
    30: [
        # OOTO recovery keeps the original generated row for auditability and
        # records any replacement/modified row without letting nightly reflow
        # claim it as ordinary generated content.
        "ALTER TABLE plan_workouts ADD COLUMN adjustment_id INTEGER",
        "ALTER TABLE plan_workouts ADD COLUMN adjustment_state TEXT",
        "ALTER TABLE plan_workouts ADD COLUMN adjustment_source_id INTEGER",
    ],
    31: [
        # New table curve_cache is created by _SCHEMA after migrating.
    ],
    32: [
        # What the prescription was immediately before adapt.py rewrote it, so
        # the calendar can show "old workout -> new workout" on an adapted day.
        # Nothing to backfill: adaptation overwrote the row in place, so rows
        # adapted before this version have no recoverable previous content and
        # stay NULL forever (consumers read that as "we don't know what it
        # was", not as "it was nothing").
        "ALTER TABLE plan_workouts ADD COLUMN prev_name TEXT",
        "ALTER TABLE plan_workouts ADD COLUMN prev_type TEXT",
        "ALTER TABLE plan_workouts ADD COLUMN prev_duration_s INTEGER",
        "ALTER TABLE plan_workouts ADD COLUMN prev_tss REAL",
    ],
    33: [
        # New table weight_history (created by the callables, which also seed
        # it - see _backfill_weight_history for why the DDL cannot wait for
        # _SCHEMA). Order matters: the rider's typed scalar is filed as a
        # manual weigh-in first so it wins the upgrade day, then the historical
        # race weights fill the dates it does not cover.
        _promote_weight_scalar,
        _backfill_weight_history,
    ],
    34: [
        "ALTER TABLE user_settings ADD COLUMN history_start_date TEXT",
        # New cloud publication ledger and pending-batch tables are created by
        # _SCHEMA after migrating. They contain no local source data to
        # backfill; an empty ledger means the first opt-in push is a full one.
    ],
    35: [
        # New per-user cloud sync state is created by _SCHEMA after migrating.
        # It contains no credentials or source data to backfill.
    ],
    36: [_backfill_plan_completion_dates],
    37: [_migrate_cloud_sync_endpoints],
    38: [
        # Remember which cloud edits have already affected local RPE/FTP state.
        # The edit id is scoped to the local rider because cloud queues are
        # scoped to the writer installation, while one local DB can hold more
        # than one rider.
        "CREATE TABLE IF NOT EXISTS cloud_applied_rpe_edits ("
        "user_id INTEGER NOT NULL, edit_id TEXT NOT NULL, applied_at TEXT NOT NULL, "
        "status TEXT NOT NULL CHECK (status IN ('applied','conflict','rejected')), "
        "feedback_pending INTEGER NOT NULL DEFAULT 0 CHECK (feedback_pending IN (0, 1)), "
        "PRIMARY KEY(user_id, edit_id), "
        "FOREIGN KEY(user_id) REFERENCES users(id))",
    ],
    39: [
        # Weekly FTP re-estimation (#539). Suggestions now say where they came
        # from - existing rows were all filed by RPE feedback - and the new
        # ftp_checks table (created by _SCHEMA after migrating) records every
        # weekly check, with each signal's estimate and the RPE feedback's own
        # proposal, and every FTP change that resets its clock. Nothing to
        # backfill: no check has ever run.
        "ALTER TABLE ftp_suggestions ADD COLUMN source TEXT NOT NULL DEFAULT 'rpe'",
    ],
    40: [
        # A database that ran the first cut of v40 (7fde46d) has ftp_checks
        # without rpe_feedback, and every weekly check's INSERT fails on it.
        # From v39 the table does not exist yet ("no such table": skipped, and
        # _SCHEMA creates it whole); where the column already exists the
        # runner skips the "duplicate column" too.
        "ALTER TABLE ftp_checks ADD COLUMN rpe_feedback TEXT",
    ],
    41: [
        # Setup no longer offers "use the estimate from past rides" as an FTP
        # of its own (#540 revision 5). A rider who chose it before keeps it,
        # and is asked once to confirm it as their own FTP; this records when
        # they answered, so the prompt never comes back. NULL for everyone.
        "ALTER TABLE users ADD COLUMN ftp_confirm_answered TEXT",
        # Every FTP setter now writes the override and its history row in one
        # transaction (``set_rider_ftp``). An override saved before that may
        # have no row behind it, and imports were then scored against old
        # history while every screen showed the override. Give each such
        # override its manual row, dated today.
        lambda conn: _backfill_override_rows(conn),
    ],
    # Its own version, not part of 39, so that a database that already ran an
    # earlier revision of #540 is corrected too.
    42: [_retire_rpe_suggestions],
}


def _backfill_override_rows(conn: sqlite3.Connection) -> None:
    """A manual ``ftp_history`` row for each override that has none.

    "Has none" means the newest row (whatever ``history_start_date`` says) is
    not the override's value. Only an override inside the human range is
    backfilled - one outside it is not a training FTP (``_asserted_override``).
    Dated today (UTC): when the override was set was never recorded, and rides
    before today keep the history they were scored against. A row already on
    today's date is left alone, not replaced.
    """
    from .metrics.power import FTP_ASSERTION_MAX_WATTS, FTP_ASSERTION_MIN_WATTS

    today = utc_now().date().isoformat()
    rows = conn.execute(
        "SELECT s.user_id, s.ftp, "
        "  (SELECT h.ftp_watts FROM ftp_history h WHERE h.user_id = s.user_id "
        "   ORDER BY h.date DESC LIMIT 1) AS latest "
        "FROM user_settings s WHERE s.ftp IS NOT NULL"
    ).fetchall()
    for user_id, ftp, latest in rows:
        try:
            value = float(ftp)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(value)
                and FTP_ASSERTION_MIN_WATTS <= value <= FTP_ASSERTION_MAX_WATTS):
            continue
        try:
            if latest is not None and abs(float(latest) - value) < 0.05:
                continue
        except (TypeError, ValueError):
            pass
        # Never replace a row: one already dated today (a ramp test accepted
        # on migration day, say) is a real record, and the override still
        # outranks it in ``training_ftp``, so the training FTP is unchanged.
        conn.execute(
            "INSERT OR IGNORE INTO ftp_history (user_id, date, ftp_watts, source) "
            "VALUES (?, ?, ?, 'manual')",
            (user_id, today, value),
        )

_DROP = """
DROP TABLE IF EXISTS cloud_publication_state;
DROP TABLE IF EXISTS cloud_publication_pending;
DROP TABLE IF EXISTS cloud_publication_ledger;
DROP TABLE IF EXISTS cloud_applied_rpe_edits;
DROP TABLE IF EXISTS cloud_sync_state;
DROP TABLE IF EXISTS weight_history;
DROP TABLE IF EXISTS connector_devices;
DROP TABLE IF EXISTS curve_cache;
DROP TABLE IF EXISTS ftp_checks;
DROP TABLE IF EXISTS ftp_suggestions;
DROP TABLE IF EXISTS ooto_adjustments;
DROP TABLE IF EXISTS power_sample_corrections;
DROP TABLE IF EXISTS ftp_feedback_batches;
DROP TABLE IF EXISTS standalone_workouts;
DROP TABLE IF EXISTS scanned_files;
DROP TABLE IF EXISTS ooto_ranges;
DROP TABLE IF EXISTS rider_profile;
DROP TABLE IF EXISTS race_dates;
DROP TABLE IF EXISTS race_sync;
DROP TABLE IF EXISTS race_results;
DROP TABLE IF EXISTS plan_workouts;
DROP TABLE IF EXISTS plans;
DROP TABLE IF EXISTS activities;
DROP TABLE IF EXISTS ftp_history;
DROP TABLE IF EXISTS user_settings;
DROP TABLE IF EXISTS users;
"""

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    created       TEXT NOT NULL,
    -- sha256 hex of the /calendar.ics feed token; never the token itself.
    calendar_token_hash TEXT,
    onboarding_complete INTEGER NOT NULL DEFAULT 0,
    -- When the rider answered the one-time "confirm your estimated FTP"
    -- prompt (confirmed or dismissed); NULL until then. See db v42.
    ftp_confirm_answered TEXT
);
-- UNIQUE, but as an index so the many NULLs (users without a feed link) are
-- allowed: SQLite only treats NULLs as distinct inside a unique index.
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_calendar_token_hash
    ON users(calendar_token_hash);

CREATE TABLE IF NOT EXISTS user_settings (
    user_id            INTEGER PRIMARY KEY,
    ftp                REAL,
    zwift_id           TEXT,
    activities_dir     TEXT,
    workouts_dir       TEXT,
    zwift_email        TEXT,
    zwift_password_enc TEXT,
    weight_kg          REAL,
    hr_max             INTEGER,
    timezone           TEXT,
    history_start_date TEXT,
    FOREIGN KEY(user_id) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS activities (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    dedup_hash  TEXT NOT NULL,
    filename    TEXT,
    start_time  TEXT,
    duration_s  INTEGER,
    distance_m  REAL,
    avg_power   REAL,
    avg_hr      REAL,
    np          REAL,
    if_         REAL,
    tss         REAL,
    rpe         INTEGER,
    duplicate_of INTEGER,
    streams     BLOB,
    UNIQUE(user_id, dedup_hash),
    FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_activities_user_start
    ON activities(user_id, start_time);
CREATE INDEX IF NOT EXISTS idx_activities_duplicate_of
    ON activities(user_id, duplicate_of);

CREATE TABLE IF NOT EXISTS curve_cache (
    user_id INTEGER PRIMARY KEY,
    mmp_json TEXT NOT NULL,
    dirty    INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY(user_id) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS power_sample_corrections (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    activity_id INTEGER NOT NULL,
    start_index INTEGER NOT NULL,
    end_index   INTEGER NOT NULL,
    ftp_basis   REAL NOT NULL,
    original_avg_power REAL,
    original_np        REAL,
    original_if        REAL,
    original_tss       REAL,
    reason      TEXT,
    created     TEXT NOT NULL,
    undone_at   TEXT,
    CHECK(start_index >= 0),
    CHECK(end_index >= start_index),
    CHECK(end_index - start_index + 1 <= 3600),
    CHECK(ftp_basis > 0),
    FOREIGN KEY(user_id) REFERENCES users(id),
    FOREIGN KEY(activity_id) REFERENCES activities(id)
);
CREATE INDEX IF NOT EXISTS idx_power_corrections_active
    ON power_sample_corrections(user_id, activity_id, undone_at);
CREATE TRIGGER IF NOT EXISTS trg_power_correction_owner_insert
BEFORE INSERT ON power_sample_corrections
WHEN NOT EXISTS (
    SELECT 1 FROM activities
    WHERE id = NEW.activity_id AND user_id = NEW.user_id
)
BEGIN
    SELECT RAISE(ABORT, 'power correction activity ownership mismatch');
END;
CREATE TRIGGER IF NOT EXISTS trg_power_correction_owner_update
BEFORE UPDATE OF user_id, activity_id ON power_sample_corrections
WHEN NOT EXISTS (
    SELECT 1 FROM activities
    WHERE id = NEW.activity_id AND user_id = NEW.user_id
)
BEGIN
    SELECT RAISE(ABORT, 'power correction activity ownership mismatch');
END;

CREATE TABLE IF NOT EXISTS ftp_history (
    user_id    INTEGER NOT NULL,
    date       TEXT NOT NULL,
    ftp_watts  REAL NOT NULL,
    source     TEXT NOT NULL DEFAULT 'estimated',
    PRIMARY KEY(user_id, date),
    FOREIGN KEY(user_id) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS plans (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    name       TEXT NOT NULL,
    start_date TEXT NOT NULL,
    weeks      INTEGER NOT NULL,
    created    TEXT NOT NULL,
    model      TEXT,
    recipe     TEXT,
    active     INTEGER NOT NULL DEFAULT 0,
    -- Pending "the nightly sweep changed your plan" notice (JSON), cleared
    -- when the rider dismisses it. See set_plan_reflow_notice.
    reflow_notice TEXT,
    FOREIGN KEY(user_id) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS plan_workouts (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id           INTEGER NOT NULL,
    user_id           INTEGER NOT NULL,
    date              TEXT NOT NULL,
    name              TEXT NOT NULL,
    type              TEXT NOT NULL,
    duration_s        INTEGER NOT NULL,
    tss               REAL NOT NULL,
    zwo_or_segments   TEXT NOT NULL,
    completed_activity_id INTEGER,
    completed_date    TEXT,
    adapted           TEXT,
    adapted_at        TEXT,
    -- The prescription as it stood immediately before adaptation, snapshotted
    -- by update_plan_workout_content so the calendar can render "was X, now Y".
    -- NULL means never adapted, or adapted before this snapshot existed.
    prev_name         TEXT,
    prev_type         TEXT,
    prev_duration_s   INTEGER,
    prev_tss          REAL,
    rpe               INTEGER,
    variant           TEXT,
    compliance        REAL,
    effective_ftp     REAL,
    feedback_applied  INTEGER NOT NULL DEFAULT 0,
    feedback_batch_id INTEGER,
    origin            TEXT,
    export_ftp        REAL,
    adjustment_id     INTEGER,
    adjustment_state  TEXT,
    adjustment_source_id INTEGER,
    FOREIGN KEY(plan_id) REFERENCES plans(id),
    FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_plan_workouts_user_date
    ON plan_workouts(user_id, date);

CREATE TABLE IF NOT EXISTS standalone_workouts (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id               INTEGER NOT NULL,
    export_key            TEXT NOT NULL,
    scheduled_date        TEXT NOT NULL,
    name                  TEXT NOT NULL,
    type                  TEXT NOT NULL,
    duration_s            INTEGER NOT NULL,
    tss                   REAL NOT NULL,
    zwo                   TEXT NOT NULL,
    export_ftp            REAL NOT NULL,
    completed_activity_id INTEGER,
    completed_date        TEXT,
    rpe                   INTEGER,
    compliance            REAL,
    effective_ftp         REAL,
    feedback_applied      INTEGER NOT NULL DEFAULT 0,
    feedback_batch_id     INTEGER,
    created               TEXT NOT NULL,
    UNIQUE(user_id, export_key),
    FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_standalone_user_date
    ON standalone_workouts(user_id, scheduled_date);

CREATE TABLE IF NOT EXISTS ftp_feedback_batches (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    ftp_date   TEXT NOT NULL,
    delta      REAL NOT NULL,
    applied    INTEGER NOT NULL DEFAULT 1,
    created    TEXT NOT NULL,
    FOREIGN KEY(user_id) REFERENCES users(id)
);

-- What the RPE evidence implies for a rider whose training FTP is a manual
-- value. Nothing here changes any FTP on its own: the row is a proposal the
-- rider accepts (which writes their manual override) or dismisses. batch_id
-- ties it to the ftp_feedback_batch that consumed the evidence, so correcting
-- a rating retracts the suggestion along with its evidence.
CREATE TABLE IF NOT EXISTS ftp_suggestions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER NOT NULL,
    batch_id      INTEGER,
    current_ftp   REAL NOT NULL,
    suggested_ftp REAL NOT NULL,
    workouts      INTEGER NOT NULL,
    evidence      TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'pending',
    created       TEXT NOT NULL,
    resolved      TEXT,
    -- 'weekly' (the weekly test-free re-estimation, see ftp_checks) or 'rpe'
    -- (the retired RPE feedback: history only, never shown or accepted).
    source        TEXT NOT NULL DEFAULT 'rpe',
    FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_ftp_suggestions_user_status
    ON ftp_suggestions(user_id, status);

-- Every weekly FTP re-estimation (kind='check'), and every change to the
-- training FTP by any other path (kind='reset': manual entry, accepted
-- suggestion, ramp test, passive estimate, RPE feedback batch), which restarts
-- the weekly clock. A check whose direction is up or down also files a pending
-- ftp_suggestions row (suggestion_id) - "wattracker's suggestion", the only
-- one there is; an unchanged check files none but is still shown until
-- dismissed. signals holds every signal's own estimate (cadence included,
-- though it is weighted 0) and rpe_feedback what the per-workout RPE feedback
-- would have proposed on its own, so later ramp tests can score the two.
CREATE TABLE IF NOT EXISTS ftp_checks (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id        INTEGER NOT NULL,
    checked        TEXT NOT NULL,
    kind           TEXT NOT NULL CHECK (kind IN ('check','reset')),
    current_ftp    REAL NOT NULL,
    estimate_ftp   REAL,
    proposed_ftp   REAL NOT NULL,
    direction      TEXT NOT NULL CHECK (direction IN ('up','down','unchanged','set')),
    confidence     REAL NOT NULL DEFAULT 0,
    low_confidence INTEGER NOT NULL DEFAULT 0,
    reasons        TEXT NOT NULL DEFAULT '[]',
    signals        TEXT NOT NULL DEFAULT '[]',
    source         TEXT,
    suggestion_id  INTEGER,
    dismissed      INTEGER NOT NULL DEFAULT 0,
    rpe_feedback   TEXT,
    FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_ftp_checks_user
    ON ftp_checks(user_id, id);

CREATE TABLE IF NOT EXISTS race_results (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL,
    source       TEXT NOT NULL,
    event_date   TEXT NOT NULL,
    event_title  TEXT NOT NULL,
    position     TEXT,
    category     TEXT,
    activity_id  INTEGER,
    duration_s   INTEGER,
    avg_power    REAL,
    avg_hr       REAL,
    max_hr       REAL,
    weight_kg    REAL,
    np           REAL,
    if_          REAL,
    power_json   TEXT,
    source_type  TEXT,
    distance_km  REAL,
    zp_event_id  TEXT,
    fetched_at   TEXT NOT NULL,
    UNIQUE(user_id, source, event_date, event_title),
    FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_race_results_user_date
    ON race_results(user_id, event_date);

CREATE TABLE IF NOT EXISTS race_sync (
    user_id      INTEGER PRIMARY KEY,
    rider_id     TEXT,
    last_refresh TEXT,
    source       TEXT,
    error        TEXT,
    bests_json   TEXT,
    auth_failed  INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY(user_id) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS ooto_ranges (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    start_date TEXT NOT NULL,
    end_date   TEXT NOT NULL,
    note       TEXT,
    created    TEXT NOT NULL,
    FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_ooto_user
    ON ooto_ranges(user_id, start_date);

-- A proposal is created when OOTO affects an active plan. It is deliberately
-- separate from the OOTO range: adding OOTO is immediate, while changing the
-- training plan requires an explicit rider confirmation.
CREATE TABLE IF NOT EXISTS ooto_adjustments (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id        INTEGER NOT NULL,
    plan_id        INTEGER NOT NULL,
    ooto_id        INTEGER NOT NULL,
    start_date     TEXT NOT NULL,
    end_date       TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'pending',
    proposal_json  TEXT NOT NULL,
    selected_option TEXT,
    created        TEXT NOT NULL,
    resolved       TEXT,
    FOREIGN KEY(user_id) REFERENCES users(id),
    FOREIGN KEY(plan_id) REFERENCES plans(id),
    FOREIGN KEY(ooto_id) REFERENCES ooto_ranges(id)
);
CREATE INDEX IF NOT EXISTS idx_ooto_adjustments_user_status
    ON ooto_adjustments(user_id, status, created);

-- Races the rider INTENDS to do: future events the plan bends around (taper,
-- post-race recovery, no workout on the day itself). Deliberately NOT the same
-- table as race_results above, which caches PAST results fetched from
-- ZwiftPower. Future intent and historical fact have different lifecycles,
-- different owners and different columns - do not merge them.
CREATE TABLE IF NOT EXISTS race_dates (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL,
    date         TEXT NOT NULL,
    priority     TEXT NOT NULL,      -- 'A' important | 'B' casual
    name         TEXT,
    duration_min INTEGER,            -- expected race duration; drives post-race recovery
    created      TEXT NOT NULL,
    FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_race_dates_user
    ON race_dates(user_id, date);

-- The rider's MEASURED capacities (metrics/rider.py), stored rather than
-- recomputed on read. Deriving them decompresses ~90 days of power streams and
-- a year of heart-rate streams, so they cannot be computed per request; but
-- they also cannot be memoized in process, because their inputs include
-- wall-clock time (FTP decays with detraining, and HRmax detection has a
-- rolling lookback), so any in-memory cache key has a staleness class nobody
-- thought of. A stored snapshot makes staleness bounded and INSPECTABLE:
-- computed_at says exactly how old the prescription's basis is, a missing row
-- says "not computed yet" instead of being silently wrong, and the write side
-- is the daily sweep and activity import - the two places that already know
-- the rider's data changed.
CREATE TABLE IF NOT EXISTS rider_profile (
    user_id          INTEGER PRIMARY KEY,
    computed_at      TEXT NOT NULL,
    ftp              REAL,
    weight_kg        REAL,
    hr_max           REAL,
    hr_max_source    TEXT,
    n_hr_activities  INTEGER NOT NULL DEFAULT 0,
    cp               REAL,
    wprime           REAL,
    wprime_j_per_kg  REAL,
    cp_w_per_kg      REAL,
    peak_5s          REAL,
    peak_60s         REAL,
    peak_300s        REAL,
    sprint_ratio     REAL,
    vo2_ratio        REAL,
    FOREIGN KEY(user_id) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS scanned_files (
    user_id    INTEGER NOT NULL,
    path       TEXT NOT NULL,
    mtime      REAL,
    size       INTEGER,
    UNIQUE(user_id, path),
    FOREIGN KEY(user_id) REFERENCES users(id)
);

-- Machines paired to run a wattracker connector for this user: the Zwift box
-- reaches the server with one of these bearer tokens instead of a session
-- cookie. Only the sha256 hex digest is stored, for the same reason as
-- password_hash and calendar_token_hash - the client keeps the plaintext on
-- disk, so the database must not be a second copy of it.
--
-- One row per machine rather than one per user, so a token can be revoked
-- without disturbing the others and 'which machine last synced' is answerable.
-- UNIQUE on token_hash is a plain column constraint here (not a partial index
-- like the calendar one) because the column is NOT NULL: a device row without
-- a token would be unusable.
CREATE TABLE IF NOT EXISTS connector_devices (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    label      TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created    TEXT NOT NULL,
    last_seen  TEXT,
    FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_connector_devices_user
    ON connector_devices(user_id);
{_WEIGHT_HISTORY_DDL}

-- The desktop's durable acknowledgement of what the cloud has received. The
-- key is deliberately the cloud object coordinate, not a local row id alone:
-- derived objects and tombstones have no activity row behind them.
CREATE TABLE IF NOT EXISTS cloud_publication_ledger (
    user_id            INTEGER NOT NULL,
    kind               TEXT NOT NULL,
    object_id          TEXT NOT NULL,
    published_revision INTEGER NOT NULL,
    content_digest     TEXT NOT NULL,
    deleted            INTEGER NOT NULL DEFAULT 0,
    published_at       TEXT NOT NULL,
    PRIMARY KEY (user_id, kind, object_id),
    FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_cloud_publication_ledger_user
    ON cloud_publication_ledger(user_id, kind, object_id);

-- The edit id survives restarts so a lost acknowledgement cannot make a
-- redelivered rating reverse later desktop work or apply FTP feedback twice.
CREATE TABLE IF NOT EXISTS cloud_applied_rpe_edits (
    user_id          INTEGER NOT NULL,
    edit_id          TEXT NOT NULL,
    applied_at       TEXT NOT NULL,
    status           TEXT NOT NULL CHECK (status IN ('applied', 'conflict', 'rejected')),
    feedback_pending INTEGER NOT NULL DEFAULT 0 CHECK (feedback_pending IN (0, 1)),
    PRIMARY KEY (user_id, edit_id),
    FOREIGN KEY(user_id) REFERENCES users(id)
);

-- A prepared batch remains resumable until its server response is known to
-- have been accepted locally. Keeping the exact payload makes a retry safe
-- even if the source database changed while the network was unavailable.
CREATE TABLE IF NOT EXISTS cloud_publication_pending (
    user_id       INTEGER NOT NULL,
    batch_id      TEXT NOT NULL,
    revision      INTEGER NOT NULL,
    options_digest TEXT NOT NULL,
    objects_json  TEXT NOT NULL,
    created       TEXT NOT NULL,
    PRIMARY KEY (user_id, batch_id),
    FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_cloud_publication_pending_user
    ON cloud_publication_pending(user_id, revision);

-- Batch revisions are monotonic for the server scope, including after the
-- local object ledger is deliberately cleared for a republish.
CREATE TABLE IF NOT EXISTS cloud_publication_state (
    user_id       INTEGER PRIMARY KEY,
    last_revision INTEGER NOT NULL,
    FOREIGN KEY(user_id) REFERENCES users(id)
);

-- Durable control-plane state for opt-in desktop cloud sync.  This table
-- intentionally contains no invitation, signing key, subscription key, or
-- other credential material; those values belong exclusively in the OS
-- keyring-backed CloudCredentialStore.
CREATE TABLE IF NOT EXISTS cloud_sync_state (
    user_id          INTEGER PRIMARY KEY,
    enabled          INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    read_endpoint    TEXT,
    sync_endpoint    TEXT,
    last_success_at  REAL,
    retry_count      INTEGER NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
    next_retry_at    REAL,
    last_error       TEXT,
    FOREIGN KEY(user_id) REFERENCES users(id)
);
"""


def read_only_uri(path: str) -> str:
    """The `file:...?mode=ro` URI for ``path``, safe for odd characters."""
    return "file:" + urllib.parse.quote(os.path.abspath(path), safe="/") + "?mode=ro"


def connect(
    path: Optional[str] = None, *, read_only: bool = False, durable: bool = False,
) -> sqlite3.Connection:
    """Open the database.

    ``durable`` commits survive a power loss once ``commit()`` returns. Use it
    when something outside the database is changed on the strength of the write.
    """
    target = path or db_path()
    if read_only:
        conn = sqlite3.connect(read_only_uri(target), uri=True, timeout=10)
    else:
        conn = sqlite3.connect(target, timeout=10)
    conn.row_factory = sqlite3.Row
    # WAL lets the background scan thread's writes proceed without blocking
    # concurrent reads (dashboard/pipeline) on the same DB file. journal_mode is
    # persisted in the DB header, but set it on every writable connect so fresh
    # temp/test DBs get it too. A read-only caller deliberately skips the PRAGMAs
    # that would modify the file - the offline repair's dry run must leave the
    # database byte-identical. busy_timeout backs the connect timeout for
    # in-flight locks; synchronous=NORMAL is the recommended durability pairing
    # with WAL.
    conn.execute("PRAGMA busy_timeout=10000")
    if not read_only:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        # A checkpoint by any connection may retire the log that made a durable
        # commit safe, so it has to reach the disk too. macOS only: elsewhere
        # an ordinary sync already does, and both PRAGMAs change nothing.
        conn.execute("PRAGMA checkpoint_fullfsync=ON")
        if durable:
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA fullfsync=ON")
    return conn


def _can_migrate(version: int) -> bool:
    """True when an unbroken migration chain leads from `version` to current."""
    v = version
    while v < SCHEMA_VERSION:
        if v not in _MIGRATIONS:
            return False
        v += 1
    return v == SCHEMA_VERSION


def init_db(path: Optional[str] = None) -> None:
    """Create/upgrade the schema.

    - Current version: idempotent CREATE IF NOT EXISTS.
    - Older version with a migration chain: upgraded in place (data preserved).
    - NEWER version than this code: refuse loudly. A long-lived server process
      still holding old code in memory has twice re-run init_db against a
      freshly-migrated live DB and wiped tables via the drop/recreate branch
      (v10 incident, and the 2026-07-18 users/plans wipe) - stale code must
      crash, never "fix" a database from the future.
    - Anything else (fresh db, unmigratable older version): clean drop/recreate.
    """
    # Resolved ONCE. db_path() reads WATTRACKER_DB every time it is called, so
    # re-resolving it per use lets a caller connect to one database, back up a
    # second and lock down a third if the environment moves underneath the
    # call - which is exactly how a pre-migration backup ended up filed against
    # a database it was not taken from.
    resolved = path or db_path()
    conn = connect(resolved)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"database schema is v{version} but this code only knows "
                f"v{SCHEMA_VERSION} - refusing to touch it. You are running "
                "outdated code (often a stale long-lived server process); "
                "stop it and start the current version."
            )
        if version == SCHEMA_VERSION:
            conn.executescript(_SCHEMA)  # idempotent CREATE IF NOT EXISTS
        elif 0 < version < SCHEMA_VERSION and _can_migrate(version):
            # Back up the live data BEFORE mutating it. A migration that goes
            # wrong (or stale code that mis-migrates) has twice wiped the live
            # DB; a pre-migration snapshot is the recovery anchor. If the backup
            # cannot be written, abort - never migrate an unbacked database.
            from . import backup as _backup

            _backup.create_backup("pre-migration", src_path=resolved)
            for v in range(version, SCHEMA_VERSION):
                for stmt in _MIGRATIONS[v]:
                    try:
                        if callable(stmt):
                            stmt(conn)
                        else:
                            conn.execute(stmt)
                    except sqlite3.OperationalError as e:
                        # A later migration may target a table or column the
                        # older database never had (_SCHEMA below creates it in
                        # its final shape) or a column that already exists.
                        msg = str(e).lower()
                        if ("no such table" in msg or "duplicate column" in msg
                                or "no such column" in msg):
                            continue
                        raise
            conn.executescript(_SCHEMA)  # new tables/indexes, if any
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        else:
            conn.executescript(_DROP)
            conn.executescript(_SCHEMA)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()
    finally:
        conn.close()
    # Lock down the DB file (and any WAL/SHM sidecars) after it exists.
    _restrict_db_files(resolved)


# ----------------------------------------------------------------- users
def create_user(username: str, password_hash: str, path: Optional[str] = None) -> Optional[int]:
    """Create a user. Returns the new id, or None if the username is taken.

    onboarding_complete is always named explicitly. Databases upgraded before
    migration 28 was corrected still carry DEFAULT 1 in their users DDL (SQLite
    cannot ALTER a default), so an INSERT that omits the column would create a
    pre-onboarded account there. Every INSERT INTO users must supply it -
    test_onboarding.py enforces that against the source.
    """
    conn = connect(path)
    try:
        cur = conn.execute(
            "INSERT INTO users (username, password_hash, created, onboarding_complete) "
            "VALUES (?, ?, ?, 0)",
            (username, password_hash, utc_now().isoformat()),
        )
        if cur.rowcount:
            try:
                conn.execute(
                    "INSERT INTO curve_cache (user_id, mmp_json, dirty) VALUES (?, '{}', 0)",
                    (cur.lastrowid,),
                )
            except sqlite3.OperationalError as exc:
                # A direct create_user call can target a pre-initialization
                # legacy database. init_db creates the cache table on startup.
                if "no such table: curve_cache" not in str(exc):
                    raise
        conn.commit()
        return cur.lastrowid
    except sqlite3.IntegrityError:
        return None
    finally:
        conn.close()


def onboarding_complete(user_id: int, path: Optional[str] = None) -> bool:
    """Return whether this account has finished first-hour onboarding."""
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT onboarding_complete FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        return bool(row and row["onboarding_complete"])
    finally:
        conn.close()


def complete_onboarding(user_id: int, path: Optional[str] = None) -> bool:
    """Mark an existing account's onboarding as complete."""
    conn = connect(path)
    try:
        cur = conn.execute(
            "UPDATE users SET onboarding_complete = 1 WHERE id = ?", (user_id,)
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def ftp_confirm_answered(user_id: int, path: Optional[str] = None) -> bool:
    """Whether the rider has answered the one-time FTP confirmation prompt."""
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT ftp_confirm_answered FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        return bool(row and row["ftp_confirm_answered"])
    finally:
        conn.close()


def answer_ftp_confirm(user_id: int, path: Optional[str] = None) -> bool:
    """Record that the rider answered the FTP confirmation prompt (once)."""
    conn = connect(path)
    try:
        cur = conn.execute(
            "UPDATE users SET ftp_confirm_answered = ? "
            "WHERE id = ? AND ftp_confirm_answered IS NULL",
            (utc_now().isoformat(), user_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def get_user_by_username(username: str, path: Optional[str] = None) -> Optional[dict]:
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT id, username, password_hash, created FROM users WHERE username = ?",
            (username,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def set_password_hash(
    username: str, password_hash: str, path: Optional[str] = None
) -> bool:
    """Overwrite a user's stored password hash. Returns False if no such user."""
    conn = connect(path)
    try:
        cur = conn.execute(
            "UPDATE users SET password_hash = ? WHERE username = ?",
            (password_hash, username),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def list_usernames(path: Optional[str] = None) -> List[str]:
    """All usernames, alphabetically. No hashes or other columns exposed."""
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT username FROM users ORDER BY username ASC"
        ).fetchall()
        return [r["username"] for r in rows]
    finally:
        conn.close()


def get_user_by_id(user_id: int, path: Optional[str] = None) -> Optional[dict]:
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT id, username, created FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_cloud_sync_state(
    user_id: int, path: Optional[str] = None,
) -> dict:
    """Return non-secret durable cloud control state for one local user."""
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id < 1:
        raise ValueError("user_id must be positive")
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT enabled, read_endpoint, sync_endpoint, last_success_at, retry_count, "
            "next_retry_at, last_error FROM cloud_sync_state WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if row is None:
            return {
                "enabled": False,
                "read_endpoint": None,
                "sync_endpoint": None,
                "last_success_at": None,
                "retry_count": 0,
                "next_retry_at": None,
                "last_error": None,
            }
        read_endpoint = row["read_endpoint"]
        return {
            "enabled": bool(row["enabled"]),
            "read_endpoint": read_endpoint,
            "sync_endpoint": row["sync_endpoint"],
            "last_success_at": row["last_success_at"],
            "retry_count": int(row["retry_count"]),
            "next_retry_at": row["next_retry_at"],
            "last_error": row["last_error"],
        }
    finally:
        conn.close()


def save_cloud_sync_state(
    user_id: int, updates: dict, path: Optional[str] = None, *,
    durable: bool = False,
) -> dict:
    """Atomically update non-secret cloud control state for one local user."""
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id < 1:
        raise ValueError("user_id must be positive")
    if not isinstance(updates, dict):
        raise TypeError("updates must be a dict")
    updates = dict(updates)
    allowed = {
        "enabled", "read_endpoint", "sync_endpoint", "last_success_at", "retry_count",
        "next_retry_at", "last_error",
    }
    if not set(updates) <= allowed:
        raise ValueError("unknown cloud sync state field")
    conn = connect(path, durable=durable)
    try:
        # Every column is written back below, so take the write lock before
        # reading: otherwise a concurrent update to another field is undone.
        # An error leaves by closing the connection, which rolls back.
        conn.execute("BEGIN IMMEDIATE")
        exists = conn.execute(
            "SELECT 1 FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        if exists is None:
            raise ValueError("unknown user")
        row = conn.execute(
            "SELECT enabled, read_endpoint, sync_endpoint, last_success_at, retry_count, "
            "next_retry_at, last_error FROM cloud_sync_state WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        current = {
            "enabled": bool(row["enabled"]) if row else False,
            "read_endpoint": row["read_endpoint"] if row else None,
            "sync_endpoint": row["sync_endpoint"] if row else None,
            "last_success_at": row["last_success_at"] if row else None,
            "retry_count": int(row["retry_count"]) if row else 0,
            "next_retry_at": row["next_retry_at"] if row else None,
            "last_error": row["last_error"] if row else None,
        }
        current.update(updates)
        enabled = current["enabled"]
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        retry_count = current["retry_count"]
        if (
            isinstance(retry_count, bool)
            or not isinstance(retry_count, int)
            or retry_count < 0
        ):
            raise ValueError("retry_count must be a non-negative integer")
        for endpoint_name in ("read_endpoint", "sync_endpoint"):
            endpoint = current[endpoint_name]
            if endpoint is not None and not isinstance(endpoint, str):
                raise ValueError(f"{endpoint_name} must be text or null")
        last_error = current["last_error"]
        if last_error is not None and not isinstance(last_error, str):
            raise ValueError("last_error must be text or null")
        if last_error is not None and len(last_error) > 2048:
            raise ValueError("last_error is too long")
        for field_name in ("last_success_at", "next_retry_at"):
            value = current[field_name]
            if value is not None:
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(float(value))
                ):
                    raise ValueError(f"{field_name} must be a finite number or null")
        conn.execute(
            "INSERT INTO cloud_sync_state "
            "(user_id, enabled, read_endpoint, sync_endpoint, last_success_at, "
            "retry_count, next_retry_at, last_error) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET enabled=excluded.enabled, "
            "read_endpoint=excluded.read_endpoint, sync_endpoint=excluded.sync_endpoint, "
            "last_success_at=excluded.last_success_at, "
            "retry_count=excluded.retry_count, next_retry_at=excluded.next_retry_at, "
            "last_error=excluded.last_error",
            (
                user_id, int(enabled), current["read_endpoint"],
                current["sync_endpoint"], current["last_success_at"], retry_count,
                current["next_retry_at"], last_error,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return current


def restore_cloud_endpoints(
    user_id: int, read_endpoint: Optional[str], sync_endpoint: Optional[str],
    path: Optional[str] = None,
) -> bool:
    """Put back the endpoints an unfinished enrollment cleared, if still absent.

    One conditional statement, so endpoints that a completed enrollment stored
    in the meantime are never replaced by older ones.
    """
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id < 1:
        raise ValueError("user_id must be positive")
    conn = connect(path, durable=True)
    try:
        updated = conn.execute(
            "UPDATE cloud_sync_state SET read_endpoint = ?, sync_endpoint = ? "
            "WHERE user_id = ? AND read_endpoint IS NULL AND sync_endpoint IS NULL",
            (read_endpoint, sync_endpoint, user_id),
        ).rowcount
        conn.commit()
        return updated == 1
    finally:
        conn.close()


def enabled_cloud_sync_users(path: Optional[str] = None) -> list[dict]:
    """Return enabled users and their durable retry deadlines."""
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT user_id, next_retry_at FROM cloud_sync_state "
            "WHERE enabled = 1"
        ).fetchall()
        return [
            {
                "user_id": int(row["user_id"]),
                "next_retry_at": row["next_retry_at"],
            }
            for row in rows
        ]
    finally:
        conn.close()


# ------------------------------------------------- calendar feed token
# Only the sha256 hex digest of the token is ever stored or accepted here.
# Callers hash the plaintext (see calendarfeed.py); this layer never sees it.
def set_calendar_token_hash(
    user_id: int, token_hash: str, path: Optional[str] = None
) -> bool:
    """Store (or replace) a user's calendar-feed token hash.

    Replacing is the rotation primitive: one row per user, so writing a new
    hash makes the previous token unresolvable and therefore dead.
    Returns False if there is no such user.
    """
    if not token_hash:
        raise ValueError("calendar token hash must be non-empty")
    conn = connect(path)
    try:
        cur = conn.execute(
            "UPDATE users SET calendar_token_hash = ? WHERE id = ?",
            (token_hash, user_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def get_calendar_token_hash(
    user_id: int, path: Optional[str] = None
) -> Optional[str]:
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT calendar_token_hash FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        return row["calendar_token_hash"] if row else None
    finally:
        conn.close()


def user_by_calendar_token_hash(
    token_hash: str, path: Optional[str] = None
) -> Optional[dict]:
    """Resolve a user from a calendar token hash, or None.

    An empty/None hash returns None without querying, so a user row whose
    calendar_token_hash is NULL can never be matched by a missing token.
    The caller must still re-verify the returned hash in constant time.
    """
    if not token_hash:
        return None
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT id, username, calendar_token_hash FROM users "
            "WHERE calendar_token_hash IS NOT NULL AND calendar_token_hash = ?",
            (token_hash,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


# ------------------------------------------------------ connector devices
# As with calendar tokens, only the sha256 hex digest of a device token is ever
# stored or accepted here; callers hash the plaintext (see connectorauth.py).
def add_connector_device(
    user_id: int, label: str, token_hash: str, path: Optional[str] = None
) -> Optional[int]:
    """Register a paired machine. Returns the new row id, or None if unusable."""
    if not token_hash:
        raise ValueError("connector token hash must be non-empty")
    clean = (label or "").strip() or "Connector"
    conn = connect(path)
    try:
        cur = conn.execute(
            "INSERT INTO connector_devices (user_id, label, token_hash, created) "
            "VALUES (?, ?, ?, ?)",
            (user_id, clean, token_hash, utc_now().isoformat()),
        )
        conn.commit()
        return cur.lastrowid
    except sqlite3.IntegrityError:
        # Either no such user (FK) or - vanishingly unlikely - a token digest
        # collision. Either way the caller must not be told it succeeded.
        return None
    finally:
        conn.close()


def list_connector_devices(user_id: int, path: Optional[str] = None) -> List[dict]:
    """A user's paired machines, newest first. Never includes a token hash."""
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT id, label, created, last_seen FROM connector_devices "
            "WHERE user_id = ? ORDER BY id DESC",
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def user_for_connector_token_hash(
    token_hash: str, path: Optional[str] = None
) -> Optional[dict]:
    """Resolve the owning user and device from a token hash, or None.

    An empty hash returns None without querying. The caller must still
    re-verify the returned hash in constant time.
    """
    if not token_hash:
        return None
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT d.id AS device_id, d.label, d.token_hash, "
            "       u.id AS user_id, u.username "
            "FROM connector_devices d JOIN users u ON u.id = d.user_id "
            "WHERE d.token_hash = ?",
            (token_hash,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def delete_connector_device(
    user_id: int, device_id: int, path: Optional[str] = None
) -> bool:
    """Revoke one paired machine. Scoped by user_id so ids are not guessable."""
    conn = connect(path)
    try:
        cur = conn.execute(
            "DELETE FROM connector_devices WHERE id = ? AND user_id = ?",
            (device_id, user_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def touch_connector_device(device_id: int, path: Optional[str] = None) -> None:
    """Record that a device just authenticated. Best effort - never raises."""
    conn = connect(path)
    try:
        conn.execute(
            "UPDATE connector_devices SET last_seen = ? WHERE id = ?",
            (utc_now().isoformat(), device_id),
        )
        conn.commit()
    except sqlite3.Error:
        _log.debug("could not update connector last_seen", exc_info=True)
    finally:
        conn.close()


# -------------------------------------------------------------- settings
_SETTING_KEYS = ("ftp", "zwift_id", "activities_dir", "workouts_dir",
                 "zwift_email", "weight_kg", "hr_max", "timezone",
                 "history_start_date")


def get_user_settings(user_id: int, path: Optional[str] = None) -> dict:
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT ftp, zwift_id, activities_dir, workouts_dir, zwift_email, "
            "weight_kg, hr_max, timezone, history_start_date FROM user_settings WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if not row:
            return {k: None for k in _SETTING_KEYS}
        return {k: row[k] for k in _SETTING_KEYS}
    finally:
        conn.close()


def _numeric_ftp(value) -> Optional[float]:
    """``value`` as a finite float, or None if it is not a usable number."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def save_user_settings(user_id: int, updates: dict, path: Optional[str] = None) -> dict:
    """Merge non-empty updates into a user's settings row (upsert).

    Only the columns in ``updates`` that pass validation are written. Returns
    the merged settings.

    Three keys are filtered here rather than at each caller, because this is the
    single choke point every writer goes through: ``timezone`` (must be a real
    IANA zone), ``zwift_id`` (becomes one folder name under the Zwift Workouts
    root, so it must not be able to traverse out of it), and ``ftp`` (must be a
    number). A rejected value leaves the stored one unchanged; routes that can
    talk to the user also check first, so they can say why.

    The ``ftp`` guard is a TYPE guard, not a range check: ``/settings`` used to
    pass its form field through untouched, so the string ``'abc'`` landed in a
    column every FTP consumer treats as a number (issue #64). What range a typed
    FTP may take is input policy and lives in :mod:`wattracker.ftp_input`; what
    range may be *scored* is :mod:`wattracker.metrics.power`'s to decide, and it
    decides it on the way out. Storing an out-of-range number is therefore still
    allowed here - it is inert, and both readers already refuse it.
    """
    conn = connect(path)
    try:
        # One write transaction from the read to the commit, and only the
        # accepted columns written: a change committed by another request (an
        # FTP above all) is never put back to what it was before.
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT OR IGNORE INTO user_settings (user_id) VALUES (?)", (user_id,)
        )
        current = dict(conn.execute(
            f"SELECT {', '.join(_SETTING_KEYS)} FROM user_settings WHERE user_id = ?",
            (user_id,),
        ).fetchone())
        accepted: dict = {}
        for key in _SETTING_KEYS:
            if key == "history_start_date" and key in updates and updates[key] in (None, ""):
                accepted[key] = None
            elif key in updates and updates[key] not in (None, ""):
                value = updates[key]
                if key == "ftp":
                    number = _numeric_ftp(value)
                    if number is None:
                        _log.warning("refusing to store non-numeric ftp: %r", value)
                    else:
                        accepted[key] = number
                elif key == "timezone":
                    timezone = value.strip() if isinstance(value, str) else value
                    if valid_timezone(timezone):
                        accepted[key] = timezone
                elif key == "history_start_date":
                    try:
                        accepted[key] = _dt.date.fromisoformat(str(value)).isoformat()
                    except (TypeError, ValueError):
                        _log.warning("refusing invalid history_start_date: %r", value)
                elif key == "zwift_id":
                    safe = safe_zwift_id(str(value))
                    if safe:
                        accepted[key] = safe
                    else:
                        _log.warning("refusing to store unusable zwift_id: %r", value)
                else:
                    accepted[key] = value
        if accepted:
            # Column names come from _SETTING_KEYS, never from the caller.
            conn.execute(
                f"UPDATE user_settings SET {', '.join(f'{k} = ?' for k in accepted)} "
                "WHERE user_id = ?",
                (*accepted.values(), user_id),
            )
        merged = {**current, **accepted}
        history_changed = merged["history_start_date"] != current["history_start_date"]
        if history_changed or merged["timezone"] != current["timezone"]:
            try:
                _invalidate_curve_cache(conn, user_id)
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc).lower():
                    raise
        if history_changed:
            # A cutoff rejection is cached as a scanned file so ordinary
            # rescans stay cheap. Invalidate that cache when the window moves
            # so clearing or widening the cutoff can restore those files.
            try:
                conn.execute("DELETE FROM scanned_files WHERE user_id = ?", (user_id,))
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc).lower():
                    raise
        conn.commit()
        return merged
    finally:
        conn.close()


def set_user_hr_max(
    user_id: int, hr_max: Optional[int], path: Optional[str] = None
) -> None:
    """Set or explicitly clear a user's manual HRmax override."""
    save_user_settings(user_id, {}, path=path)
    conn = connect(path)
    try:
        conn.execute(
            "UPDATE user_settings SET hr_max = ? WHERE user_id = ?",
            (hr_max, user_id),
        )
        conn.commit()
    finally:
        conn.close()


def set_user_ftp_override(
    user_id: int, ftp: Optional[float], path: Optional[str] = None
) -> None:
    """Set or explicitly clear a user's manual Training FTP override."""
    save_user_settings(user_id, {}, path=path)
    conn = connect(path)
    try:
        conn.execute(
            "UPDATE user_settings SET ftp = ? WHERE user_id = ?",
            (float(ftp) if ftp is not None else None, user_id),
        )
        conn.commit()
    finally:
        conn.close()


def set_zwift_credentials_row(
    user_id: int,
    email: Optional[str],
    password_enc: Optional[str],
    path: Optional[str] = None,
) -> None:
    """Set (or clear, with Nones) the stored Zwift email + encrypted password."""
    save_user_settings(user_id, {}, path=path)  # ensure the row exists
    conn = connect(path)
    try:
        conn.execute(
            "UPDATE user_settings SET zwift_email = ?, zwift_password_enc = ? "
            "WHERE user_id = ?",
            (email, password_enc, user_id),
        )
        conn.commit()
    finally:
        conn.close()


def get_zwift_credentials_row(
    user_id: int, path: Optional[str] = None
) -> "tuple[Optional[str], Optional[str]]":
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT zwift_email, zwift_password_enc FROM user_settings "
            "WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if not row:
            return None, None
        return row["zwift_email"], row["zwift_password_enc"]
    finally:
        conn.close()


# ------------------------------------------------------------ activities
def _pack_streams(streams: Dict[str, list]) -> bytes:
    return zlib.compress(json.dumps(streams).encode("utf-8"))


def _unpack_streams(blob: Optional[bytes]) -> Dict[str, list]:
    if not blob:
        return {}
    try:
        return json.loads(zlib.decompress(blob).decode("utf-8"))
    except Exception:
        return {}


def _correction_ranges(
    conn: sqlite3.Connection, user_id: int, activity_ids: Sequence[int]
) -> Dict[int, List[tuple]]:
    """Active inclusive correction ranges, grouped by owned activity id."""
    if not activity_ids:
        return {}
    allowed = set(activity_ids)
    rows = conn.execute(
        "SELECT activity_id, start_index, end_index "
        "FROM power_sample_corrections "
        "WHERE user_id = ? AND undone_at IS NULL "
        "ORDER BY activity_id, start_index",
        (user_id,),
    ).fetchall()
    grouped: Dict[int, List[tuple]] = {}
    for row in rows:
        activity_id = int(row["activity_id"])
        if activity_id not in allowed:
            continue
        grouped.setdefault(activity_id, []).append(
            (int(row["start_index"]), int(row["end_index"]))
        )
    return grouped


def _effective_stream_mapping(
    streams: Dict[str, list], ranges: Sequence[tuple]
) -> Dict[str, list]:
    """Mask corrected power samples in decoded streams without mutating storage."""
    power = streams.get("power")
    if not isinstance(power, list) or not ranges:
        return streams
    masked = list(power)
    for start, end in ranges:
        lo = max(0, int(start))
        hi = min(len(masked) - 1, int(end))
        if lo <= hi:
            masked[lo:hi + 1] = [None] * (hi - lo + 1)
    streams["power"] = masked
    return streams


def _effective_streams(
    blob: Optional[bytes], ranges: Sequence[tuple]
) -> Dict[str, list]:
    """Inflate streams and mask corrected power samples without mutating storage."""
    streams = _unpack_streams(blob)
    if not isinstance(streams, dict):
        return streams
    return _effective_stream_mapping(streams, ranges)


def _activity_correction_ranges(
    conn: sqlite3.Connection, user_id: int, activity_id: int
) -> List[tuple]:
    rows = conn.execute(
        "SELECT start_index, end_index FROM power_sample_corrections "
        "WHERE user_id = ? AND activity_id = ? AND undone_at IS NULL "
        "ORDER BY start_index",
        (user_id, activity_id),
    ).fetchall()
    return [(int(row["start_index"]), int(row["end_index"])) for row in rows]


def activity_exists(user_id: int, dedup_hash: str, path: Optional[str] = None) -> bool:
    conn = connect(path)
    try:
        cur = conn.execute(
            "SELECT 1 FROM activities WHERE user_id = ? AND dedup_hash = ?",
            (user_id, dedup_hash),
        )
        return cur.fetchone() is not None
    finally:
        conn.close()


def activity_exists_by_start(
    user_id: int, start_time: str, path: Optional[str] = None
) -> bool:
    """True if the user already has any activity with this exact start_time.

    Robust dedup for a ride captured in two files (e.g. Zwift's in-progress temp
    file and the final timestamped .fit share a start second but differ in
    duration, so the dedup_hash differs).
    """
    conn = connect(path)
    try:
        cur = conn.execute(
            "SELECT 1 FROM activities WHERE user_id = ? AND start_time = ?",
            (user_id, start_time),
        )
        return cur.fetchone() is not None
    finally:
        conn.close()


def insert_activity(user_id: int, record: dict, path: Optional[str] = None) -> Optional[int]:
    """Insert an activity for a user. Returns row id, or None if it existed."""
    conn = connect(path)
    try:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO activities
              (user_id, dedup_hash, filename, start_time, duration_s, distance_m,
               avg_power, avg_hr, np, if_, tss, streams)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                record["dedup_hash"],
                record.get("filename"),
                record.get("start_time"),
                record.get("duration_s"),
                record.get("distance_m"),
                record.get("avg_power"),
                record.get("avg_hr"),
                record.get("np"),
                record.get("if_"),
                record.get("tss"),
                _pack_streams(record.get("streams", {})),
            ),
        )
        activity_id = cur.lastrowid if cur.rowcount else None
        if activity_id is not None:
            # Local import avoids db <-> curve_store import cycles. Merge the
            # new stream before committing the activity so readers cannot see
            # a clean cache that predates an already-visible activity.
            try:
                from .metrics import curve_store
                curve_store.merge_activity_in_transaction(conn, user_id, record)
            except Exception:  # noqa: BLE001 - cache maintenance must not undo an insert
                _log.warning(
                    "all-time curve cache merge failed for user %s",
                    user_id,
                    exc_info=True,
                )
                try:
                    _invalidate_curve_cache(conn, user_id)
                except Exception:  # noqa: BLE001 - the next read can rebuild it
                    _log.warning(
                        "could not invalidate all-time curve cache for user %s",
                        user_id,
                        exc_info=True,
                    )
        conn.commit()
        return activity_id
    finally:
        conn.close()


def _invalidate_curve_cache(conn: sqlite3.Connection, user_id: int) -> None:
    """Mark a user's all-time MMP cache unsafe to serve within this transaction."""
    conn.execute(
        "INSERT INTO curve_cache (user_id, mmp_json, dirty) VALUES (?, '{}', 1) "
        "ON CONFLICT(user_id) DO UPDATE SET dirty = 1",
        (user_id,),
    )


def _valid_activity_date(value: Optional[str]) -> bool:
    try:
        _dt.datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return False
    return True


def activities_for_ftp_rescore(
    user_id: int,
    activity_ids: Sequence[int],
    path: Optional[str] = None,
    *,
    include_streams: bool = False,
    read_only: bool = False,
) -> Iterator[List[dict]]:
    """Yield activity summaries in bounded batches with date-effective FTP.

    ``include_streams`` decompresses each row's power stream so the offline
    repair can check a stored NP against the samples it came from; it is off by
    default because the import path already trusts its own freshly computed NP.
    Rows whose ``start_time`` is not a usable date are omitted - a caller that
    needs to account for them compares the ids it asked for against the ids it
    got back.
    """
    ids = sorted({int(activity_id) for activity_id in activity_ids})
    if not ids:
        return
    conn = connect(path, read_only=read_only)
    try:
        for offset in range(0, len(ids), 500):
            chunk = ids[offset:offset + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"""
                SELECT
                  a.id,
                  a.start_time,
                  a.duration_s,
                  a.np,
                  a.if_,
                  a.tss,
                  a.duplicate_of,
                  {"a.streams," if include_streams else ""}
                  EXISTS(
                    SELECT 1 FROM power_sample_corrections c
                    WHERE c.user_id = a.user_id AND c.activity_id = a.id
                      AND c.undone_at IS NULL
                  ) AS has_correction,
                  COALESCE(
                    (
                      SELECT h.ftp_watts FROM ftp_history h
                      WHERE h.user_id = a.user_id
                        AND h.date <= substr(a.start_time, 1, 10)
                      ORDER BY h.date DESC LIMIT 1
                    ),
                    (
                      SELECT h.ftp_watts FROM ftp_history h
                      WHERE h.user_id = a.user_id
                      ORDER BY h.date ASC LIMIT 1
                    )
                  ) AS ftp_watts
                FROM activities a
                WHERE a.user_id = ? AND a.id IN ({placeholders})
                """,
                (user_id, *chunk),
            ).fetchall()
            rows = _visible_rows(conn, user_id, rows)
            yield [
                {
                    "id": row["id"],
                    "start_time": row["start_time"],
                    "duration_s": row["duration_s"],
                    "np": row["np"],
                    "if_": row["if_"],
                    "tss": row["tss"],
                    "duplicate_of": row["duplicate_of"],
                    "has_correction": bool(row["has_correction"]),
                    "ftp_watts": row["ftp_watts"],
                    **(
                        {"streams": _unpack_streams(row["streams"])}
                        if include_streams else {}
                    ),
                }
                for row in rows
                if _valid_activity_date(row["start_time"])
            ]
    finally:
        conn.close()


def activity_ids_after(
    user_id: int,
    after_id: int = 0,
    limit: int = 500,
    path: Optional[str] = None,
    *,
    read_only: bool = False,
) -> List[int]:
    """Return owned activity ids after ``after_id`` in stable id order."""
    if limit <= 0:
        return []
    conn = connect(path, read_only=read_only)
    try:
        rows = conn.execute(
            "SELECT * FROM activities WHERE user_id = ? AND id > ? "
            "ORDER BY id",
            (user_id, int(after_id)),
        ).fetchall()
        return [int(row["id"]) for row in _visible_rows(conn, user_id, rows)[:limit]]
    finally:
        conn.close()


def user_ids(path: Optional[str] = None, *, read_only: bool = False) -> List[int]:
    """Return all user ids in stable order without changing the database."""
    conn = connect(path, read_only=read_only)
    try:
        rows = conn.execute("SELECT id FROM users ORDER BY id").fetchall()
        return [int(row["id"]) for row in rows]
    finally:
        conn.close()


def update_activity_ftp_metrics(
    user_id: int, summaries: Sequence[dict], path: Optional[str] = None
) -> int:
    """Batch update FTP-dependent stored metrics for owned activities."""
    rows = [
        (summary.get("if_"), summary.get("tss"), user_id, int(summary["id"]))
        for summary in summaries
    ]
    if not rows:
        return 0
    conn = connect(path)
    try:
        cur = conn.executemany(
            "UPDATE activities SET if_ = ?, tss = ? WHERE user_id = ? AND id = ?",
            rows,
        )
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


# Keep large streams out of summary-only reads and SQLite's sort buffers.
_ACTIVITY_SUMMARY_FIELDS = (
    "id", "filename", "start_time", "duration_s", "distance_m", "avg_power",
    "avg_hr", "np", "if_", "tss", "rpe", "duplicate_of",
)
_ACTIVITY_SUMMARY_COLUMNS = ", ".join(_ACTIVITY_SUMMARY_FIELDS)


def _row_summary(row: sqlite3.Row) -> dict:
    return {field: row[field] for field in _ACTIVITY_SUMMARY_FIELDS}


# A ride recorded twice (in-app and by Zwift) keeps both rows, but the
# secondary carries duplicate_of = <primary id> and must never be listed or
# summed a second time. Every aggregation over activities filters on this.
_NOT_DUPLICATE = "duplicate_of IS NULL"


def _activity_is_visible(row, cutoff: Optional[str], timezone: Optional[str]) -> bool:
    """Visibility rule for every local activity consumer.

    The cutoff is inclusive and deliberately starts CTL/ATL at zero: consumers
    receive no pre-cutoff load, and the load series begins at the cutoff date.
    Invalid or absent timestamps cannot be assigned a rider-local activity date.
    """
    if not cutoff:
        return True
    when = parse_naive(row["start_time"] if hasattr(row, "keys") else row.get("start_time"))
    if when is None:
        return False
    try:
        return to_user_timezone(when, timezone).date().isoformat() >= cutoff
    except (OverflowError, OSError, ValueError):
        return False


def activity_is_visible(user_id: int, start_time: Optional[str], path: Optional[str] = None) -> bool:
    settings = get_user_settings(user_id, path)
    return _activity_is_visible({"start_time": start_time}, settings.get("history_start_date"), settings.get("timezone"))


def _visible_rows(conn, user_id: int, rows):
    settings = conn.execute(
        "SELECT timezone, history_start_date FROM user_settings WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    cutoff = settings["history_start_date"] if settings else None
    timezone = settings["timezone"] if settings else None
    return [r for r in rows if _activity_is_visible(r, cutoff, timezone)]
POWER_CORRECTION_MAX_SAMPLES = 3600
POWER_CORRECTION_REASON_MAX_LENGTH = 500


def list_activities(
    user_id: int,
    path: Optional[str] = None,
    limit: Optional[int] = None,
    offset: int = 0,
) -> List[dict]:
    if offset < 0:
        raise ValueError("offset must be >= 0")
    if limit is not None and limit < 1:
        raise ValueError("limit must be >= 1")
    conn = connect(path)
    try:
        rows = conn.execute(
            f"SELECT {_ACTIVITY_SUMMARY_COLUMNS} FROM activities "
            f"WHERE user_id = ? AND {_NOT_DUPLICATE} "
            "ORDER BY start_time DESC, id DESC",
            (user_id,),
        ).fetchall()
        visible = _visible_rows(conn, user_id, rows)
        if offset:
            visible = visible[offset:]
        if limit is not None:
            visible = visible[:limit]
        return [_row_summary(r) for r in visible]
    finally:
        conn.close()


def activities_for_month_unlinked(
    user_id: int, year: int, month: int, path: Optional[str] = None,
) -> List[dict]:
    """Effective activities in a month which are not completion evidence."""
    try:
        first = _dt.date(int(year), int(month), 1)
    except ValueError:
        return []
    prefix = first.isoformat()[:7]
    # Allow the longest month (31 days) plus a day on either side for local
    # midnight in every rider timezone. Python does the exact month check.
    # Keep alternative ISO forms (compact and week dates) for Python to parse.
    lower = _dt.date.fromordinal(max(1, first.toordinal() - 1))
    upper = _dt.date.fromordinal(min(_dt.date.max.toordinal(), first.toordinal() + 31))
    conn = connect(path)
    try:
        settings = conn.execute(
            "SELECT timezone, history_start_date FROM user_settings WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        rows = conn.execute(
            f"SELECT {_ACTIVITY_SUMMARY_COLUMNS} FROM activities a "
            "WHERE a.user_id=? AND a.duplicate_of IS NULL "
            "AND a.start_time IS NOT NULL "
            "AND (a.start_time NOT GLOB '????-[0-9][0-9]-*' "
            "     OR substr(a.start_time, 1, 10) BETWEEN ? AND ?) "
            "AND NOT EXISTS (SELECT 1 FROM plan_workouts p "
            "                WHERE p.user_id=a.user_id AND p.completed_activity_id=a.id) "
            "AND NOT EXISTS (SELECT 1 FROM standalone_workouts s "
            "                WHERE s.user_id=a.user_id AND s.completed_activity_id=a.id) "
            "ORDER BY a.start_time ASC, a.id ASC",
            (user_id, lower.isoformat(), upper.isoformat()),
        ).fetchall()
        cutoff = settings["history_start_date"] if settings else None
        timezone = settings["timezone"] if settings else None
        return [
            _row_summary(row) for row in rows
            if _activity_is_visible(row, cutoff, timezone) and (
                (started := parse_naive(row["start_time"])) is not None
                and to_user_timezone(started, timezone).date().isoformat()[:7]
                == prefix
            )
        ]
    finally:
        conn.close()


def delete_activity(
    user_id: int, activity_id: int, path: Optional[str] = None,
) -> str:
    """Delete an owned activity, returning ``deleted``, ``linked``, or ``not_found``."""
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT id FROM activities WHERE user_id=? AND id=?",
            (user_id, activity_id),
        ).fetchone()
        if row is None:
            return "not_found"
        linked = conn.execute(
            "SELECT 1 FROM plan_workouts WHERE user_id=? AND completed_activity_id=? "
            "UNION ALL SELECT 1 FROM standalone_workouts "
            "WHERE user_id=? AND completed_activity_id=? LIMIT 1",
            (user_id, activity_id, user_id, activity_id),
        ).fetchone()
        if linked is not None:
            return "linked"
        # Release hidden duplicate children before removing a primary. They
        # become ordinary effective activities again.
        conn.execute(
            "UPDATE activities SET duplicate_of=NULL "
            "WHERE user_id=? AND duplicate_of=?",
            (user_id, activity_id),
        )
        conn.execute(
            "DELETE FROM power_sample_corrections WHERE user_id=? AND activity_id=?",
            (user_id, activity_id),
        )
        # Race evidence survives, but no longer points at a missing activity.
        conn.execute(
            "UPDATE race_results SET activity_id=NULL WHERE user_id=? AND activity_id=?",
            (user_id, activity_id),
        )
        conn.execute("DELETE FROM activities WHERE user_id=? AND id=?", (user_id, activity_id))
        _invalidate_curve_cache(conn, user_id)
        conn.commit()
        return "deleted"
    finally:
        conn.close()


def get_activity(user_id: int, activity_id: int, path: Optional[str] = None) -> Optional[dict]:
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT * FROM activities WHERE user_id = ? AND id = ?",
            (user_id, activity_id),
        ).fetchone()
        if not row:
            return None
        settings = get_user_settings(user_id, path)
        if not _activity_is_visible(row, settings.get("history_start_date"), settings.get("timezone")):
            return None
        d = _row_summary(row)
        ranges = _correction_ranges(conn, user_id, [activity_id]).get(activity_id, [])
        d["streams"] = _effective_streams(row["streams"], ranges)
        return d
    finally:
        conn.close()


def recent_power_streams(user_id: int, days: int = 90, path: Optional[str] = None) -> List[List[float]]:
    cutoff = (utc_now() - _dt.timedelta(days=days)).isoformat()
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT id, start_time, streams FROM activities "
            f"WHERE user_id = ? AND start_time >= ? AND {_NOT_DUPLICATE} "
            "ORDER BY start_time",
            (user_id, cutoff),
        ).fetchall()
        out: List[List[float]] = []
        rows = _visible_rows(conn, user_id, rows)
        ranges = _correction_ranges(conn, user_id, [int(r["id"]) for r in rows])
        for r in rows:
            streams = _effective_streams(
                r["streams"], ranges.get(int(r["id"]), [])
            )
            power = streams.get("power") if isinstance(streams, dict) else None
            power = power or []
            if power:
                out.append(power)
        return out
    finally:
        conn.close()


def daily_tss(
    user_id: int, path: Optional[str] = None, *, read_only: bool = False
) -> Dict[_dt.date, float]:
    conn = connect(path, read_only=read_only)
    try:
        rows = conn.execute(
            "SELECT start_time, tss FROM activities "
            f"WHERE user_id = ? AND start_time IS NOT NULL AND {_NOT_DUPLICATE}",
            (user_id,),
        ).fetchall()
        rows = _visible_rows(conn, user_id, rows)
        settings = get_user_settings(user_id, path)
        out: Dict[_dt.date, float] = {}
        cutoff = settings.get("history_start_date")
        if cutoff:
            try:
                out[_dt.date.fromisoformat(cutoff)] = 0.0
            except (TypeError, ValueError):
                pass
        for r in rows:
            try:
                started = parse_naive(r["start_time"])
                if started is None:
                    continue
                day = (to_user_timezone(started, settings.get("timezone")).date()
                        if settings.get("history_start_date") else started.date())
            except (ValueError, TypeError):
                continue
            out[day] = out.get(day, 0.0) + float(r["tss"] or 0.0)
        return out
    finally:
        conn.close()


def weekly_volume(user_id: int, path: Optional[str] = None) -> List[dict]:
    """Per-week training volume for a user, ordered by week ascending.

    Each dict is one Monday-started week (only weeks with at least one activity
    appear here; JS fills any gaps with zeros):
      - week_start: ISO date of that week's Monday
      - hours:       sum of duration_s / 3600
      - tss:         sum of tss (NULLs counted as 0)
      - distance_km: sum of distance_m / 1000 (NULLs counted as 0)
      - calories:    sum of avg_power * duration_s / 1000 over activities that
                     have avg_power (kJ ~= kcal for cycling); rows with a NULL
                     avg_power contribute nothing to calories.
    Rows with a NULL start_time are skipped (no week to bucket them into).
    """
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT * FROM activities WHERE user_id = ? AND start_time IS NOT NULL "
            "AND duplicate_of IS NULL ORDER BY start_time ASC",
            (user_id,),
        ).fetchall()
        rows = _visible_rows(conn, user_id, rows)
        totals = {}
        settings = get_user_settings(user_id, path)
        timezone = settings.get("timezone") if settings.get("history_start_date") else None
        for r in rows:
            started = parse_naive(r["start_time"])
            if started is None:
                continue
            day = to_user_timezone(started, timezone).date()
            monday = day - _dt.timedelta(days=day.weekday())
            item = totals.setdefault(monday.isoformat(), [0.0] * 4)
            item[0] += float(r["duration_s"] or 0) / 3600
            item[1] += float(r["tss"] or 0)
            item[2] += float(r["distance_m"] or 0) / 1000
            if r["avg_power"] is not None:
                item[3] += float(r["avg_power"]) * float(r["duration_s"] or 0) / 1000
        return [{"week_start": k, "hours": round(v[0], 2), "tss": round(v[1], 1),
                 "distance_km": round(v[2], 1), "calories": round(v[3])}
                for k, v in sorted(totals.items())]
    finally:
        conn.close()


def full_activities(user_id: int, path: Optional[str] = None) -> List[dict]:
    conn = connect(path)
    try:
        rows = conn.execute(
            f"SELECT * FROM activities WHERE user_id = ? AND {_NOT_DUPLICATE} "
            "ORDER BY start_time",
            (user_id,),
        ).fetchall()
        rows = _visible_rows(conn, user_id, rows)
        ranges = _correction_ranges(conn, user_id, [int(r["id"]) for r in rows])
        out = []
        for r in rows:
            d = _row_summary(r)
            d["streams"] = _effective_streams(
                r["streams"], ranges.get(int(r["id"]), [])
            )
            out.append(d)
        return out
    finally:
        conn.close()


def iter_full_activities_desc(
    user_id: int, path: Optional[str] = None
) -> Iterator[dict]:
    """Yield effective full-resolution activities newest first, one at a time."""
    conn = connect(path)
    try:
        rows = conn.execute(
            f"SELECT * FROM activities WHERE user_id = ? AND {_NOT_DUPLICATE} "
            "ORDER BY start_time DESC",
            (user_id,),
        )
        rows = _visible_rows(conn, user_id, rows)
        for row in rows:
            activity_id = int(row["id"])
            activity = _row_summary(row)
            activity["streams"] = _effective_streams(
                row["streams"],
                _activity_correction_ranges(conn, user_id, activity_id),
            )
            yield activity
    finally:
        conn.close()


def recent_full_activities(
    user_id: int, days: int, path: Optional[str] = None
) -> List[dict]:
    """``full_activities`` restricted to the trailing ``days`` (streams inflated).

    Only recent activities are decompressed, so callers that need short trailing
    windows (e.g. plateau detection over the last few weeks) avoid inflating the
    user's entire stream history. Ordered by start_time ascending, like
    ``full_activities``.
    """
    cutoff = (utc_now() - _dt.timedelta(days=days)).isoformat()
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT * FROM activities "
            f"WHERE user_id = ? AND start_time >= ? AND {_NOT_DUPLICATE} "
            "ORDER BY start_time",
            (user_id, cutoff),
        ).fetchall()
        rows = _visible_rows(conn, user_id, rows)
        ranges = _correction_ranges(conn, user_id, [int(r["id"]) for r in rows])
        out = []
        for r in rows:
            d = _row_summary(r)
            d["streams"] = _effective_streams(
                r["streams"], ranges.get(int(r["id"]), [])
            )
            out.append(d)
        return out
    finally:
        conn.close()


# ---------------------------------------------- power sample corrections
def list_power_corrections(
    user_id: int, active_only: bool = False, path: Optional[str] = None
) -> List[dict]:
    """Audited corrections owned by ``user_id``, newest first."""
    conn = connect(path)
    try:
        active_sql = " AND c.undone_at IS NULL" if active_only else ""
        rows = conn.execute(
            "SELECT c.*, a.filename, a.start_time "
            "FROM power_sample_corrections c "
            "JOIN activities a ON a.id = c.activity_id AND a.user_id = c.user_id "
            f"WHERE c.user_id = ?{active_sql} ORDER BY c.created DESC, c.id DESC",
            (user_id,),
        ).fetchall()
        settings = get_user_settings(user_id, path)
        return [dict(row) for row in rows
                if _activity_is_visible(row, settings.get("history_start_date"),
                                        settings.get("timezone"))]
    finally:
        conn.close()


def power_correction_activity(
    user_id: int, activity_id: int, path: Optional[str] = None
) -> Optional[dict]:
    """Owned activity with immutable raw streams and active correction ranges."""
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT * FROM activities WHERE user_id = ? AND id = ?",
            (user_id, activity_id),
        ).fetchone()
        if row is None:
            return None
        settings = get_user_settings(user_id, path)
        if not _activity_is_visible(row, settings.get("history_start_date"),
                                    settings.get("timezone")):
            return None
        result = _row_summary(row)
        result["raw_streams"] = _unpack_streams(row["streams"])
        result["corrections"] = _correction_ranges(
            conn, user_id, [activity_id]
        ).get(activity_id, [])
        provenance = conn.execute(
            "SELECT ftp_basis, original_avg_power, original_np, original_if, "
            "original_tss FROM power_sample_corrections "
            "WHERE user_id = ? AND activity_id = ? AND undone_at IS NULL "
            "ORDER BY id LIMIT 1",
            (user_id, activity_id),
        ).fetchone()
        result["correction_ftp_basis"] = (
            float(provenance["ftp_basis"]) if provenance is not None else None
        )
        result["correction_original_summary"] = (
            {
                "avg_power": provenance["original_avg_power"],
                "np": provenance["original_np"],
                "if_": provenance["original_if"],
                "tss": provenance["original_tss"],
            }
            if provenance is not None else None
        )
        return result
    finally:
        conn.close()


def apply_power_correction(
    user_id: int,
    activity_id: int,
    start_index: int,
    end_index: int,
    ftp_basis: float,
    reason: Optional[str],
    summary: dict,
    expected_ranges: Optional[Sequence[tuple]] = None,
    path: Optional[str] = None,
) -> Optional[int]:
    """Atomically add an active correction and refresh power-derived summary.

    Returns the audit-row id. Invalid, overlapping, overlarge, or non-owned
    requests return ``None`` without changing any data.
    """
    if (
        isinstance(start_index, bool)
        or isinstance(end_index, bool)
        or not isinstance(start_index, int)
        or not isinstance(end_index, int)
        or start_index < 0
        or end_index < start_index
        or end_index - start_index + 1 > POWER_CORRECTION_MAX_SAMPLES
    ):
        return None
    try:
        ftp_basis = float(ftp_basis)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(ftp_basis) or ftp_basis <= 0:
        return None
    if reason is not None and not isinstance(reason, str):
        return None
    cleaned_reason = (reason or "").strip() or None
    if cleaned_reason and len(cleaned_reason) > POWER_CORRECTION_REASON_MAX_LENGTH:
        return None
    conn = connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT streams, avg_power, np, if_, tss FROM activities "
            "WHERE user_id = ? AND id = ?",
            (user_id, activity_id),
        ).fetchone()
        streams = _unpack_streams(row["streams"]) if row is not None else None
        power = streams.get("power") if isinstance(streams, dict) else None
        if not isinstance(power, list) or end_index >= len(power):
            conn.rollback()
            return None
        current_ranges = _correction_ranges(conn, user_id, [activity_id]).get(
            activity_id, []
        )
        if expected_ranges is not None and list(expected_ranges) != current_ranges:
            conn.rollback()
            return None
        overlap = conn.execute(
            "SELECT 1 FROM power_sample_corrections "
            "WHERE user_id = ? AND activity_id = ? AND undone_at IS NULL "
            "AND NOT (end_index < ? OR start_index > ?)",
            (user_id, activity_id, start_index, end_index),
        ).fetchone()
        if overlap:
            conn.rollback()
            return None
        inconsistent_basis = conn.execute(
            "SELECT 1 FROM power_sample_corrections "
            "WHERE user_id = ? AND activity_id = ? AND undone_at IS NULL "
            "AND ftp_basis != ?",
            (user_id, activity_id, ftp_basis),
        ).fetchone()
        if inconsistent_basis:
            conn.rollback()
            return None
        existing_provenance = conn.execute(
            "SELECT original_avg_power, original_np, original_if, original_tss "
            "FROM power_sample_corrections "
            "WHERE user_id = ? AND activity_id = ? AND undone_at IS NULL "
            "ORDER BY id LIMIT 1",
            (user_id, activity_id),
        ).fetchone()
        if existing_provenance is None:
            original_summary = (
                row["avg_power"], row["np"], row["if_"], row["tss"]
            )
        else:
            original_summary = (
                existing_provenance["original_avg_power"],
                existing_provenance["original_np"],
                existing_provenance["original_if"],
                existing_provenance["original_tss"],
            )
        cur = conn.execute(
            "INSERT INTO power_sample_corrections "
            "(user_id, activity_id, start_index, end_index, ftp_basis, "
            "original_avg_power, original_np, original_if, original_tss, "
            "reason, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                user_id,
                activity_id,
                start_index,
                end_index,
                ftp_basis,
                *original_summary,
                cleaned_reason,
                utc_now().isoformat(timespec="seconds"),
            ),
        )
        conn.execute(
            "UPDATE activities SET avg_power = ?, np = ?, if_ = ?, tss = ? "
            "WHERE user_id = ? AND id = ?",
            (
                summary.get("avg_power"),
                summary.get("np"),
                summary.get("if_"),
                summary.get("tss"),
                user_id,
                activity_id,
            ),
        )
        _invalidate_curve_cache(conn, user_id)
        conn.commit()
        return int(cur.lastrowid)
    except sqlite3.Error:
        conn.rollback()
        raise
    finally:
        conn.close()


def undo_power_correction(
    user_id: int,
    correction_id: int,
    summary: dict,
    expected_ranges: Optional[Sequence[tuple]] = None,
    path: Optional[str] = None,
) -> bool:
    """Atomically retire one owned correction and refresh its activity summary."""
    conn = connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT activity_id, original_avg_power, original_np, original_if, "
            "original_tss FROM power_sample_corrections "
            "WHERE id = ? AND user_id = ? AND undone_at IS NULL",
            (correction_id, user_id),
        ).fetchone()
        if row is None:
            conn.rollback()
            return False
        activity_id = int(row["activity_id"])
        current_ranges = _correction_ranges(conn, user_id, [activity_id]).get(
            activity_id, []
        )
        if expected_ranges is not None and list(expected_ranges) != current_ranges:
            conn.rollback()
            return False
        if len(current_ranges) == 1:
            summary = {
                "avg_power": row["original_avg_power"],
                "np": row["original_np"],
                "if_": row["original_if"],
                "tss": row["original_tss"],
            }
        cur = conn.execute(
            "UPDATE power_sample_corrections SET undone_at = ? "
            "WHERE id = ? AND user_id = ? AND undone_at IS NULL",
            (utc_now().isoformat(timespec="seconds"), correction_id, user_id),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False
        conn.execute(
            "UPDATE activities SET avg_power = ?, np = ?, if_ = ?, tss = ? "
            "WHERE user_id = ? AND id = ?",
            (
                summary.get("avg_power"),
                summary.get("np"),
                summary.get("if_"),
                summary.get("tss"),
                user_id,
                activity_id,
            ),
        )
        _invalidate_curve_cache(conn, user_id)
        conn.commit()
        return True
    except sqlite3.Error:
        conn.rollback()
        raise
    finally:
        conn.close()


def power_correction_fingerprint(
    user_id: int, path: Optional[str] = None
) -> tuple:
    """Persisted state token that changes on every apply and undo."""
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS c, COALESCE(MAX(id), 0) AS m, "
            "SUM(undone_at IS NOT NULL) AS u "
            "FROM power_sample_corrections WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        return int(row["c"]), int(row["m"]), int(row["u"] or 0)
    finally:
        conn.close()


# ------------------------------------------------- cross-source duplicates
def activities_for_matching(
    user_id: int,
    lo: Optional[str] = None,
    hi: Optional[str] = None,
    path: Optional[str] = None,
) -> List[dict]:
    """Summaries in a start_time window, INCLUDING rows already marked duplicate.

    Duplicate detection is the one reader that must see every row: filtering
    linked secondaries out here would make re-linking and repair impossible.
    """
    sql = "SELECT * FROM activities WHERE user_id = ? AND start_time IS NOT NULL"
    args: List = [user_id]
    if lo is not None:
        sql += " AND start_time >= ?"
        args.append(lo)
    if hi is not None:
        sql += " AND start_time <= ?"
        args.append(hi)
    conn = connect(path)
    try:
        rows = conn.execute(sql + " ORDER BY start_time ASC", args).fetchall()
        return [_row_summary(r) for r in _visible_rows(conn, user_id, rows)]
    finally:
        conn.close()


def set_duplicate_of(
    user_id: int, activity_id: int, primary_id: int, path: Optional[str] = None
) -> bool:
    """Mark ``activity_id`` as a duplicate of ``primary_id`` (same user).

    Refuses to build chains: the row must not already be a duplicate or be some
    other row's primary, and the primary must not itself be a duplicate.
    """
    if activity_id == primary_id:
        return False
    conn = connect(path)
    try:
        cur = conn.execute(
            "UPDATE activities SET duplicate_of = ? "
            "WHERE user_id = ? AND id = ? AND duplicate_of IS NULL "
            "AND EXISTS (SELECT 1 FROM activities WHERE user_id = ? AND id = ? "
            "            AND duplicate_of IS NULL) "
            "AND NOT EXISTS (SELECT 1 FROM activities WHERE user_id = ? "
            "                AND duplicate_of = ?)",
            (primary_id, user_id, activity_id, user_id, primary_id,
             user_id, activity_id),
        )
        if cur.rowcount:
            _invalidate_curve_cache(conn, user_id)
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def primaries_with_duplicates(user_id: int, path: Optional[str] = None) -> set:
    """Ids of activities that have at least one linked duplicate."""
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT DISTINCT duplicate_of FROM activities "
            "WHERE user_id = ? AND duplicate_of IS NOT NULL",
            (user_id,),
        ).fetchall()
        return {r[0] for r in rows}
    finally:
        conn.close()


def repoint_completed_activity(
    user_id: int, old_id: int, new_id: int, path: Optional[str] = None
) -> bool:
    """Move a workout completion from one activity to another.

    Used when a duplicate is linked: whatever the secondary completed has to
    follow the primary, or the workout would point at a hidden ride. Honors the
    "an activity is consumed by only one workout" invariant - if the target is
    already consumed, the link stays where it is.
    """
    if old_id == new_id:
        return False
    conn = connect(path)
    try:
        guard = (
            " AND NOT EXISTS (SELECT 1 FROM plan_workouts WHERE user_id = ? "
            "                 AND completed_activity_id = ?)"
            " AND NOT EXISTS (SELECT 1 FROM standalone_workouts WHERE user_id = ? "
            "                 AND completed_activity_id = ?)"
        )
        moved = 0
        for table in ("plan_workouts", "standalone_workouts"):
            cur = conn.execute(
                f"UPDATE {table} SET completed_activity_id = ? "
                "WHERE user_id = ? AND completed_activity_id = ?" + guard,
                (new_id, user_id, old_id, user_id, new_id, user_id, new_id),
            )
            moved += cur.rowcount
        conn.commit()
        return moved > 0
    finally:
        conn.close()


# ----------------------------------------------------------- ftp history
def add_ftp_entry(
    user_id: int,
    date: str,
    ftp_watts: float,
    source: str = "estimated",
    path: Optional[str] = None,
    *,
    replace_existing: bool = False,
) -> None:
    """Append/update an FTP history row for (user, date).

    - source='manual' replaces any existing row for that date.
    - source='estimated' inserts only if no row exists (never overwrites manual),
      unless ``replace_existing`` is explicitly requested by an onboarding
      choice that replaces a previously entered value.
    """
    conn = connect(path)
    try:
        if source == "manual" or replace_existing:
            conn.execute(
                "INSERT OR REPLACE INTO ftp_history (user_id, date, ftp_watts, source) "
                "VALUES (?, ?, ?, ?)",
                (user_id, date, float(ftp_watts), source),
            )
        else:
            conn.execute(
                "INSERT OR IGNORE INTO ftp_history (user_id, date, ftp_watts, source) "
                "VALUES (?, ?, ?, ?)",
                (user_id, date, float(ftp_watts), source),
            )
        conn.commit()
    finally:
        conn.close()


def latest_ftp(user_id: int, path: Optional[str] = None) -> Optional[dict]:
    """The newest ``ftp_history`` row: the rider's current FTP record.

    ``history_start_date`` deliberately does not apply. The cutoff is a display
    and analysis window over rides; it must never hide the FTP the rider is on
    now. A ramp test accepted before the cutoff is still their FTP (#540).
    """
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT date, ftp_watts, source FROM ftp_history "
            "WHERE user_id = ? ORDER BY date DESC LIMIT 1",
            (user_id,),
        ).fetchone()
        if not row:
            return None
        return {"date": row["date"], "ftp_watts": row["ftp_watts"], "source": row["source"]}
    finally:
        conn.close()


def ftp_history_all(user_id: int, path: Optional[str] = None) -> List[dict]:
    """Every ``ftp_history`` row, oldest first, ignoring ``history_start_date``.

    For scoring: a ride is scored against the FTP in effect on its date, and
    the analysis window does not change what that FTP was.
    """
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT date, ftp_watts, source FROM ftp_history "
            "WHERE user_id = ? ORDER BY date ASC",
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


_ANY_CHECK = object()

# The only suggestion a rider can see or accept: pending, and filed by a
# recorded weekly check (``record_ftp_check`` writes both in one transaction).
_ACTIONABLE_SUGGESTION = (
    "status='pending' AND source='weekly' AND EXISTS ("
    "SELECT 1 FROM ftp_checks c WHERE c.suggestion_id=ftp_suggestions.id "
    "AND c.user_id=ftp_suggestions.user_id AND c.kind='check')"
)


def set_rider_ftp(
    user_id: int,
    watts: float,
    *,
    date_iso: str,
    history_source: str = "manual",
    override: bool = True,
    reset_source: str = "manual",
    expected_latest_check_id: object = _ANY_CHECK,
    accept_suggestion_id: Optional[int] = None,
    when: Optional[_dt.datetime] = None,
    path: Optional[str] = None,
) -> Optional[int]:
    """The rider set their FTP: write all of it in ONE transaction.

    - ``user_settings.ftp``: set to ``watts`` (``override``), or cleared (an
      accepted ramp test replaces the rider's earlier statement);
    - the ``ftp_history`` row for ``date_iso`` (replacing any row that date);
    - the weekly clock's reset row, retiring any pending suggestion;
    - the one-time confirm prompt, answered.

    Before this, each was its own commit, and a failed history write left an
    override with no row behind it: rides were then scored against old history
    while every screen showed the override. Now it all lands or none of it does.

    Given ``expected_latest_check_id``, it is a compare-and-set: nothing is
    written, and None is returned, unless the newest ``ftp_checks`` row id is
    still that (None: no row yet). Every FTP change writes one. Returns the
    reset row's id otherwise.

    Given ``accept_suggestion_id``, that pending weekly suggestion is marked
    accepted in the same transaction; if it is not actionable (not this
    rider's, not from a weekly check, or resolved meanwhile) nothing is written
    and None is returned.
    """
    value = float(watts)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"bad FTP {watts!r}")
    stamp = (when or utc_now()).isoformat()
    conn = connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        if expected_latest_check_id is not _ANY_CHECK and (
            _latest_ftp_check_id(conn, user_id) != expected_latest_check_id
        ):
            conn.rollback()
            return None
        if accept_suggestion_id is not None and conn.execute(
            "UPDATE ftp_suggestions SET status='accepted',resolved=? "
            f"WHERE id=? AND user_id=? AND {_ACTIONABLE_SUGGESTION}",
            (stamp, accept_suggestion_id, user_id),
        ).rowcount != 1:
            conn.rollback()
            return None
        conn.execute(
            "INSERT OR IGNORE INTO user_settings (user_id) VALUES (?)", (user_id,)
        )
        conn.execute(
            "UPDATE user_settings SET ftp = ? WHERE user_id = ?",
            (value if override else None, user_id),
        )
        conn.execute(
            "INSERT OR REPLACE INTO ftp_history (user_id, date, ftp_watts, source) "
            "VALUES (?, ?, ?, ?)",
            (user_id, date_iso, value, history_source),
        )
        row_id = _record_ftp_change(conn, user_id, value, reset_source, stamp)
        conn.execute(
            "UPDATE users SET ftp_confirm_answered = ? "
            "WHERE id = ? AND ftp_confirm_answered IS NULL",
            (stamp, user_id),
        )
        conn.commit()
        return row_id
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def ftp_entry_on(
    user_id: int, date_iso: str, path: Optional[str] = None
) -> Optional[dict]:
    """The ftp_history row stored for exactly this date, or None.

    A writer that passes ``replace_existing`` is overwriting whatever is on
    that date, which may be the rider's own manual entry; this lets it say so
    instead of destroying the value silently.
    """
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT date, ftp_watts, source FROM ftp_history "
            "WHERE user_id = ? AND date = ?",
            (user_id, date_iso),
        ).fetchone()
        if not row:
            return None
        return {"date": row["date"], "ftp_watts": row["ftp_watts"],
                "source": row["source"]}
    finally:
        conn.close()


def ftp_as_of(
    user_id: int, date_iso: str, path: Optional[str] = None
) -> Optional[float]:
    """The user's FTP effective on a date: the latest ftp_history entry on or
    before it, else the earliest entry after it (so older races still get a
    sensible FTP). Returns watts, or None when there is no history at all."""
    conn = connect(path)
    try:
        cutoff = get_user_settings(user_id, path).get("history_start_date")
        row = conn.execute(
            "SELECT ftp_watts FROM ftp_history WHERE user_id = ? AND date <= ? "
            + ("AND date >= ? " if cutoff else "") +
            "ORDER BY date DESC LIMIT 1",
            (user_id, date_iso, cutoff) if cutoff else (user_id, date_iso),
        ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT ftp_watts FROM ftp_history WHERE user_id = ? "
                + ("AND date >= ? " if cutoff else "") +
                "ORDER BY date ASC LIMIT 1",
                (user_id, cutoff) if cutoff else (user_id,),
            ).fetchone()
        return float(row["ftp_watts"]) if row and row["ftp_watts"] else None
    finally:
        conn.close()


def ftp_history_list(user_id: int, path: Optional[str] = None) -> List[dict]:
    conn = connect(path)
    try:
        cutoff = get_user_settings(user_id, path).get("history_start_date")
        rows = conn.execute(
            "SELECT date, ftp_watts, source FROM ftp_history "
            "WHERE user_id = ? " + ("AND date >= ? " if cutoff else "") + "ORDER BY date ASC",
            (user_id, cutoff) if cutoff else (user_id,),
        ).fetchall()
        return [
            {"date": r["date"], "ftp_watts": r["ftp_watts"], "source": r["source"]}
            for r in rows
        ]
    finally:
        conn.close()


# --------------------------------------------------------------- weight history
# Source priority for one (user, date): a weight the rider logged by hand wins
# over everything, a per-ride Zwift weight beats the profile weight, and
# NOTHING overrides a manual entry. Enforced once, at write time, in
# record_weight - readers never have to arbitrate.
_WEIGHT_SOURCE_RANK = {"manual": 3, "zwift_ride": 2, "zwift_profile": 1}


def _positive_finite(value) -> Optional[float]:
    """``value`` as a finite positive float, or None if it is not one."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _settings_weight(conn: sqlite3.Connection, user_id: int) -> Optional[float]:
    """The legacy current-weight scalar, or None when absent/unusable."""
    row = conn.execute(
        "SELECT weight_kg FROM user_settings WHERE user_id = ?", (user_id,)
    ).fetchone()
    if row is None:
        return None
    return _positive_finite(row["weight_kg"])


def record_weight(
    user_id: int,
    date: str,
    weight_kg: float,
    source: str = "manual",
    path: Optional[str] = None,
) -> bool:
    """Store one dated weight measurement, enforcing the source priority.

    Ranks: manual=3 > zwift_ride=2 > zwift_profile=1. When a row already
    exists for (user_id, date) the write lands only when the new source ranks
    at least as high - so a manual log replaces anything (a later manual log
    is the rider's latest word on their own body), zwift_ride replaces
    zwift_profile, and no Zwift-derived source ever replaces manual. Skipped
    writes return False and leave the row byte-identical.

    After a successful write the legacy scalar is re-synced to the invariant
    "user_settings.weight_kg is the weight of the latest-dated row", so
    consumers that still read the scalar (durability, the settings echo, the
    rider-profile snapshot) never diverge from the history. That re-sync is
    safe to apply unconditionally because the scalar is no longer a value only
    the scalar holds: the v34 migration files any typed weight as a manual
    weigh-in of its own (_promote_weight_scalar), so nothing is lost when a
    backfilled historical row later becomes the latest one.
    """
    weight = _positive_finite(weight_kg)
    if weight is None:
        return False
    new_rank = _WEIGHT_SOURCE_RANK.get(source, 0)
    conn = connect(path)
    try:
        existing = conn.execute(
            "SELECT source FROM weight_history WHERE user_id = ? AND date = ?",
            (user_id, date),
        ).fetchone()
        if existing is not None and new_rank < _WEIGHT_SOURCE_RANK.get(
            existing["source"], 0
        ):
            return False
        conn.execute(
            "INSERT INTO weight_history (user_id, date, weight_kg, source) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id, date) DO UPDATE SET "
            "weight_kg = excluded.weight_kg, source = excluded.source",
            (user_id, date, weight, source),
        )
        latest = conn.execute(
            "SELECT weight_kg FROM weight_history WHERE user_id = ? "
            "ORDER BY date DESC LIMIT 1",
            (user_id,),
        ).fetchone()
        if latest is not None and _positive_finite(latest["weight_kg"]) is not None:
            conn.execute(
                "INSERT INTO user_settings (user_id, weight_kg) VALUES (?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET weight_kg = excluded.weight_kg",
                (user_id, latest["weight_kg"]),
            )
        conn.commit()
        return True
    finally:
        conn.close()


def weight_resolution(
    user_id: int, date_iso: Optional[str], path: Optional[str] = None
) -> Optional[dict]:
    """The weight effective on a date, with its provenance.

    Same chain as weight_as_of: the latest row on or before the date, else the
    earliest row after it (so older records still get a sensible weight), else
    the settings scalar - labelled "settings" because it has no row of its
    own. ``date_iso`` may be None (unparseable ride date): the "on or before"
    step then simply matches nothing, so the fallback chain still applies.
    Returns {"date", "weight_kg", "source"} or None when nothing is
    known. The resolution date for a ride is the ride's local calendar date
    (start_time converted in the rider's timezone), never the UTC date.
    """
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT date, weight_kg, source FROM weight_history "
            "WHERE user_id = ? AND date <= ? ORDER BY date DESC LIMIT 1",
            (user_id, date_iso),
        ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT date, weight_kg, source FROM weight_history "
                "WHERE user_id = ? ORDER BY date ASC LIMIT 1",
                (user_id,),
            ).fetchone()
        if row is not None:
            value = _positive_finite(row["weight_kg"])
            if value is not None:
                return {"date": row["date"], "weight_kg": value, "source": row["source"]}
        value = _settings_weight(conn, user_id)
        if value is not None:
            return {"date": date_iso, "weight_kg": value, "source": "settings"}
        return None
    finally:
        conn.close()


def weight_as_of(user_id: int, date_iso: str, path: Optional[str] = None) -> Optional[float]:
    """The user's weight effective on a date (see weight_resolution)."""
    resolved = weight_resolution(user_id, date_iso, path=path)
    return resolved["weight_kg"] if resolved is not None else None


def weight_entry(user_id: int, date: str, path: Optional[str] = None) -> Optional[dict]:
    """The row logged for exactly (user, date), or None."""
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT date, weight_kg, source FROM weight_history "
            "WHERE user_id = ? AND date = ?",
            (user_id, date),
        ).fetchone()
        if row is None:
            return None
        return {"date": row["date"], "weight_kg": row["weight_kg"],
                "source": row["source"]}
    finally:
        conn.close()


def weight_history_list(user_id: int, path: Optional[str] = None) -> List[dict]:
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT date, weight_kg, source FROM weight_history "
            "WHERE user_id = ? ORDER BY date ASC",
            (user_id,),
        ).fetchall()
        return [
            {"date": r["date"], "weight_kg": r["weight_kg"], "source": r["source"]}
            for r in rows
        ]
    finally:
        conn.close()


def delete_weight_entry(user_id: int, date: str, path: Optional[str] = None) -> bool:
    """Delete the row for (user, date), whatever its source.

    Deleting a Zwift-derived row is allowed by design: it re-appears on the
    next race refresh, which is what the UI hint says.
    """
    conn = connect(path)
    try:
        cur = conn.execute(
            "DELETE FROM weight_history WHERE user_id = ? AND date = ?",
            (user_id, date),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


# ---------------------------------------------------------------- plans
_PLAN_COLUMNS = ("id, name, start_date, weeks, created, model, recipe, active, "
                 "reflow_notice")


def _plan_row(r: sqlite3.Row) -> dict:
    """Plan row with the JSON columns parsed back and active as a bool.

    A recipe that fails to parse is surfaced as None - i.e. the plan degrades
    to "legacy, not reflowable" rather than blowing up a page render. The
    pending reflow notice degrades the same way: an unreadable notice is no
    notice, never an exception on the calendar.
    """
    d = dict(r)
    for key in ("recipe", "reflow_notice"):
        raw = d.get(key)
        if raw:
            try:
                parsed = json.loads(raw)
            except (ValueError, TypeError):
                parsed = None
            d[key] = parsed if isinstance(parsed, dict) else None
        else:
            d[key] = None
    d["active"] = bool(d.get("active"))
    return d


def set_plan_reflow_notice(
    user_id: int, plan_id: int, notice: Optional[dict],
    path: Optional[str] = None,
) -> bool:
    """Record (or clear, with None) the pending "your plan changed" notice.

    The unattended nightly sweep rewrites upcoming workouts; a rewrite the rider
    is never told about is indistinguishable from us quietly changing their
    training. The notice is stored on the plan rather than flashed through the
    URL because the sweep runs with nobody watching - the rider has to be able
    to find out hours later, on whichever page they open first.
    """
    conn = connect(path)
    try:
        cur = conn.execute(
            "UPDATE plans SET reflow_notice = ? WHERE user_id = ? AND id = ?",
            (json.dumps(notice) if notice is not None else None,
             user_id, plan_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def create_plan(
    user_id: int, name: str, start_date: str, weeks: int,
    model: Optional[str] = None, recipe: Optional[dict] = None,
    path: Optional[str] = None
) -> int:
    """Insert a plan and make it the user's active plan.

    ``recipe`` is the generator input dict (see prescribe/reflow.py); it is
    serialized here so callers never deal with JSON. Leaving it None creates a
    plan that reflow will refuse to touch.
    """
    conn = connect(path)
    try:
        cur = conn.execute(
            "INSERT INTO plans "
            "(user_id, name, start_date, weeks, created, model, recipe, active) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
            (user_id, name, start_date, int(weeks), utc_now().isoformat(),
             model, json.dumps(recipe) if recipe is not None else None),
        )
        plan_id = cur.lastrowid
        # A new plan supersedes whatever was active - same transaction so the
        # "at most one active" invariant is never observable as broken.
        conn.execute("UPDATE plans SET active = 0 WHERE user_id = ?", (user_id,))
        conn.execute(
            "UPDATE plans SET active = 1 WHERE user_id = ? AND id = ?",
            (user_id, plan_id),
        )
        conn.commit()
        return plan_id
    finally:
        conn.close()


def set_active_plan(user_id: int, plan_id: int, path: Optional[str] = None) -> bool:
    """Make `plan_id` the user's only active plan. False if it isn't theirs."""
    conn = connect(path)
    try:
        owned = conn.execute(
            "SELECT 1 FROM plans WHERE user_id = ? AND id = ?",
            (user_id, plan_id),
        ).fetchone()
        if owned is None:
            return False
        conn.execute("UPDATE plans SET active = 0 WHERE user_id = ?", (user_id,))
        conn.execute(
            "UPDATE plans SET active = 1 WHERE user_id = ? AND id = ?",
            (user_id, plan_id),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def get_active_plan(user_id: int, path: Optional[str] = None) -> Optional[dict]:
    """The user's active plan row, or None if none is flagged (legacy users)."""
    conn = connect(path)
    try:
        row = conn.execute(
            f"SELECT {_PLAN_COLUMNS} FROM plans WHERE user_id = ? AND active = 1 "
            "ORDER BY created DESC",
            (user_id,),
        ).fetchone()
        return _plan_row(row) if row else None
    finally:
        conn.close()


def add_plan_workout(
    plan_id: int,
    user_id: int,
    date: str,
    name: str,
    type: str,
    duration_s: int,
    tss: float,
    zwo_or_segments: str,
    variant: Optional[str] = None,
    origin: Optional[str] = None,
    export_ftp: Optional[float] = None,
    path: Optional[str] = None,
    *,
    adjustment_id: Optional[int] = None,
    adjustment_state: Optional[str] = None,
    adjustment_source_id: Optional[int] = None,
) -> int:
    conn = connect(path)
    try:
        cur = conn.execute(
            """
            INSERT INTO plan_workouts
              (plan_id, user_id, date, name, type, duration_s, tss,
               zwo_or_segments, variant, origin, export_ftp,
               adjustment_id, adjustment_state, adjustment_source_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (plan_id, user_id, date, name, type, int(duration_s), float(tss),
             zwo_or_segments, variant, origin,
             float(export_ftp) if export_ftp else None,
             adjustment_id, adjustment_state, adjustment_source_id),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def get_plan(user_id: int, plan_id: int, path: Optional[str] = None) -> Optional[dict]:
    conn = connect(path)
    try:
        row = conn.execute(
            f"SELECT {_PLAN_COLUMNS} FROM plans WHERE user_id = ? AND id = ?",
            (user_id, plan_id),
        ).fetchone()
        return _plan_row(row) if row else None
    finally:
        conn.close()


def list_plans(user_id: int, path: Optional[str] = None) -> List[dict]:
    conn = connect(path)
    try:
        rows = conn.execute(
            f"SELECT {_PLAN_COLUMNS} FROM plans WHERE user_id = ? "
            "ORDER BY created DESC",
            (user_id,),
        ).fetchall()
        return [_plan_row(r) for r in rows]
    finally:
        conn.close()


def _plan_workout_row(r: sqlite3.Row, include_zwo: bool = False) -> dict:
    d = {
        "id": r["id"],
        "plan_id": r["plan_id"],
        "date": r["date"],
        "name": r["name"],
        "type": r["type"],
        "duration_s": r["duration_s"],
        "tss": r["tss"],
        "completed_activity_id": r["completed_activity_id"],
        "completed_date": r["completed_date"],
        "adapted": r["adapted"],
        "adapted_at": r["adapted_at"],
        "prev_name": r["prev_name"],
        "prev_type": r["prev_type"],
        "prev_duration_s": r["prev_duration_s"],
        "prev_tss": r["prev_tss"],
        "rpe": r["rpe"],
        "variant": r["variant"],
        "compliance": r["compliance"],
        "effective_ftp": r["effective_ftp"],
        "feedback_applied": bool(r["feedback_applied"]),
        "feedback_batch_id": r["feedback_batch_id"],
        "origin": r["origin"],
        "export_ftp": r["export_ftp"],
        "adjustment_id": r["adjustment_id"],
        "adjustment_state": r["adjustment_state"],
        "adjustment_source_id": r["adjustment_source_id"],
    }
    if include_zwo:
        d["zwo_or_segments"] = r["zwo_or_segments"]
    return d


def plan_workouts_for_plan(
    user_id: int, plan_id: int, include_zwo: bool = False, path: Optional[str] = None
) -> List[dict]:
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT * FROM plan_workouts WHERE user_id = ? AND plan_id = ? "
            "ORDER BY date ASC",
            (user_id, plan_id),
        ).fetchall()
        return [_plan_workout_row(r, include_zwo) for r in rows]
    finally:
        conn.close()


def plan_workout_dates(
    user_id: int, plan_id: int, start_date: str, end_date: str,
    path: Optional[str] = None,
) -> List[str]:
    """Distinct dates ONE plan has a workout on, within an inclusive range.

    Just the dates: this answers "which days does this plan ride?", which is
    what race handling needs to place post-race recovery days, without
    inflating a single stored .zwo. Scoped to a plan rather than a user
    because the generator's own view is - a second, overlapping plan's rows
    are days this plan never scheduled.
    """
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT DISTINCT date FROM plan_workouts WHERE user_id = ? "
            "AND plan_id = ? AND date >= ? AND date <= ? ORDER BY date ASC",
            (user_id, plan_id, start_date, end_date),
        ).fetchall()
        return [r["date"] for r in rows]
    finally:
        conn.close()


def plan_workouts_for_month(
    user_id: int, year: int, month: int, path: Optional[str] = None
) -> List[dict]:
    prefix = f"{int(year):04d}-{int(month):02d}-"
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT * FROM plan_workouts WHERE user_id = ? AND date LIKE ? "
            "ORDER BY date ASC",
            (user_id, prefix + "%"),
        ).fetchall()
        return [_plan_workout_row(r) for r in rows]
    finally:
        conn.close()


def plan_workouts_in_range(
    user_id: int, start_date: str, end_date: str, path: Optional[str] = None
) -> List[dict]:
    """Plan workouts with ``start_date <= date <= end_date``, user-scoped.

    Dates are stored as ISO 'YYYY-MM-DD' text, so a lexicographic BETWEEN is
    the same as a calendar comparison.
    """
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT * FROM plan_workouts WHERE user_id = ? "
            "AND date >= ? AND date <= ? ORDER BY date ASC, id ASC",
            (user_id, start_date, end_date),
        ).fetchall()
        return [_plan_workout_row(r) for r in rows]
    finally:
        conn.close()


def get_plan_workout(
    user_id: int, workout_id: int, path: Optional[str] = None,
    *, conn: Optional[sqlite3.Connection] = None,
) -> Optional[dict]:
    owned = conn is None
    if owned:
        conn = connect(path)
    try:
        row = conn.execute(
            "SELECT * FROM plan_workouts WHERE user_id = ? AND id = ?",
            (user_id, workout_id),
        ).fetchone()
        return _plan_workout_row(row, include_zwo=True) if row else None
    finally:
        if owned:
            conn.close()


def delete_plan(
    user_id: int, plan_id: int, path: Optional[str] = None
) -> Optional[Dict[str, int]]:
    """Delete a plan and its workouts, user-scoped.

    Returns {"workouts": n, "plans": 1} on success, or None if the plan does not
    exist for this user (so the caller can 404). Deletes plan_workouts first,
    then the plans row, in one transaction. Deleting the ACTIVE plan promotes
    the most recently created survivor, so a user who had an active plan still
    has one afterwards (unless that was their last plan).
    """
    conn = connect(path)
    try:
        exists = conn.execute(
            "SELECT active FROM plans WHERE user_id = ? AND id = ?",
            (user_id, plan_id),
        ).fetchone()
        if exists is None:
            return None
        was_active = bool(exists["active"])
        wcur = conn.execute(
            "DELETE FROM plan_workouts WHERE user_id = ? AND plan_id = ?",
            (user_id, plan_id),
        )
        pcur = conn.execute(
            "DELETE FROM plans WHERE user_id = ? AND id = ?",
            (user_id, plan_id),
        )
        if was_active:
            successor = conn.execute(
                # id DESC breaks the tie when two plans share a `created`
                # timestamp, so promotion is deterministic.
                "SELECT id FROM plans WHERE user_id = ? "
                "ORDER BY created DESC, id DESC LIMIT 1",
                (user_id,),
            ).fetchone()
            if successor is not None:
                conn.execute(
                    "UPDATE plans SET active = 1 WHERE user_id = ? AND id = ?",
                    (user_id, successor["id"]),
                )
        conn.commit()
        return {"workouts": wcur.rowcount, "plans": pcur.rowcount}
    finally:
        conn.close()


# ------------------------------------------------- workout completion state
def incomplete_plan_workouts_up_to(
    user_id: int, date_iso: str, path: Optional[str] = None
) -> List[dict]:
    """Not-yet-completed plan workouts dated on or before `date_iso`."""
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT * FROM plan_workouts WHERE user_id = ? AND date <= ? "
            "AND completed_activity_id IS NULL ORDER BY date ASC",
            (user_id, date_iso),
        ).fetchall()
        return [_plan_workout_row(r, include_zwo=True) for r in rows]
    finally:
        conn.close()


def completed_activity_ids(user_id: int, path: Optional[str] = None) -> set:
    """Activity ids already linked to any completed persisted workout."""
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT completed_activity_id FROM plan_workouts "
            "WHERE user_id = ? AND completed_activity_id IS NOT NULL "
            "UNION SELECT completed_activity_id FROM standalone_workouts "
            "WHERE user_id = ? AND completed_activity_id IS NOT NULL",
            (user_id, user_id),
        ).fetchall()
        return {r[0] for r in rows}
    finally:
        conn.close()


def mark_plan_workout_completed(
    user_id: int,
    workout_id: int,
    activity_id: int,
    completed_date: str,
    compliance: Optional[float] = None,
    effective_ftp: Optional[float] = None,
    path: Optional[str] = None,
) -> bool:
    conn = connect(path)
    try:
        cur = conn.execute(
            "UPDATE plan_workouts SET completed_activity_id=?, completed_date=?, "
            "compliance=?, effective_ftp=? "
            "WHERE user_id = ? AND id = ? AND completed_activity_id IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM plan_workouts "
            "WHERE user_id=? AND completed_activity_id=?) "
            "AND NOT EXISTS (SELECT 1 FROM standalone_workouts "
            "WHERE user_id=? AND completed_activity_id=?)",
            (
                activity_id, completed_date, compliance, effective_ftp,
                user_id, workout_id, user_id, activity_id, user_id, activity_id,
            ),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def set_plan_workout_completion(
    user_id: int, workout_id: int, completed: bool,
    path: Optional[str] = None,
) -> str:
    """Set completion state; incomplete clears all completion evidence."""
    workout = get_plan_workout(user_id, workout_id, path)
    if workout is None:
        return "not_found"
    if completed:
        if workout.get("completed_activity_id") is not None:
            return "already_completed"
        return "incomplete"
    if workout.get("completed_activity_id") is None:
        return "already_incomplete"
    if workout.get("feedback_batch_id") is not None:
        rollback_feedback_for_workout(user_id, "plan", workout_id, path)
    conn = connect(path)
    try:
        cur = conn.execute(
            "UPDATE plan_workouts SET completed_activity_id=NULL, completed_date=NULL, "
            "compliance=NULL, effective_ftp=NULL, rpe=NULL, feedback_applied=0, "
            "feedback_batch_id=NULL WHERE user_id=? AND id=?",
            (user_id, workout_id),
        )
        conn.commit()
        return "incomplete" if cur.rowcount else "conflict"
    finally:
        conn.close()


def set_plan_workout_rpe(
    user_id: int, workout_id: int, rpe: int, path: Optional[str] = None,
    *, conn: Optional[sqlite3.Connection] = None,
) -> bool:
    """Set (or overwrite) the perceived-exertion grade of a completed workout.

    Scoped to the user and to workouts that have been completed; returns True
    when a row was updated.
    """
    owned = conn is None
    if owned:
        conn = connect(path)
    try:
        cur = conn.execute(
            "UPDATE plan_workouts SET rpe = ? "
            "WHERE user_id = ? AND id = ? AND completed_activity_id IS NOT NULL",
            (int(rpe), user_id, workout_id),
        )
        if owned:
            conn.commit()
        return cur.rowcount > 0
    finally:
        if owned:
            conn.close()


# ------------------------------------------------ standalone exported workouts
def _standalone_row(row: sqlite3.Row, include_zwo: bool = False) -> dict:
    out = {
        "id": row["id"],
        "scheduled_date": row["scheduled_date"],
        "name": row["name"],
        "type": row["type"],
        "duration_s": row["duration_s"],
        "tss": row["tss"],
        "export_ftp": row["export_ftp"],
        "completed_activity_id": row["completed_activity_id"],
        "completed_date": row["completed_date"],
        "rpe": row["rpe"],
        "compliance": row["compliance"],
        "effective_ftp": row["effective_ftp"],
        "feedback_applied": bool(row["feedback_applied"]),
        "feedback_batch_id": row["feedback_batch_id"],
    }
    if include_zwo:
        out["zwo"] = row["zwo"]
    return out


def add_standalone_workout(
    user_id: int, export_key: str, scheduled_date: str, name: str, type: str,
    duration_s: int, tss: float, zwo: str, export_ftp: float,
    path: Optional[str] = None,
) -> int:
    """Persist an exported one-off workout, idempotently by export_key."""
    conn = connect(path)
    try:
        conn.execute(
            "INSERT OR IGNORE INTO standalone_workouts "
            "(user_id,export_key,scheduled_date,name,type,duration_s,tss,zwo,"
            " export_ftp,created) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (user_id, export_key, scheduled_date, name, type, int(duration_s),
             float(tss), zwo, float(export_ftp), utc_now().isoformat()),
        )
        row = conn.execute(
            "SELECT id FROM standalone_workouts WHERE user_id=? AND export_key=?",
            (user_id, export_key),
        ).fetchone()
        conn.commit()
        return int(row["id"])
    finally:
        conn.close()


def standalone_workouts_on_date(
    user_id: int, date_iso: str, path: Optional[str] = None,
    include_zwo: bool = False,
) -> List[dict]:
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT * FROM standalone_workouts WHERE user_id=? AND scheduled_date=? "
            "ORDER BY id", (user_id, date_iso),
        ).fetchall()
        return [_standalone_row(r, include_zwo) for r in rows]
    finally:
        conn.close()


def incomplete_standalone_workouts_up_to(
    user_id: int, date_iso: str, path: Optional[str] = None,
) -> List[dict]:
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT * FROM standalone_workouts WHERE user_id=? "
            "AND scheduled_date<=? AND completed_activity_id IS NULL "
            "ORDER BY scheduled_date,id", (user_id, date_iso),
        ).fetchall()
        return [_standalone_row(r, True) for r in rows]
    finally:
        conn.close()


def mark_standalone_completed(
    user_id: int, workout_id: int, activity_id: int, completed_date: str,
    compliance: Optional[float], effective_ftp: Optional[float],
    path: Optional[str] = None,
) -> bool:
    conn = connect(path)
    try:
        cur = conn.execute(
            "UPDATE standalone_workouts SET completed_activity_id=?,completed_date=?,"
            "compliance=?,effective_ftp=? WHERE user_id=? AND id=? "
            "AND completed_activity_id IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM plan_workouts "
            "WHERE user_id=? AND completed_activity_id=?) "
            "AND NOT EXISTS (SELECT 1 FROM standalone_workouts "
            "WHERE user_id=? AND completed_activity_id=?)",
            (
                activity_id, completed_date, compliance, effective_ftp,
                user_id, workout_id, user_id, activity_id, user_id, activity_id,
            ),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def all_standalone_workouts(
    user_id: int, path: Optional[str] = None,
) -> List[dict]:
    """Every one-off workout this rider has exported, oldest first.

    The export manifest needs the whole set, not a window: a one-off .zwo is
    written straight to the Zwift folder at generate time and nothing has ever
    removed it, so deciding what to prune means looking at all of them.
    """
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT * FROM standalone_workouts WHERE user_id=? "
            "ORDER BY scheduled_date,id", (user_id,),
        ).fetchall()
        return [_standalone_row(r) for r in rows]
    finally:
        conn.close()


def standalone_workouts_for_month(
    user_id: int, year: int, month: int, path: Optional[str] = None,
) -> List[dict]:
    prefix = f"{int(year):04d}-{int(month):02d}"
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT * FROM standalone_workouts WHERE user_id=? "
            "AND scheduled_date LIKE ? ORDER BY scheduled_date,id",
            (user_id, prefix + "%"),
        ).fetchall()
        return [_standalone_row(r) for r in rows]
    finally:
        conn.close()


def standalone_workouts_in_range(
    user_id: int, start_date: str, end_date: str, path: Optional[str] = None
) -> List[dict]:
    """One-off workouts scheduled within [start_date, end_date], user-scoped."""
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT * FROM standalone_workouts WHERE user_id=? "
            "AND scheduled_date >= ? AND scheduled_date <= ? "
            "ORDER BY scheduled_date ASC, id ASC",
            (user_id, start_date, end_date),
        ).fetchall()
        return [_standalone_row(r) for r in rows]
    finally:
        conn.close()


def completed_workouts_for_ratings(
    conn: sqlite3.Connection, user_id: int, *, pending_only: bool,
) -> Iterator[dict]:
    """Read links and plan verification inputs in bulk, plan first as in resolve_rpe_target."""
    unrated = " AND rpe IS NULL" if pending_only else ""
    for row in conn.execute(
        "SELECT 'plan' AS kind, id, date AS scheduled_date, name, type, "
        "completed_activity_id, rpe, date, completed_date, duration_s, "
        "zwo_or_segments, export_ftp FROM plan_workouts "
        f"WHERE user_id=? AND completed_activity_id IS NOT NULL{unrated} ORDER BY id",
        (user_id,),
    ):
        yield dict(row)
    for row in conn.execute(
        "SELECT 'standalone' AS kind, id, scheduled_date, name, type, "
        "completed_activity_id, rpe, zwo AS zwo_or_segments FROM standalone_workouts "
        f"WHERE user_id=? AND completed_activity_id IS NOT NULL{unrated} ORDER BY id",
        (user_id,),
    ):
        yield dict(row)


def pending_ratings(
    user_id: int, path: Optional[str] = None, *,
    verify_plan: Optional[Callable] = None,
) -> List[dict]:
    """Completed workouts that still require a perceived-effort rating."""
    conn = connect(path)
    try:
        pending = []
        for row in completed_workouts_for_ratings(conn, user_id, pending_only=True):
            if row["kind"] == "plan" and verify_plan is not None:
                if not verify_plan(user_id, row, conn=conn):
                    continue
            pending.append({k: row[k] for k in ("kind", "id", "scheduled_date", "name", "type")})
        return sorted(pending, key=lambda item: (item["scheduled_date"], item["id"]))
    finally:
        conn.close()


def set_standalone_rpe(
    user_id: int, workout_id: int, rpe: int, path: Optional[str] = None,
    *, conn: Optional[sqlite3.Connection] = None,
) -> bool:
    owned = conn is None
    if owned:
        conn = connect(path)
    try:
        cur = conn.execute(
            "UPDATE standalone_workouts SET rpe=? "
            "WHERE user_id=? AND id=? "
            "AND completed_activity_id IS NOT NULL",
            (int(rpe), user_id, workout_id),
        )
        if owned:
            conn.commit()
        return cur.rowcount > 0
    finally:
        if owned:
            conn.close()


def set_activity_distance(
    user_id: int, activity_id: int, distance_m: float, path: Optional[str] = None,
) -> bool:
    """Set an activity's distance.

    Used to carry a distance onto a ride recorded in-app, which has no distance
    of its own: the BLE trainer reports power, not wheel travel. Scoped to the
    user; returns True when a row was updated.
    """
    conn = connect(path)
    try:
        cur = conn.execute(
            "UPDATE activities SET distance_m=? WHERE user_id=? AND id=?",
            (float(distance_m), user_id, activity_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def set_activity_rpe(
    user_id: int, activity_id: int, rpe: int, path: Optional[str] = None,
    *, conn: Optional[sqlite3.Connection] = None,
) -> bool:
    """Set a subjective perceived-exertion rating directly on an activity.

    Used only for rides not matched to a verified plan/standalone workout;
    matched rides route their rating through the workout. Scoped to the user; returns True when a row was updated.
    """
    owned = conn is None
    if owned:
        conn = connect(path)
    try:
        cur = conn.execute(
            "UPDATE activities SET rpe=? WHERE user_id=? AND id=?",
            (int(rpe), user_id, activity_id),
        )
        if owned:
            conn.commit()
        return cur.rowcount > 0
    finally:
        if owned:
            conn.close()


def linked_workout_for_activity(
    user_id: int, activity_id: int, path: Optional[str] = None,
) -> Optional[dict]:
    """The plan/standalone workout this activity completes, if any.

    Returns {"kind","id","name","rpe"} for the workout whose
    completed_activity_id is this activity (plan checked first), else None.
    Verification/eligibility is decided by the caller.
    """
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT id, name, rpe FROM plan_workouts "
            "WHERE user_id=? AND completed_activity_id=? LIMIT 1",
            (user_id, activity_id),
        ).fetchone()
        if row:
            return {"kind": "plan", "id": row["id"], "name": row["name"],
                    "rpe": row["rpe"]}
        row = conn.execute(
            "SELECT id, name, rpe FROM standalone_workouts "
            "WHERE user_id=? AND completed_activity_id=? LIMIT 1",
            (user_id, activity_id),
        ).fetchone()
        if row:
            return {"kind": "standalone", "id": row["id"], "name": row["name"],
                    "rpe": row["rpe"]}
        return None
    finally:
        conn.close()


def get_standalone_workout(
    user_id: int, workout_id: int, path: Optional[str] = None,
    *, conn: Optional[sqlite3.Connection] = None,
) -> Optional[dict]:
    owned = conn is None
    if owned:
        conn = connect(path)
    try:
        row = conn.execute(
            "SELECT * FROM standalone_workouts WHERE user_id=? AND id=?",
            (user_id, workout_id),
        ).fetchone()
        return _standalone_row(row, True) if row else None
    finally:
        if owned:
            conn.close()


def unused_feedback_evidence(
    user_id: int, since_date: str, path: Optional[str] = None,
) -> List[dict]:
    conn = connect(path)
    try:
        rows = conn.execute(
            # zwo travels with the evidence so the feedback loop can read how
            # much time in zone was actually prescribed (see
            # importer._neutral_rpe) without a second query per workout.
            "SELECT 'plan' AS kind,id,completed_date,type,rpe,compliance,"
            "effective_ftp,zwo_or_segments AS zwo "
            "FROM plan_workouts WHERE user_id=? AND completed_date>=? "
            "AND rpe IS NOT NULL AND feedback_batch_id IS NULL AND type IN "
            "('threshold','sweet_spot','vo2max') AND compliance IS NOT NULL "
            "AND effective_ftp IS NOT NULL UNION ALL "
            "SELECT 'standalone',id,completed_date,type,rpe,compliance,effective_ftp,zwo "
            "FROM standalone_workouts WHERE user_id=? AND completed_date>=? "
            "AND rpe IS NOT NULL AND feedback_batch_id IS NULL "
            "AND type IN "
            "('threshold','sweet_spot','vo2max') AND compliance IS NOT NULL "
            "AND effective_ftp IS NOT NULL ORDER BY completed_date,id",
            (user_id, since_date, user_id, since_date),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _feedback_evidence_is_current(
    conn: sqlite3.Connection, user_id: int, evidence: List[dict],
) -> bool:
    """Ensure every proposed evidence row is still unconsumed and unchanged."""
    if not isinstance(evidence, list) or not evidence:
        return False
    tables = {"plan": "plan_workouts", "standalone": "standalone_workouts"}
    seen: set[tuple[str, int]] = set()
    for item in evidence:
        if not isinstance(item, dict):
            return False
        kind = item.get("kind")
        workout_id = item.get("id")
        rpe = item.get("rpe")
        if (
            not isinstance(kind, str) or kind not in tables
            or type(workout_id) is not int or workout_id < 1
            or type(rpe) is not int or not 1 <= rpe <= 10
            or (kind, workout_id) in seen
        ):
            return False
        seen.add((kind, workout_id))
        row = conn.execute(
            f"SELECT rpe,feedback_batch_id FROM {tables[kind]} "
            "WHERE user_id=? AND id=?",
            (user_id, workout_id),
        ).fetchone()
        if (
            row is None or row["rpe"] != rpe
            or row["feedback_batch_id"] is not None
        ):
            return False
    return True


def _consume_evidence(
    conn: sqlite3.Connection, user_id: int, batch_id: int, evidence: List[dict]
) -> bool:
    """Attach each still-matching, unconsumed rating to `batch_id`."""
    tables = {"plan": "plan_workouts", "standalone": "standalone_workouts"}
    for item in evidence:
        table = tables[item["kind"]]
        updated = conn.execute(
            f"UPDATE {table} SET feedback_applied=1,feedback_batch_id=? "
            "WHERE user_id=? AND id=? AND rpe=? AND feedback_batch_id IS NULL",
            (batch_id, user_id, item["id"], item["rpe"]),
        )
        if updated.rowcount != 1:
            return False
    return True


def record_ftp_suggestion(
    user_id: int, ftp_date: str, current_ftp: float,
    suggested_ftp: Optional[float], evidence: List[dict],
    summary: Optional[List[dict]] = None,
    path: Optional[str] = None,
) -> Optional[int]:
    """Consume evidence WITHOUT touching any FTP, recording what it implies.

    It writes a reversible batch (delta 0.0 - there is nothing to reverse, because no FTP
    row was changed) so a corrected rating releases this evidence through the
    existing rollback path, and files the implied number as a suggestion the
    rider can accept or dismiss. ``suggested_ftp`` of None (or a value equal to
    the current FTP) consumes the evidence with nothing to show for it, which
    is the honest outcome when the evidence implies no change.

    Returns the suggestion id, or None when there was no suggestion to file.
    """
    conn = connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        if not _feedback_evidence_is_current(conn, user_id, evidence):
            conn.rollback()
            return None
        cur = conn.execute(
            "INSERT INTO ftp_feedback_batches(user_id,ftp_date,delta,created) "
            "VALUES (?,?,0.0,?)",
            (user_id, ftp_date, utc_now().isoformat()),
        )
        batch_id = int(cur.lastrowid)
        if not _consume_evidence(conn, user_id, batch_id, evidence):
            conn.rollback()
            return None
        suggestion_id = None
        if suggested_ftp is not None and abs(
            float(suggested_ftp) - float(current_ftp)
        ) >= 0.1:
            # One live suggestion per rider: newer evidence supersedes the
            # older proposal rather than queueing a second banner.
            conn.execute(
                "UPDATE ftp_suggestions SET status='superseded',resolved=? "
                "WHERE user_id=? AND status='pending'",
                (utc_now().isoformat(), user_id),
            )
            cur = conn.execute(
                "INSERT INTO ftp_suggestions(user_id,batch_id,current_ftp,"
                "suggested_ftp,workouts,evidence,status,created) "
                "VALUES (?,?,?,?,?,?,'pending',?)",
                (
                    user_id, batch_id, float(current_ftp), float(suggested_ftp),
                    len(evidence), json.dumps(summary or []),
                    utc_now().isoformat(),
                ),
            )
            suggestion_id = int(cur.lastrowid)
        conn.commit()
        return suggestion_id
    finally:
        conn.close()


def _suggestion_row(row: sqlite3.Row) -> dict:
    out = dict(row)
    try:
        out["evidence"] = json.loads(out.get("evidence") or "[]")
    except (TypeError, ValueError):
        out["evidence"] = []
    return out


def pending_ftp_suggestion(
    user_id: int, path: Optional[str] = None
) -> Optional[dict]:
    """The rider's live weekly FTP suggestion, if any."""
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT * FROM ftp_suggestions "
            f"WHERE user_id=? AND {_ACTIONABLE_SUGGESTION} "
            "ORDER BY id DESC LIMIT 1",
            (user_id,),
        ).fetchone()
        return _suggestion_row(row) if row else None
    finally:
        conn.close()


def pending_ftp_suggestion_by_id(
    user_id: int, suggestion_id: int, path: Optional[str] = None
) -> Optional[dict]:
    """Return one of this rider's still-pending weekly FTP suggestions."""
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT * FROM ftp_suggestions WHERE id=? AND user_id=? "
            f"AND {_ACTIONABLE_SUGGESTION}",
            (suggestion_id, user_id),
        ).fetchone()
        return _suggestion_row(row) if row else None
    finally:
        conn.close()


def resolve_ftp_suggestion(
    user_id: int, suggestion_id: int, status: str, path: Optional[str] = None
) -> Optional[dict]:
    """Close a pending suggestion as rejected, dismissed or superseded.

    Returns the row as closed, or None, with nothing written, when it was not
    this user's or was already resolved: the guarded UPDATE is the only check,
    so of two competing resolutions the first to commit stands. The evidence
    stays consumed either way - a dismissed suggestion must not come straight
    back from the same workouts.

    "accepted" is not a status this can set. Only ``set_rider_ftp`` accepts,
    in the transaction that applies the FTP.
    """
    if status not in ("rejected", "dismissed", "superseded"):
        return None
    conn = connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "UPDATE ftp_suggestions SET status=?,resolved=? "
            "WHERE id=? AND user_id=? AND status='pending'",
            (status, utc_now().isoformat(), suggestion_id, user_id),
        ).rowcount != 1:
            conn.rollback()
            return None
        row = conn.execute(
            "SELECT * FROM ftp_suggestions WHERE id=?", (suggestion_id,)
        ).fetchone()
        conn.commit()
        return _suggestion_row(row)
    finally:
        conn.close()


def rollback_feedback_for_workout(
    user_id: int, kind: str, workout_id: int, path: Optional[str] = None,
    *, conn: Optional[sqlite3.Connection] = None,
) -> bool:
    """Release the evidence of the batch containing a workout.

    Correcting a rating never changes FTP (#540, owner decision A). Batches
    applied before that stepped an estimated ``ftp_history`` row; undoing one
    used to step it back, which wrote a stale estimate after a ramp test had
    replaced it, retired the pending suggestion and restarted the weekly clock
    with no FTP change at all. Now the batch is only marked unapplied and its
    ratings are free to feed the weekly check again: no ``ftp_history`` write,
    no ``ftp_checks`` reset, and no weekly suggestion touched. The one
    suggestion this does retract is a legacy per-workout RPE suggestion filed
    FROM this batch's ratings, which the correction has just invalidated.
    """
    table = "plan_workouts" if kind == "plan" else "standalone_workouts"
    owned = conn is None
    if owned:
        conn = connect(path)
    try:
        row = conn.execute(
            f"SELECT feedback_batch_id FROM {table} WHERE user_id=? AND id=?",
            (user_id, workout_id),
        ).fetchone()
        batch_id = row["feedback_batch_id"] if row else None
        if batch_id is None:
            return False
        batch = conn.execute(
            "SELECT * FROM ftp_feedback_batches WHERE id=? AND user_id=? AND applied=1",
            (batch_id, user_id),
        ).fetchone()
        if not batch:
            return False
        conn.execute(
            "UPDATE ftp_feedback_batches SET applied=0 WHERE id=? AND user_id=?",
            (batch_id, user_id),
        )
        for evidence_table in ("plan_workouts", "standalone_workouts"):
            conn.execute(
                f"UPDATE {evidence_table} SET feedback_applied=0,feedback_batch_id=NULL "
                "WHERE user_id=? AND feedback_batch_id=?", (user_id, batch_id),
            )
        conn.execute(
            "UPDATE ftp_suggestions SET status='retracted',resolved=? "
            "WHERE user_id=? AND batch_id=? AND source='rpe' AND status='pending'",
            (utc_now().isoformat(), user_id, batch_id),
        )
        if owned:
            conn.commit()
        return True
    finally:
        if owned:
            conn.close()


def _ftp_check_row(row: sqlite3.Row) -> dict:
    out = dict(row)
    for key in ("reasons", "signals"):
        try:
            out[key] = json.loads(out.get(key) or "[]")
        except (TypeError, ValueError):
            out[key] = []
    try:
        out["rpe_feedback"] = json.loads(out.get("rpe_feedback") or "null")
    except (TypeError, ValueError):
        out["rpe_feedback"] = None
    out["low_confidence"] = bool(out.get("low_confidence"))
    out["dismissed"] = bool(out.get("dismissed"))
    return out


def record_ftp_check(
    user_id: int, *, expected_latest_id: Optional[int],
    current_ftp: float, estimate_ftp: Optional[float], proposed_ftp: float,
    direction: str, confidence: float, low_confidence: bool,
    reasons: List[str], signals: List[dict],
    rides: int = 0, checked: Optional[_dt.datetime] = None,
    rpe_feedback: Optional[dict] = None,
    path: Optional[str] = None,
) -> Optional[dict]:
    """Record one weekly FTP check and, for an up/down result, its suggestion.

    The suggestion goes through the ordinary ``ftp_suggestions`` lifecycle
    (accept writes the manual override, dismiss changes nothing), so a weekly
    check never moves FTP on its own. One live suggestion per rider: every
    check supersedes whatever was pending, unchanged included - the newest
    check is the current answer, and an older proposal is stale the moment it
    disagrees. Older check notices are retired so only the newest one shows.

    ``expected_latest_id`` is ``latest_ftp_check_id`` as read before the
    estimate began (None: the rider had no rows). A different latest row now
    means FTP changed, or another check landed, while this one was being
    computed: nothing is written and None is returned. It has no default so
    that no caller can skip the comparison by accident.
    """
    if direction not in ("up", "down", "unchanged"):
        raise ValueError(f"bad FTP check direction {direction!r}")
    for value in (current_ftp, proposed_ftp):
        if not math.isfinite(float(value)) or float(value) <= 0:
            raise ValueError(f"bad FTP {value!r}")
    when = (checked or utc_now()).isoformat()
    conn = connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        if _latest_ftp_check_id(conn, user_id) != expected_latest_id:
            conn.rollback()
            return None
        conn.execute(
            "UPDATE ftp_checks SET dismissed=1 WHERE user_id=? AND dismissed=0",
            (user_id,),
        )
        conn.execute(
            "UPDATE ftp_suggestions SET status='superseded',resolved=? "
            "WHERE user_id=? AND status='pending'",
            (when, user_id),
        )
        suggestion_id = None
        if direction != "unchanged":
            cur = conn.execute(
                "INSERT INTO ftp_suggestions(user_id,batch_id,current_ftp,"
                "suggested_ftp,workouts,evidence,status,created,source) "
                "VALUES (?,NULL,?,?,?,?,'pending',?,'weekly')",
                (
                    user_id, float(current_ftp), float(proposed_ftp), int(rides),
                    json.dumps([{"reason": r} for r in reasons]), when,
                ),
            )
            suggestion_id = int(cur.lastrowid)
        cur = conn.execute(
            "INSERT INTO ftp_checks(user_id,checked,kind,current_ftp,estimate_ftp,"
            "proposed_ftp,direction,confidence,low_confidence,reasons,signals,"
            "source,suggestion_id,rpe_feedback) "
            "VALUES (?,?,'check',?,?,?,?,?,?,?,?,'weekly',?,?)",
            (
                user_id, when, float(current_ftp),
                None if estimate_ftp is None else float(estimate_ftp),
                float(proposed_ftp), direction, float(confidence),
                1 if low_confidence else 0, json.dumps(list(reasons)),
                json.dumps(list(signals)), suggestion_id,
                None if rpe_feedback is None else json.dumps(rpe_feedback),
            ),
        )
        check_id = int(cur.lastrowid)
        row = conn.execute(
            "SELECT * FROM ftp_checks WHERE id=?", (check_id,)
        ).fetchone()
        conn.commit()
        return _ftp_check_row(row)
    finally:
        conn.close()


def _record_ftp_change(
    conn: sqlite3.Connection, user_id: int, ftp: float, source: str,
    stamp: str,
) -> int:
    """Inside the caller's transaction: FTP changed, so restart the clock.

    Whatever the last check proposed, and any pending suggestion at all, was
    judged against an FTP the rider is no longer on - accepting it now would
    apply a step from the wrong base - so it is retired with the notice.
    """
    value = float(ftp)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"bad FTP {ftp!r}")
    conn.execute(
        "UPDATE ftp_checks SET dismissed=1 WHERE user_id=? AND dismissed=0",
        (user_id,),
    )
    conn.execute(
        "UPDATE ftp_suggestions SET status='superseded',resolved=? "
        "WHERE user_id=? AND status='pending'",
        (stamp, user_id),
    )
    cur = conn.execute(
        "INSERT INTO ftp_checks(user_id,checked,kind,current_ftp,proposed_ftp,"
        "direction,source,dismissed) VALUES (?,?,'reset',?,?,'set',?,1)",
        (user_id, stamp, value, value, source),
    )
    return int(cur.lastrowid)


def record_ftp_clock_reset(
    user_id: int, ftp: float, source: str,
    when: Optional[_dt.datetime] = None, path: Optional[str] = None,
) -> int:
    """The training FTP changed: restart the weekly clock.

    Every path that changes FTP comes here: a manual entry or reset, setup,
    the confirm prompt, an accepted suggestion and an accepted ramp test.
    Nothing changes FTP automatically (#540, owner decision A).
    """
    stamp = (when or utc_now()).isoformat()
    conn = connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row_id = _record_ftp_change(conn, user_id, ftp, source, stamp)
        conn.commit()
        return row_id
    finally:
        conn.close()


def _latest_ftp_check_id(conn: sqlite3.Connection, user_id: int) -> Optional[int]:
    return conn.execute(
        "SELECT MAX(id) FROM ftp_checks WHERE user_id=?", (user_id,)
    ).fetchone()[0]


def latest_ftp_check_id(user_id: int, path: Optional[str] = None) -> Optional[int]:
    """Id of the newest ftp_checks row of either kind, or None without one.

    What ``record_ftp_check`` compares against; ids are never reused.
    """
    conn = connect(path)
    try:
        return _latest_ftp_check_id(conn, user_id)
    finally:
        conn.close()


def latest_ftp_check(
    user_id: int, kind: Optional[str] = None, path: Optional[str] = None
) -> Optional[dict]:
    """The newest ftp_checks row (of ``kind``, if given), or None."""
    conn = connect(path)
    try:
        if kind is None:
            row = conn.execute(
                "SELECT * FROM ftp_checks WHERE user_id=? ORDER BY id DESC LIMIT 1",
                (user_id,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM ftp_checks WHERE user_id=? AND kind=? "
                "ORDER BY id DESC LIMIT 1",
                (user_id, kind),
            ).fetchone()
        return _ftp_check_row(row) if row else None
    finally:
        conn.close()


def ftp_checks_list(
    user_id: int, since: Optional[str] = None, path: Optional[str] = None
) -> List[dict]:
    """Weekly checks (not resets), oldest first, optionally from ``since``."""
    conn = connect(path)
    try:
        sql = "SELECT * FROM ftp_checks WHERE user_id=? AND kind='check'"
        args: list = [user_id]
        if since:
            sql += " AND checked >= ?"
            args.append(since)
        rows = conn.execute(sql + " ORDER BY id", args).fetchall()
        return [_ftp_check_row(r) for r in rows]
    finally:
        conn.close()


def dismiss_ftp_check(
    user_id: int, check_id: int, path: Optional[str] = None
) -> bool:
    """Hide a check notice; a still-pending suggestion from it is dismissed too."""
    conn = connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT suggestion_id FROM ftp_checks WHERE id=? AND user_id=? "
            "AND dismissed=0",
            (check_id, user_id),
        ).fetchone()
        if row is None:
            conn.rollback()
            return False
        conn.execute(
            "UPDATE ftp_checks SET dismissed=1 WHERE id=? AND user_id=?",
            (check_id, user_id),
        )
        if row["suggestion_id"] is not None:
            conn.execute(
                "UPDATE ftp_suggestions SET status='dismissed',resolved=? "
                "WHERE id=? AND user_id=? AND status='pending'",
                (utc_now().isoformat(), row["suggestion_id"], user_id),
            )
        conn.commit()
        return True
    finally:
        conn.close()


def dismiss_ftp_checks_for_suggestion(
    user_id: int, suggestion_id: int, path: Optional[str] = None
) -> None:
    """The rider resolved a weekly suggestion elsewhere; retire its notice."""
    conn = connect(path)
    try:
        conn.execute(
            "UPDATE ftp_checks SET dismissed=1 WHERE user_id=? AND suggestion_id=?",
            (user_id, suggestion_id),
        )
        conn.commit()
    finally:
        conn.close()


def activity_start_time(
    user_id: int, activity_id: int, path: Optional[str] = None
) -> Optional[str]:
    """One activity's stored (UTC) start_time, without loading its streams.

    Callers that only need the ride's instant - to convert it to the rider's
    local date, say - would otherwise pay for the whole activity row.
    """
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT start_time FROM activities WHERE user_id = ? AND id = ?",
            (user_id, activity_id),
        ).fetchone()
        if row is None:
            return None
        return row["start_time"] if activity_is_visible(user_id, row["start_time"], path) else None
    finally:
        conn.close()


def activities_on_date(
    user_id: int, date_iso: str, path: Optional[str] = None
) -> List[dict]:
    """Activity summaries whose start_time falls on the given date."""
    conn = connect(path)
    try:
        rows = conn.execute(
            f"SELECT {_ACTIVITY_SUMMARY_COLUMNS} FROM activities "
            f"WHERE user_id = ? AND {_NOT_DUPLICATE} "
            "ORDER BY start_time ASC", (user_id,)
        ).fetchall()
        settings = get_user_settings(user_id, path)
        if not settings.get("history_start_date"):
            return [
                _row_summary(r) for r in rows
                if isinstance(r["start_time"], str)
                and r["start_time"].startswith(date_iso)
            ]
        visible = _visible_rows(conn, user_id, rows)
        return [
            _row_summary(r) for r in visible
            if (parse_naive(r["start_time"]) is not None and
                to_user_timezone(parse_naive(r["start_time"]), settings.get("timezone"))
                .date().isoformat() == date_iso)
        ]
    finally:
        conn.close()


def activities_between(
    user_id: int, start_iso: str, end_iso: str, path: Optional[str] = None
) -> List[dict]:
    """Activity summaries on rider-local dates in the inclusive range."""
    conn = connect(path)
    try:
        rows = conn.execute(
            f"SELECT {_ACTIVITY_SUMMARY_COLUMNS} FROM activities "
            f"WHERE user_id = ? AND {_NOT_DUPLICATE} "
            "ORDER BY start_time ASC", (user_id,)
        ).fetchall()
        settings = get_user_settings(user_id, path)
        visible = _visible_rows(conn, user_id, rows)
        result = []
        for row in visible:
            started = parse_naive(row["start_time"])
            if started is None:
                continue
            try:
                date = to_user_timezone(started, settings.get("timezone")).date().isoformat()
            except (OverflowError, OSError, ValueError):
                # Matchers cannot use an instant without a representable local date.
                continue
            if start_iso <= date <= end_iso:
                result.append(_row_summary(row))
        return result
    finally:
        conn.close()


# --------------------------------------------------------- plan adaptation
def adaptable_plan_workouts(
    user_id: int, after_date: str, up_to_date: str, path: Optional[str] = None
) -> List[dict]:
    """Future, not-completed, never-adapted plan workouts in (after, up_to]."""
    conn = connect(path)
    try:
        rows = conn.execute(
            # A row an OOTO adjustment owns is off limits WHILE that adjustment
            # is live - not for the life of the plan. Once it is reverted,
            # dismissed or retired the row is an ordinary adaptable row again.
            "SELECT * FROM plan_workouts WHERE user_id = ? AND date > ? "
            "AND date <= ? AND completed_activity_id IS NULL "
            "AND adapted IS NULL AND (adjustment_id IS NULL OR adjustment_id "
            f"NOT IN ({_LIVE_ADJUSTMENT_SQL})) ORDER BY date ASC",
            (user_id, after_date, up_to_date, user_id),
        ).fetchall()
        return [_plan_workout_row(r, include_zwo=True) for r in rows]
    finally:
        conn.close()


def update_plan_workout_content(
    user_id: int,
    workout_id: int,
    name: str,
    type: str,
    duration_s: int,
    tss: float,
    zwo_or_segments: str,
    adapted: str,
    adapted_at: str,
    variant: Optional[str] = None,
    export_ftp: Optional[float] = None,
    path: Optional[str] = None,
) -> bool:
    """Rewrite an (unadapted) workout's prescription; records the adaptation.

    The ``adapted IS NULL`` guard is what makes adaptation once-only and stops
    plateau/overreach adjustments from stacking - do not relax it. Whole-plan
    recomputation uses ``replace_plan_workout_content`` instead, which has the
    opposite contract (it may claim an already-adapted row).

    ``export_ftp`` is restamped with the content: it describes the FTP the new
    fractions were written for, so leaving the old one behind would leave the
    completion matcher checking fitted wattage against an FTP that no longer
    belongs to the prescription stored beside it.

    The ``prev_*`` snapshot is what lets the calendar say "was X, now Y" about
    an adapted day, since the adaptation overwrites the prescription in place.
    """
    conn = connect(path)
    try:
        cur = conn.execute(
            # SQLite evaluates every right-hand side against the pre-update
            # row, so prev_* captures the outgoing prescription in the same
            # statement that replaces it - no SELECT-then-UPDATE race window
            # where a concurrent writer could land between the two.
            "UPDATE plan_workouts SET prev_name = name, prev_type = type, "
            "prev_duration_s = duration_s, prev_tss = tss, "
            "name = ?, type = ?, duration_s = ?, "
            "tss = ?, zwo_or_segments = ?, adapted = ?, adapted_at = ?, "
            "variant = ?, export_ftp = ? "
            "WHERE user_id = ? AND id = ? AND adapted IS NULL",
            (name, type, int(duration_s), float(tss), zwo_or_segments,
             adapted, adapted_at, variant,
             float(export_ftp) if export_ftp else None, user_id, workout_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def replace_plan_workout_content(
    user_id: int,
    workout_id: int,
    name: str,
    type: str,
    duration_s: int,
    tss: float,
    zwo_or_segments: str,
    after_date: str,
    variant: Optional[str] = None,
    export_ftp: Optional[float] = None,
    path: Optional[str] = None,
) -> bool:
    """Overwrite a generated, future, not-completed workout from a recomputation.

    Counterpart to ``update_plan_workout_content``: that one is adapt.py's
    once-only patch, this one is whole-plan reflow, which is a pure function of
    the recipe and therefore safe to run any number of times. The guard here is
    about ownership (generated + future + not ridden), not about a budget.

    Claiming a row CLEARS ``adapted``/``adapted_at`` and the ``prev_*``
    snapshot - the recomputed content replaces whatever adapt.py had put there,
    and the row's one-shot adaptation budget is handed back. Leaving the
    snapshot behind would leave the calendar pointing a "was..." arrow at a
    prescription this content never replaced. See prescribe/reflow.py for why.

    ``export_ftp`` is restamped with the content, for the same reason as in
    ``update_plan_workout_content``: it must keep describing the fractions it
    is stored next to.
    """
    conn = connect(path)
    try:
        cur = conn.execute(
            "UPDATE plan_workouts SET name = ?, type = ?, duration_s = ?, "
            "tss = ?, zwo_or_segments = ?, variant = ?, export_ftp = ?, "
            "adapted = NULL, adapted_at = NULL, prev_name = NULL, "
            "prev_type = NULL, prev_duration_s = NULL, prev_tss = NULL "
            "WHERE user_id = ? AND id = ? AND origin = 'generated' "
            "AND completed_activity_id IS NULL AND date > ?",
            (name, type, int(duration_s), float(tss), zwo_or_segments, variant,
             float(export_ftp) if export_ftp else None,
             user_id, workout_id, after_date),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def delete_generated_plan_workout(
    user_id: int, workout_id: int, after_date: str, path: Optional[str] = None
) -> bool:
    """Drop a generated, future, not-completed workout (reflow's delete arm)."""
    conn = connect(path)
    try:
        cur = conn.execute(
            "DELETE FROM plan_workouts WHERE user_id = ? AND id = ? "
            "AND origin = 'generated' AND completed_activity_id IS NULL "
            "AND date > ?",
            (user_id, workout_id, after_date),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def upcoming_adapted_counts(
    user_id: int, after_date: str, path: Optional[str] = None
) -> Dict[str, int]:
    """Count of future adapted workouts per adaptation kind."""
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT adapted, COUNT(*) AS n FROM plan_workouts "
            "WHERE user_id = ? AND date > ? AND adapted IS NOT NULL "
            "GROUP BY adapted",
            (user_id, after_date),
        ).fetchall()
        return {r["adapted"]: r["n"] for r in rows}
    finally:
        conn.close()


# ------------------------------------------------------------ race results
def replace_race_results(
    user_id: int, source: str, results: List[dict], path: Optional[str] = None
) -> int:
    """Replace the user's cached race results for a source. Returns row count."""
    conn = connect(path)
    try:
        # Preserve any ZwiftPower event id already stored for a race so a later
        # refresh whose incoming row omits it (auth payloads vary) never clobbers
        # it with NULL; incoming ids still win and backfill rows that lacked one.
        prior_zid = {
            (row["event_date"], row["event_title"]): row["zp_event_id"]
            for row in conn.execute(
                "SELECT event_date, event_title, zp_event_id FROM race_results "
                "WHERE user_id = ? AND source = ?",
                (user_id, source),
            )
        }
        conn.execute(
            "DELETE FROM race_results WHERE user_id = ? AND source = ?",
            (user_id, source),
        )
        for r in results:
            zp_event_id = r.get("zp_event_id") or prior_zid.get(
                (r["event_date"], r["event_title"])
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO race_results
                  (user_id, source, event_date, event_title, position, category,
                   activity_id, duration_s, avg_power, avg_hr, max_hr, weight_kg,
                   np, if_, power_json, source_type, distance_km, zp_event_id,
                   fetched_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id, source, r["event_date"], r["event_title"],
                    r.get("position"), r.get("category"), r.get("activity_id"),
                    r.get("duration_s"), r.get("avg_power"), r.get("avg_hr"),
                    r.get("max_hr"), r.get("weight_kg"), r.get("np"), r.get("if_"),
                    json.dumps(r.get("power") or {}), r.get("source_type"),
                    r.get("distance_km"), zp_event_id, r["fetched_at"],
                ),
            )
        conn.commit()
        return len(results)
    finally:
        conn.close()


def delete_race_results(
    user_id: int, source: str, path: Optional[str] = None
) -> int:
    """Delete a user's cached results of one source. Returns rows removed."""
    conn = connect(path)
    try:
        cur = conn.execute(
            "DELETE FROM race_results WHERE user_id = ? AND source = ?",
            (user_id, source),
        )
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def count_race_results(
    user_id: int, source: str, path: Optional[str] = None
) -> int:
    conn = connect(path)
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM race_results WHERE user_id = ? AND source = ?",
            (user_id, source),
        ).fetchone()[0]
    finally:
        conn.close()


def list_race_results(user_id: int, path: Optional[str] = None) -> List[dict]:
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT * FROM race_results WHERE user_id = ? ORDER BY event_date DESC",
            (user_id,),
        ).fetchall()
        out = []
        for r in rows:
            if r["activity_id"] and activity_start_time(user_id, r["activity_id"], path) is None:
                continue
            d = dict(r)
            try:
                d["power"] = json.loads(d.pop("power_json") or "{}")
            except ValueError:
                d["power"] = {}
            out.append(d)
        return out
    finally:
        conn.close()


def _race_result_row(row) -> dict:
    """A race_results row as a dict, with power_json decoded into ``power``."""
    d = dict(row)
    try:
        d["power"] = json.loads(d.pop("power_json") or "{}")
    except ValueError:
        d["power"] = {}
    return d


def race_results_on_date(
    user_id: int, date_iso: str, path: Optional[str] = None
) -> List[dict]:
    """Cached race results (any source) for this user on one date.

    Used to resolve a planned ``race_dates`` row against the past results
    cached from ZwiftPower/local heuristics at read time - see
    ``races.match_result_for_race_date``. Resolving a whole calendar's worth
    of planned races goes through ``race_results_on_dates`` instead, so the
    render costs one query rather than one per race.
    """
    return race_results_on_dates(user_id, [date_iso], path).get(date_iso, [])


def race_results_on_dates(
    user_id: int, dates: Sequence[str], path: Optional[str] = None
) -> Dict[str, List[dict]]:
    """Cached race results for this user on any of ``dates``, grouped by date.

    Each date's list keeps ``id ASC`` order, which the read-time matcher in
    ``races`` relies on as its final, deterministic tie-break.
    """
    wanted = sorted({d for d in dates if d})
    if not wanted:
        return {}
    out: Dict[str, List[dict]] = {}
    conn = connect(path)
    try:
        # Chunked so a rider with an implausibly long race list can still
        # never exceed SQLite's bound-parameter ceiling.
        for start in range(0, len(wanted), 400):
            chunk = wanted[start:start + 400]
            placeholders = ",".join("?" * len(chunk))
            rows = conn.execute(
                "SELECT * FROM race_results WHERE user_id = ? "
                f"AND event_date IN ({placeholders}) ORDER BY id ASC",
                (user_id, *chunk),
            ).fetchall()
            for r in rows:
                d = _race_result_row(r)
                out.setdefault(d["event_date"], []).append(d)
    finally:
        conn.close()
    return out


def save_race_sync(
    user_id: int,
    rider_id: Optional[str],
    source: Optional[str],
    error: Optional[str],
    bests: Optional[dict] = None,
    last_refresh: Optional[str] = None,
    auth_failed: bool = False,
    path: Optional[str] = None,
) -> None:
    conn = connect(path)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO race_sync "
            "(user_id, rider_id, last_refresh, source, error, bests_json, "
            " auth_failed) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                user_id, rider_id,
                last_refresh or utc_now().isoformat(timespec="seconds"),
                source, error, json.dumps(bests or {}), int(bool(auth_failed)),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def clear_race_auth_failure(user_id: int, path: Optional[str] = None) -> None:
    """Re-arm authenticated fetching (e.g. after new credentials are saved)."""
    conn = connect(path)
    try:
        conn.execute(
            "UPDATE race_sync SET auth_failed = 0 WHERE user_id = ?", (user_id,)
        )
        conn.commit()
    finally:
        conn.close()


def get_race_sync(user_id: int, path: Optional[str] = None) -> Optional[dict]:
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT * FROM race_sync WHERE user_id = ?", (user_id,)
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["bests"] = json.loads(d.pop("bests_json") or "{}")
        except ValueError:
            d["bests"] = {}
        return d
    finally:
        conn.close()


# -------------------------------------------------- out-of-office (OOTO)
def add_ooto_range(
    user_id: int, start_date: str, end_date: str, note: Optional[str] = None,
    path: Optional[str] = None,
) -> int:
    """Add an out-of-office date range (inclusive). start<=end is enforced."""
    if end_date < start_date:
        start_date, end_date = end_date, start_date
    conn = connect(path)
    try:
        cur = conn.execute(
            "INSERT INTO ooto_ranges (user_id, start_date, end_date, note, created) "
            "VALUES (?, ?, ?, ?, ?)",
            (user_id, start_date, end_date, note or None,
             utc_now().isoformat(timespec="seconds")),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def list_ooto_ranges(user_id: int, path: Optional[str] = None) -> List[dict]:
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT id, start_date, end_date, note FROM ooto_ranges "
            "WHERE user_id = ? ORDER BY start_date ASC",
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def delete_ooto_range(user_id: int, ooto_id: int, path: Optional[str] = None) -> bool:
    """Delete an OOTO range and UNDO every adjustment it caused.

    A trip that is called off has to leave no trace: an applied adjustment is
    reverted here, not merely marked historical. Without this the cancelled key
    workout stayed cancelled and unexported forever, the displaced easy session
    stayed destroyed, and every affected row was permanently invisible to
    nightly reflow and to adaptation.

    Runs under ``BEGIN IMMEDIATE`` for the same reason ``apply_ooto_adjustment``
    does: the revert touches several rows and a half-applied revert is a
    corrupted plan.
    """
    conn = connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        now = utc_now().isoformat(timespec="seconds")
        conn.execute(
            "UPDATE ooto_adjustments SET status = 'stale', resolved = ? "
            "WHERE user_id = ? AND ooto_id = ? AND status = 'pending'",
            (now, user_id, ooto_id),
        )
        applied = conn.execute(
            "SELECT id, proposal_json FROM ooto_adjustments "
            "WHERE user_id = ? AND ooto_id = ? AND status = 'applied'",
            (user_id, ooto_id),
        ).fetchall()
        for row in applied:
            _revert_ooto_adjustment(conn, user_id, row["id"], row["proposal_json"])
            conn.execute(
                "UPDATE ooto_adjustments SET status = 'reverted', resolved = ? "
                "WHERE user_id = ? AND id = ?",
                (now, user_id, row["id"]),
            )
        cur = conn.execute(
            "DELETE FROM ooto_ranges WHERE user_id = ? AND id = ?",
            (user_id, ooto_id),
        )
        conn.commit()
        return cur.rowcount > 0
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def ooto_range_revert_orphans(
    user_id: int, ooto_id: int, path: Optional[str] = None,
) -> List[dict]:
    """The .zwo files ``delete_ooto_range`` is about to orphan, as (date, name).

    MUST be read before the delete, never after. A .zwo is named after
    date + name, and the export manifest is built from STORED rows, so the
    moment the revert has run there is nothing left in the database that
    remembers the file:

    * a ``rescheduled`` row is DELETED by the revert, taking the only record of
      its filename with it;
    * a ``rebalanced`` row has its original name restored over the top of the
      re-dosed one.

    Either way the file survives in the rider's Zwift folder and now
    contradicts the restored plan - a phantom threshold session sitting on a
    day the plan says is easy. Both states are covered here deliberately:
    filtering to one of them is exactly the bug this replaced.

    A COMPLETED row is excluded, because the revert leaves it alone: its row
    keeps that date and that name, so its .zwo still describes a session the
    plan holds. Pruning it would delete a live workout's file.
    """
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT w.date AS date, w.name AS name FROM plan_workouts w "
            "JOIN ooto_adjustments a ON a.id = w.adjustment_id "
            "WHERE w.user_id = ? AND a.user_id = ? AND a.ooto_id = ? "
            "AND a.status = 'applied' "
            "AND w.adjustment_state IN ('rescheduled', 'rebalanced') "
            "AND w.completed_activity_id IS NULL",
            (user_id, user_id, ooto_id),
        ).fetchall()
        return [{"date": r["date"], "name": r["name"]} for r in rows]
    finally:
        conn.close()


def ooto_covers(user_id: int, date_iso: str, path: Optional[str] = None) -> bool:
    """True if the given date falls within any of the user's OOTO ranges."""
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT 1 FROM ooto_ranges WHERE user_id = ? "
            "AND start_date <= ? AND end_date >= ? LIMIT 1",
            (user_id, date_iso, date_iso),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def _ooto_adjustment_row(row: sqlite3.Row) -> dict:
    d = dict(row)
    try:
        parsed = json.loads(d.pop("proposal_json") or "{}")
    except (ValueError, TypeError):
        parsed = {}
    d["proposal"] = parsed if isinstance(parsed, dict) else {}
    return d


def create_ooto_adjustment(
    user_id: int, plan_id: int, ooto_id: int,
    start_date: str, end_date: str, proposal: dict,
    path: Optional[str] = None,
) -> int:
    """Persist a confirmation-required OOTO adjustment proposal."""
    conn = connect(path)
    try:
        cur = conn.execute(
            "INSERT INTO ooto_adjustments "
            "(user_id, plan_id, ooto_id, start_date, end_date, proposal_json, created) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_id, plan_id, ooto_id, start_date, end_date,
             json.dumps(proposal, separators=(",", ":")),
             utc_now().isoformat(timespec="seconds")),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def get_ooto_adjustment(
    user_id: int, adjustment_id: int, path: Optional[str] = None,
) -> Optional[dict]:
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT * FROM ooto_adjustments WHERE user_id = ? AND id = ?",
            (user_id, adjustment_id),
        ).fetchone()
        return _ooto_adjustment_row(row) if row else None
    finally:
        conn.close()


def list_pending_ooto_adjustments(
    user_id: int, path: Optional[str] = None,
) -> List[dict]:
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT * FROM ooto_adjustments "
            "WHERE user_id = ? AND status = 'pending' "
            "ORDER BY created DESC, id DESC",
            (user_id,),
        ).fetchall()
        return [_ooto_adjustment_row(r) for r in rows]
    finally:
        conn.close()


def set_ooto_adjustment_status(
    user_id: int, adjustment_id: int, status: str,
    selected_option: Optional[str] = None,
    path: Optional[str] = None,
) -> bool:
    """Resolve or dismiss a proposal without applying schedule mutations."""
    if status not in ("pending", "dismissed", "stale"):
        raise ValueError("invalid OOTO adjustment status")
    conn = connect(path)
    try:
        cur = conn.execute(
            "UPDATE ooto_adjustments SET status = ?, selected_option = ?, "
            "resolved = ? WHERE user_id = ? AND id = ? AND status = 'pending'",
            (status, selected_option,
             utc_now().isoformat(timespec="seconds") if status != "pending" else None,
             user_id, adjustment_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def _adjustment_fingerprint(row: sqlite3.Row) -> str:
    keys = (
        "id", "plan_id", "date", "name", "type", "duration_s", "tss",
        "zwo_or_segments", "completed_activity_id", "completed_date", "adapted",
        "adapted_at", "rpe", "variant", "compliance", "effective_ftp",
        "feedback_applied", "feedback_batch_id", "origin", "export_ftp",
        "adjustment_id", "adjustment_state", "adjustment_source_id",
    )
    values = dict(row)
    normalized = {key: values.get(key) for key in keys}
    normalized["feedback_applied"] = int(bool(normalized["feedback_applied"]))
    payload = json.dumps(normalized, sort_keys=True, separators=(",", ":"),
                         default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# The rebalance dose rules, re-stated here so the WRITE side enforces them
# instead of trusting whatever the stored proposal says. Kept byte-identical to
# prescribe/ooto_adjust.DOSE_STEP / HARD_TYPES; db must not import prescribe
# (prescribe imports db), and test_ooto_adjust asserts the two never drift.
_OOTO_DOSE_STEP = {"endurance": "tempo"}
_OOTO_HARD_TYPES = frozenset({"vo2max", "threshold", "sweet_spot", "sprint"})


def _ooto_action_permitted(
    action: dict, source: sqlite3.Row, target: sqlite3.Row,
) -> bool:
    """Does this stored action stay inside the rules the proposal promised?

    The fingerprints prove the ROWS have not changed since the proposal was
    built; they prove nothing about the proposal itself. Everything the apply
    is about to write is therefore re-derived from the stored rows here rather
    than taken on trust, so a proposal that has been tampered with cannot write
    something ``evaluate_ooto`` would never have produced - a rebalance that
    turns an endurance ride into a vo2max session, or a reschedule that grows
    the target week past its budget.
    """
    if str(action.get("mode") or "reschedule") == "rebalance":
        expected = _OOTO_DOSE_STEP.get(str(target["type"] or "").lower())
        return (
            expected is not None
            and expected not in _OOTO_HARD_TYPES
            and action.get("new_type") == expected
            and action.get("new_variant") == "classic"
            and int(action.get("duration_s") or 0) == int(target["duration_s"])
        )
    # Reschedule keeps the moved session's own duration, so the target week
    # changes by (source - target). Anything positive would grow a week past
    # hours_per_week * 60 - the invariant `_compatible` protects at proposal
    # time and this protects at write time.
    return int(source["duration_s"]) <= int(target["duration_s"])


_REVERT_KEYS = ("name", "type", "duration_s", "tss", "zwo_or_segments",
                "variant", "export_ftp", "origin")


def _revert_snapshot(row: sqlite3.Row) -> dict:
    """The fields a revert has to put back, for a row apply overwrites."""
    values = dict(row)
    snapshot = {key: values.get(key) for key in _REVERT_KEYS}
    snapshot["id"] = values.get("id")
    return snapshot


def _revert_ooto_adjustment(
    conn: sqlite3.Connection, user_id: int, adjustment_id: int,
    proposal_json: Optional[str],
) -> None:
    """Put the plan back the way it was before ``adjustment_id`` was applied.

    Caller owns the transaction. Three row shapes exist and each unwinds
    differently:

    * ``rescheduled`` rows were INSERTED by the apply, so they are deleted.
    * ``rebalanced`` rows had their prescription rewritten in place, so the
      snapshot the apply stored alongside the proposal is written back.
    * ``ooto_canceled`` / ``displaced`` rows were only tombstoned, so clearing
      the adjustment columns is the whole revert.

    ONE ROW IS EXEMPT FROM ALL OF THAT: a row the rider has since RIDDEN. A
    completed row is a record of what happened, not a prescription that is
    still up for revision, so the revert never rewrites and never deletes it -
    it only clears the adjustment columns, which is what hands the row back to
    reflow and adaptation. Restoring a ``rebalanced`` row's old prescription
    under its completion would attach a tempo ride to a Zone 2 session that was
    never done, and completion matching gates on work/recovery contrast, so the
    mismatch can mint a wrong ``effective_ftp``. Deleting a completed
    ``rescheduled`` row would be worse still: the rider's activity would lose
    its plan row outright. This is deliberately NOT a staleness gate - the
    revert stays unconditional in every other respect (see
    ``delete_ooto_range``), because refusing to revert leaves the trip deleted
    and the plan still adjusted.
    """
    try:
        proposal = json.loads(proposal_json or "{}")
    except (ValueError, TypeError):
        proposal = {}
    snapshots = proposal.get("applied_revert") if isinstance(proposal, dict) else None
    for snapshot in snapshots or ():
        if not isinstance(snapshot, dict) or snapshot.get("id") is None:
            continue
        conn.execute(
            "UPDATE plan_workouts SET name = ?, type = ?, duration_s = ?, "
            "tss = ?, zwo_or_segments = ?, variant = ?, export_ftp = ?, "
            "origin = ? WHERE user_id = ? AND id = ? AND adjustment_id = ? "
            "AND completed_activity_id IS NULL",
            (*(snapshot.get(key) for key in _REVERT_KEYS),
             user_id, int(snapshot["id"]), adjustment_id),
        )
    conn.execute(
        "DELETE FROM plan_workouts WHERE user_id = ? AND adjustment_id = ? "
        "AND adjustment_state = 'rescheduled' AND completed_activity_id IS NULL",
        (user_id, adjustment_id),
    )
    conn.execute(
        "UPDATE plan_workouts SET adjustment_id = NULL, "
        "adjustment_state = NULL, adjustment_source_id = NULL "
        "WHERE user_id = ? AND adjustment_id = ?",
        (user_id, adjustment_id),
    )


# An adjustment is LIVE while it is applied. Reflow and adaptation step over
# the rows it owns for exactly that long - not, as before, for the life of the
# plan. Reverting, dismissing or retiring the adjustment hands the rows straight
# back to the generator.
_LIVE_ADJUSTMENT_SQL = (
    "SELECT id FROM ooto_adjustments WHERE user_id = ? AND status = 'applied'"
)


def live_ooto_adjustment_ids(user_id: int, path: Optional[str] = None) -> set:
    """Ids of the adjustments whose plan rows are currently off limits."""
    conn = connect(path)
    try:
        return {r["id"] for r in conn.execute(_LIVE_ADJUSTMENT_SQL, (user_id,))}
    finally:
        conn.close()


def retire_elapsed_ooto_adjustments(
    user_id: int, today: Optional[str] = None, path: Optional[str] = None,
) -> int:
    """Retire applied adjustments whose every touched row is in the past.

    This is what stops the reflow/adaptation exclusion outliving the trip that
    caused it. Retirement is deliberately not a revert: the rows it touched are
    history by then and rewriting history would be wrong. It only ends the
    exclusion, and it waits until no touched row is still upcoming so that no
    future date can be handed back to the generator while the rider is still
    counting on the adjustment.
    """
    today = today or utc_now().date().isoformat()
    conn = connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE ooto_adjustments SET status = 'retired', resolved = ? "
            "WHERE user_id = ? AND status = 'applied' AND NOT EXISTS ("
            "  SELECT 1 FROM plan_workouts w WHERE w.user_id = ooto_adjustments.user_id"
            "  AND w.adjustment_id = ooto_adjustments.id AND w.date >= ?)",
            (utc_now().isoformat(timespec="seconds"), user_id, today),
        )
        conn.commit()
        return cur.rowcount
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def apply_ooto_adjustment(
    user_id: int, adjustment_id: int, option_kind: str,
    path: Optional[str] = None, now: Optional[_dt.date] = None,
) -> dict:
    """Apply one stored proposal atomically, rejecting stale inputs."""
    conn = connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        adjustment = conn.execute(
            "SELECT * FROM ooto_adjustments WHERE user_id = ? AND id = ?",
            (user_id, adjustment_id),
        ).fetchone()
        if adjustment is None:
            conn.rollback()
            return {"status": "not_found"}
        if adjustment["status"] != "pending":
            conn.rollback()
            # Distinct from "applied": a double-submit must not read as a fresh
            # application, or the caller re-runs the export sync (and tells the
            # rider it just did something) for a row it did not touch.
            return {
                "status": "already_resolved",
                "resolution": adjustment["status"],
                "selected_option": adjustment["selected_option"],
            }
        ooto = conn.execute(
            "SELECT 1 FROM ooto_ranges WHERE user_id = ? AND id = ?",
            (user_id, adjustment["ooto_id"]),
        ).fetchone()
        if ooto is None:
            conn.execute(
                "UPDATE ooto_adjustments SET status = 'stale', resolved = ? "
                "WHERE user_id = ? AND id = ?",
                (utc_now().isoformat(timespec="seconds"), user_id, adjustment_id),
            )
            conn.commit()
            return {"status": "stale"}

        try:
            proposal = json.loads(adjustment["proposal_json"] or "{}")
        except (ValueError, TypeError):
            proposal = {}
        options = {
            str(option.get("kind")): option
            for option in proposal.get("options", [])
            if isinstance(option, dict) and option.get("kind")
        }
        option = options.get(option_kind)
        if option is None:
            conn.rollback()
            return {"status": "invalid_option"}

        actions = option.get("actions") or []
        rows: dict[int, sqlite3.Row] = {}
        today = (now or utc_now().date()).isoformat()
        for action in actions:
            if not isinstance(action, dict):
                conn.rollback()
                return {"status": "invalid_proposal"}
            for key in ("source_id", "target_id"):
                try:
                    row_id = int(action[key])
                except (KeyError, TypeError, ValueError):
                    conn.rollback()
                    return {"status": "invalid_proposal"}
                if row_id not in rows:
                    row = conn.execute(
                        "SELECT * FROM plan_workouts WHERE user_id = ? "
                        "AND plan_id = ? AND id = ?",
                        (user_id, adjustment["plan_id"], row_id),
                    ).fetchone()
                    if row is None:
                        conn.rollback()
                        return {"status": "stale"}
                    rows[row_id] = row
            source = rows[int(action["source_id"])]
            target = rows[int(action["target_id"])]
            if (_adjustment_fingerprint(source)
                    != action.get("expected_source_fingerprint")
                    or _adjustment_fingerprint(target)
                    != action.get("expected_target_fingerprint")):
                conn.execute(
                    "UPDATE ooto_adjustments SET status = 'stale', resolved = ? "
                    "WHERE user_id = ? AND id = ?",
                    (utc_now().isoformat(timespec="seconds"), user_id, adjustment_id),
                )
                conn.commit()
                return {"status": "stale"}
            if any(
                row["date"] <= today
                or row["completed_activity_id"] is not None
                or row["origin"] != "generated"
                or row["adapted"] is not None
                or row["adjustment_state"] is not None
                for row in (source, target)
            ):
                conn.execute(
                    "UPDATE ooto_adjustments SET status = 'stale', resolved = ? "
                    "WHERE user_id = ? AND id = ?",
                    (utc_now().isoformat(timespec="seconds"), user_id, adjustment_id),
                )
                conn.commit()
                return {"status": "stale"}
            target_ooto = conn.execute(
                "SELECT 1 FROM ooto_ranges WHERE user_id = ? "
                "AND start_date <= ? AND end_date >= ? LIMIT 1",
                (user_id, target["date"], target["date"]),
            ).fetchone()
            target_race = conn.execute(
                "SELECT 1 FROM race_dates WHERE user_id = ? AND date = ? LIMIT 1",
                (user_id, target["date"]),
            ).fetchone()
            if target_ooto is not None or target_race is not None:
                conn.execute(
                    "UPDATE ooto_adjustments SET status = 'stale', resolved = ? "
                    "WHERE user_id = ? AND id = ?",
                    (utc_now().isoformat(timespec="seconds"), user_id, adjustment_id),
                )
                conn.commit()
                return {"status": "stale"}
            if not _ooto_action_permitted(action, source, target):
                conn.rollback()
                return {"status": "invalid_proposal"}

        changed = 0
        revert: List[dict] = []
        renamed: List[dict] = []
        for action in actions:
            source_id = int(action["source_id"])
            target_id = int(action["target_id"])
            source = rows[source_id]
            target = rows[target_id]
            mode = str(action.get("mode") or "reschedule")
            if mode == "rebalance":
                # Rebalance moves nothing: the canceled key workout is left
                # exactly where it is (the OOTO range already keeps it out of
                # the export) and only the surviving easy day's DOSE changes.
                # duration_s is deliberately absent from this UPDATE - weekly
                # minutes must come out identical. The validation pass above
                # has already refused any action that disagreed about it.
                revert.append(_revert_snapshot(target))
                if action.get("new_name") != target["name"]:
                    # The .zwo is named after date+name, so a re-dosed session
                    # orphans its old file. The manifest is built from stored
                    # rows and cannot know the name that just went away, so the
                    # caller is told which files to prune.
                    renamed.append({"date": target["date"],
                                    "old_name": target["name"]})
                conn.execute(
                    "UPDATE plan_workouts SET name = ?, type = ?, tss = ?, "
                    "zwo_or_segments = ?, variant = ?, adjustment_id = ?, "
                    "adjustment_state = 'rebalanced', adjustment_source_id = ? "
                    "WHERE user_id = ? AND id = ?",
                    (action.get("new_name"), action.get("new_type"),
                     action.get("new_tss"), action.get("new_zwo"),
                     action.get("new_variant"), adjustment_id, source_id,
                     user_id, target_id),
                )
            else:
                conn.execute(
                    "UPDATE plan_workouts SET adjustment_id = ?, "
                    "adjustment_state = 'ooto_canceled' "
                    "WHERE user_id = ? AND id = ?",
                    (adjustment_id, user_id, source_id),
                )
                conn.execute(
                    "UPDATE plan_workouts SET adjustment_id = ?, "
                    "adjustment_state = 'displaced', "
                    "adjustment_source_id = ? WHERE user_id = ? AND id = ?",
                    (adjustment_id, source_id, user_id, target_id),
                )
                conn.execute(
                    "INSERT INTO plan_workouts "
                    "(plan_id, user_id, date, name, type, duration_s, tss, "
                    "zwo_or_segments, variant, origin, export_ftp, adjustment_id, "
                    "adjustment_state, adjustment_source_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'adjusted', ?, ?, "
                    "'rescheduled', ?)" ,
                    (source["plan_id"], user_id, target["date"], source["name"],
                     source["type"], source["duration_s"], source["tss"],
                     source["zwo_or_segments"], source["variant"],
                     source["export_ftp"], adjustment_id, source_id),
                )
            changed += 1

        # The snapshot of every row this apply overwrote rides along with the
        # proposal, so `delete_ooto_range` can put the prescription back
        # byte-for-byte. It doubles as the audit trail the migration comment
        # promises: the stored JSON now holds both the before and the after.
        if revert:
            proposal["applied_revert"] = revert
            conn.execute(
                "UPDATE ooto_adjustments SET proposal_json = ? "
                "WHERE user_id = ? AND id = ?",
                (json.dumps(proposal, separators=(",", ":"), default=str),
                 user_id, adjustment_id),
            )
        conn.execute(
            "UPDATE ooto_adjustments SET status = 'applied', selected_option = ?, "
            "resolved = ? WHERE user_id = ? AND id = ?",
            (option_kind, utc_now().isoformat(timespec="seconds"),
             user_id, adjustment_id),
        )
        conn.commit()
        return {"status": "applied", "changed": changed,
                "renamed": renamed, "selected_option": option_kind}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ------------------------------------------------------- race dates (intent)
# NOTE: these operate on `race_dates` (FUTURE races the plan bends around), not
# on `race_results` (PAST results cached from ZwiftPower). See the DDL comment.

RACE_PRIORITIES = ("A", "B")


def _clean_priority(priority: str) -> str:
    """Normalise a priority to 'A' or 'B'; anything unknown becomes 'B'.

    'B' is the safe default: it only nudges the two adjacent days, whereas a
    wrongly-inferred 'A' would rewrite three weeks of a rider's plan.
    """
    p = (priority or "").strip().upper()
    return p if p in RACE_PRIORITIES else "B"


def add_race_date(
    user_id: int, date: str, priority: str = "B", name: Optional[str] = None,
    duration_min: Optional[int] = None, path: Optional[str] = None,
) -> int:
    """Add a planned race. Returns the new row id."""
    conn = connect(path)
    try:
        cur = conn.execute(
            "INSERT INTO race_dates "
            "(user_id, date, priority, name, duration_min, created) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, date, _clean_priority(priority), (name or None),
             int(duration_min) if duration_min else None,
             utc_now().isoformat(timespec="seconds")),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def list_race_dates(user_id: int, path: Optional[str] = None) -> List[dict]:
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT id, date, priority, name, duration_min FROM race_dates "
            "WHERE user_id = ? ORDER BY date ASC, id ASC",
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def update_race_date(
    user_id: int, race_id: int, date: str, priority: str = "B",
    name: Optional[str] = None, duration_min: Optional[int] = None,
    path: Optional[str] = None,
) -> bool:
    """Rewrite a race. Returns False if it is not this user's race."""
    conn = connect(path)
    try:
        cur = conn.execute(
            "UPDATE race_dates SET date = ?, priority = ?, name = ?, "
            "duration_min = ? WHERE user_id = ? AND id = ?",
            (date, _clean_priority(priority), (name or None),
             int(duration_min) if duration_min else None, user_id, race_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def delete_race_date(user_id: int, race_id: int, path: Optional[str] = None) -> bool:
    conn = connect(path)
    try:
        cur = conn.execute(
            "DELETE FROM race_dates WHERE user_id = ? AND id = ?",
            (user_id, race_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def race_on(user_id: int, date_iso: str, path: Optional[str] = None) -> Optional[dict]:
    """The user's race on this date, or None. Earliest-added race wins a tie."""
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT id, date, priority, name, duration_min FROM race_dates "
            "WHERE user_id = ? AND date = ? ORDER BY id ASC LIMIT 1",
            (user_id, date_iso),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


# ------------------------------------------------------ rider profile
# Column order is the write order; ``computed_at`` is added by the writer.
RIDER_PROFILE_FIELDS = (
    "ftp", "weight_kg", "hr_max", "hr_max_source", "n_hr_activities",
    "cp", "wprime", "wprime_j_per_kg", "cp_w_per_kg",
    "peak_5s", "peak_60s", "peak_300s", "sprint_ratio", "vo2_ratio",
)


def save_rider_profile(
    user_id: int, values: dict, computed_at: Optional[str] = None,
    path: Optional[str] = None,
) -> None:
    """Store (or replace) a user's measured-capacity snapshot.

    ``values`` carries any subset of ``RIDER_PROFILE_FIELDS``; anything absent
    is stored as NULL, which reads back as "unmeasured".
    """
    cols = ", ".join(("user_id", "computed_at") + RIDER_PROFILE_FIELDS)
    marks = ", ".join(["?"] * (2 + len(RIDER_PROFILE_FIELDS)))
    row = [user_id, computed_at or utc_now().isoformat(timespec="seconds")]
    row.extend(values.get(f) for f in RIDER_PROFILE_FIELDS)
    conn = connect(path)
    try:
        conn.execute(
            f"INSERT OR REPLACE INTO rider_profile ({cols}) VALUES ({marks})",
            row,
        )
        conn.commit()
    finally:
        conn.close()


def get_rider_profile(user_id: int, path: Optional[str] = None) -> Optional[dict]:
    """A user's stored profile as a dict (with ``computed_at``), or None.

    None means "never computed" - not "no capacity". Callers prescribe the
    population constants in that case and the next sweep fills the row in.
    """
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT * FROM rider_profile WHERE user_id = ?", (user_id,)
        ).fetchone()
        if row is None:
            return None
        out = {f: row[f] for f in RIDER_PROFILE_FIELDS}
        out["computed_at"] = row["computed_at"]
        return out
    finally:
        conn.close()


def races_in_range(
    user_id: int, start_date: str, end_date: str, path: Optional[str] = None
) -> List[dict]:
    """The user's races within an inclusive date range."""
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT id, date, priority, name, duration_min FROM race_dates "
            "WHERE user_id = ? AND date >= ? AND date <= ? ORDER BY date ASC",
            (user_id, start_date, end_date),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ---------------------------------------------------------- scanned files
def seen_files(
    user_id: int, path: Optional[str] = None
) -> "Dict[str, tuple]":
    """Map of already-scanned file path -> (mtime, size) for a user.

    Lets a rescan skip files whose mtime+size are unchanged WITHOUT parsing.
    """
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT path, mtime, size FROM scanned_files WHERE user_id = ?",
            (user_id,),
        ).fetchall()
        return {r["path"]: (r["mtime"], r["size"]) for r in rows}
    finally:
        conn.close()


def record_scanned_file(
    user_id: int,
    file_path: str,
    mtime: float,
    size: int,
    path: Optional[str] = None,
) -> None:
    """Remember (or refresh) a scanned file's mtime+size so it is not reparsed."""
    conn = connect(path)
    try:
        conn.execute(
            "INSERT INTO scanned_files (user_id, path, mtime, size) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id, path) DO UPDATE SET "
            "mtime = excluded.mtime, size = excluded.size",
            (user_id, file_path, float(mtime), int(size)),
        )
        conn.commit()
    finally:
        conn.close()


def all_user_ids(path: Optional[str] = None) -> List[int]:
    """Every known user id (union of users, settings and activity owners).

    The union is defensive: per-user rows can outlive a users row, and the
    background scanner must still serve those accounts.
    """
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT id FROM users "
            "UNION SELECT user_id FROM user_settings "
            "UNION SELECT DISTINCT user_id FROM activities"
        ).fetchall()
        return sorted(r[0] for r in rows)
    finally:
        conn.close()
