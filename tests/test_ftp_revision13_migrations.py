"""#540 revision 13, R13.4: the retired RPE suggestions cannot be accepted.

Suggestions come only from the weekly check. A pending row the per-workout RPE
feedback left behind is superseded by the v43 migration, and - because a
migration alone is not a guard - no reader, writer, route or page treats a
suggestion as actionable unless a recorded weekly check filed it.
"""
import datetime as dt
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from wattracker import auth, config, db, ftp_check
from wattracker.ingest import importer
from wattracker.server import create_app
from wattracker.timeutil import parse_naive, utc_now

from test_ftp_revision10 import _day, client  # noqa: F401

PASSWORD = "password123"
OLD = "2026-12-01T08:00:00"
EVIDENCE = json.dumps([{"id": 7, "rpe": 9, "type": "threshold"}])
RESOLVED = ("accepted", "dismissed", "rejected", "retracted", "superseded")
# Every database this release can meet. "40-first-cut" ran 7fde46d, whose
# ftp_checks had no rpe_feedback column.
STARTING = ("39", "40-first-cut", "40", "41", "42")


def _rows(sql, args=()):
    conn = sqlite3.connect(config.db_path())
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def _insert_suggestion(uid, *, source="rpe", status="pending", suggested=228.0,
                       resolved=None, batch_id=None):
    conn = sqlite3.connect(config.db_path())
    try:
        row_id = conn.execute(
            "INSERT INTO ftp_suggestions(user_id,batch_id,current_ftp,"
            "suggested_ftp,workouts,evidence,status,created,resolved,source) "
            "VALUES (?,?,240,?,2,?,?,?,?,?)",
            (uid, batch_id, suggested, EVIDENCE, status, OLD, resolved, source),
        ).lastrowid
        conn.commit()
        return row_id
    finally:
        conn.close()


def _link_check(uid, suggestion_id):
    """A recorded weekly check pointing at ``suggestion_id``."""
    conn = sqlite3.connect(config.db_path())
    try:
        conn.execute(
            "INSERT INTO ftp_checks(user_id,checked,kind,current_ftp,"
            "proposed_ftp,direction,source,suggestion_id) "
            "VALUES (?,?,'check',240,228,'down','weekly',?)",
            (uid, OLD, suggestion_id),
        )
        conn.commit()
    finally:
        conn.close()


def _weekly_check(uid, proposed=247.0, checked=None):
    return db.record_ftp_check(
        uid, expected_latest_id=db.latest_ftp_check_id(uid), current_ftp=240,
        estimate_ftp=proposed, proposed_ftp=proposed,
        direction="up" if proposed > 240 else "down", confidence=0.7,
        low_confidence=False, reasons=[], signals=[], checked=checked)


def _state(uid):
    """What a refused or stale FTP operation must leave exactly as it was."""
    return {
        "training_ftp": importer.training_ftp(uid),
        "override": db.get_user_settings(uid).get("ftp"),
        "history": db.ftp_history_all(uid),
        "latest_check_id": db.latest_ftp_check_id(uid),
        "latest_reset": db.latest_ftp_check(uid, kind="reset"),
        "suggestions": _rows(
            "SELECT * FROM ftp_suggestions WHERE user_id=? ORDER BY id", (uid,)),
        "confirm_answered": db.ftp_confirm_answered(uid),
    }


def _downgrade(starting):
    """Take the current database back to the schema ``starting`` had."""
    conn = sqlite3.connect(config.db_path())
    try:
        version = int(starting.split("-")[0])
        if version <= 41:
            conn.execute("ALTER TABLE users DROP COLUMN ftp_confirm_answered")
        if starting == "40-first-cut":
            conn.execute("ALTER TABLE ftp_checks DROP COLUMN rpe_feedback")
        if version == 39:
            conn.execute("DROP TABLE ftp_checks")
            conn.execute("ALTER TABLE ftp_suggestions DROP COLUMN source")
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
    finally:
        conn.close()


def _legacy_database(starting):
    """A pre-v43 database: three riders, seeded, then downgraded.

    ``rider`` typed 240 W and has a pending RPE suggestion of 228 W with no HR
    behind it, plus one resolved suggestion of every kind. ``weekly`` has a
    pending weekly suggestion (not possible in v39, which had no checks).
    ``bare`` has an override with no history row.
    """
    db.init_db()
    ids = {}
    for name in ("rider", "weekly", "bare"):
        uid = db.create_user(name, auth.hash_password(PASSWORD))
        db.complete_onboarding(uid)
        db.set_user_ftp_override(uid, 240.0)
        ids[name] = uid
    for name in ("rider", "weekly"):
        db.add_ftp_entry(ids[name], "2026-11-20", 240.0, "manual")
    conn = sqlite3.connect(config.db_path())
    batch = conn.execute(
        "INSERT INTO ftp_feedback_batches(user_id,ftp_date,delta,created) "
        "VALUES (?,'2026-12-01',0.0,?)", (ids["rider"], OLD)).lastrowid
    conn.commit()
    conn.close()
    for status in RESOLVED:
        _insert_suggestion(ids["rider"], status=status, resolved=OLD)
    ids["legacy"] = _insert_suggestion(ids["rider"], batch_id=batch)
    if starting != "39":
        db.record_ftp_clock_reset(ids["rider"], 240.0, "manual",
                                  when=dt.datetime.fromisoformat(OLD))
        # The reset retires what is pending, so put the legacy row back.
        conn = sqlite3.connect(config.db_path())
        conn.execute("UPDATE ftp_suggestions SET status='pending',resolved=NULL "
                     "WHERE id=?", (ids["legacy"],))
        conn.commit()
        conn.close()
        ids["weekly_suggestion"] = _weekly_check(
            ids["weekly"], checked=dt.datetime.fromisoformat(OLD))["suggestion_id"]
    _downgrade(starting)
    return ids


_UNTOUCHED = {
    "suggestions": "SELECT id,user_id,batch_id,current_ftp,suggested_ftp,workouts,"
                   "evidence,created FROM ftp_suggestions ORDER BY id",
    "resolved": "SELECT id,status,resolved FROM ftp_suggestions "
                "WHERE resolved=? ORDER BY id",
    "overrides": "SELECT user_id,ftp FROM user_settings ORDER BY user_id",
    "history": "SELECT * FROM ftp_history WHERE date < ? ORDER BY user_id,date",
    "batches": "SELECT * FROM ftp_feedback_batches ORDER BY id",
}


def _untouched():
    args = {"resolved": (OLD,), "history": (_day(),)}
    return {k: _rows(sql, args.get(k, ())) for k, sql in _UNTOUCHED.items()}


def _dump():
    return {t: _rows(f"SELECT * FROM {t}") for t in (
        "users", "user_settings", "ftp_history", "ftp_checks",
        "ftp_suggestions", "ftp_feedback_batches")}


def _version():
    return _rows("PRAGMA user_version")[0]["user_version"]


def _suggestion(suggestion_id):
    return _rows("SELECT * FROM ftp_suggestions WHERE id=?", (suggestion_id,))[0]


def _assert_legacy_superseded(starting):
    ids = _legacy_database(starting)
    before = _untouched()
    assert len(before["resolved"]) == len(RESOLVED)
    started = utc_now()

    db.init_db()

    row = _suggestion(ids["legacy"])
    assert (row["status"], row["source"]) == ("superseded", "rpe")
    # The app's own timestamp form: naive UTC, isoformat.
    stamp = dt.datetime.fromisoformat(row["resolved"])
    assert stamp.tzinfo is None and started <= stamp <= utc_now()
    assert row["resolved"] == parse_naive(row["resolved"]).isoformat()
    assert _untouched() == before
    assert importer.training_ftp(ids["rider"]) == 240.0
    assert db.pending_ftp_suggestion(ids["rider"]) is None


# =============================================================== migration
def test_v39_pending_rpe_suggestion_is_superseded():
    _assert_legacy_superseded("39")


@pytest.mark.parametrize("starting", ("40-first-cut", "40"))
def test_v40_pending_rpe_suggestion_is_superseded(starting):
    _assert_legacy_superseded(starting)


def test_v41_pending_rpe_suggestion_is_superseded():
    _assert_legacy_superseded("41")


def test_v42_pending_rpe_suggestion_is_superseded():
    """A database that already ran an earlier revision of #540."""
    _assert_legacy_superseded("42")


@pytest.mark.parametrize("starting", STARTING)
def test_migration_preserves_resolved_suggestions(starting):
    ids = _legacy_database(starting)
    query = ("SELECT id,status,resolved,evidence,suggested_ftp FROM ftp_suggestions "
             "WHERE user_id=? AND id!=? ORDER BY id")
    before = _rows(query, (ids["rider"], ids["legacy"]))
    assert [r["status"] for r in before] == list(RESOLVED)
    db.init_db()
    assert _rows(query, (ids["rider"], ids["legacy"])) == before


@pytest.mark.parametrize("starting", [s for s in STARTING if s != "39"])
def test_migration_preserves_pending_weekly_suggestion(starting):
    ids = _legacy_database(starting)
    before = _suggestion(ids["weekly_suggestion"])
    columns = "id,user_id,checked,kind,dismissed,suggestion_id"
    checks = _rows(f"SELECT {columns} FROM ftp_checks ORDER BY id")
    db.init_db()
    assert _suggestion(ids["weekly_suggestion"]) == before
    assert before["status"] == "pending" and before["resolved"] is None
    assert _rows(f"SELECT {columns} FROM ftp_checks ORDER BY id") == checks
    # Still the rider's to accept.
    assert db.pending_ftp_suggestion(ids["weekly"])["id"] == before["id"]
    assert db.set_rider_ftp(ids["weekly"], 247.0, date_iso=_day(),
                            accept_suggestion_id=before["id"]) is not None
    assert importer.training_ftp(ids["weekly"]) == 247.0


@pytest.mark.parametrize("starting", STARTING)
def test_migration_is_idempotent(starting):
    """Opening the migrated database again, or running the last step twice,
    writes nothing; the result has the current schema and working checks."""
    ids = _legacy_database(starting)
    db.init_db()
    migrated = _dump()
    assert _version() == db.SCHEMA_VERSION == 43

    db.init_db()
    db.init_db()
    assert _dump() == migrated
    conn = sqlite3.connect(config.db_path())
    conn.execute("PRAGMA user_version = 42")   # interrupted before the stamp
    conn.commit()
    conn.close()
    db.init_db()
    assert _dump() == migrated
    assert _version() == 43

    # An override with no history row behind it was given one (v41 -> v42).
    if starting != "42":
        assert db.ftp_history_all(ids["bare"]) == [
            {"date": _day(), "ftp_watts": 240.0, "source": "manual"}]
    # A weekly check records, with the RPE proposal column it needs.
    check = ftp_check.run_weekly_check(ids["rider"], force=True)
    assert check["kind"] == "check" and check["current_ftp"] == 240.0
    filed = _weekly_check(ids["rider"])
    assert db.pending_ftp_suggestion(ids["rider"])["id"] == filed["suggestion_id"]


@pytest.mark.parametrize("starting", STARTING)
def test_a_migrated_database_has_the_fresh_columns(starting, tmp_path):
    def columns(path):
        conn = sqlite3.connect(path)
        try:
            return {t: {r[1] for r in conn.execute(f"PRAGMA table_info({t})")}
                    for t in ("users", "ftp_suggestions", "ftp_checks")}
        finally:
            conn.close()

    fresh = str(tmp_path / "fresh.db")
    db.init_db(fresh)
    _legacy_database(starting)
    db.init_db()
    assert columns(config.db_path()) == columns(fresh)


def test_fresh_database_has_working_weekly_suggestions():
    db.init_db()
    db.init_db()
    assert _version() == 43
    uid = db.create_user("fresh", "x")
    db.set_rider_ftp(uid, 240.0, date_iso=_day(-10))
    assert ftp_check.run_weekly_check(uid, force=True)["direction"] == "unchanged"
    filed = _weekly_check(uid)["suggestion_id"]
    assert db.pending_ftp_suggestion(uid)["id"] == filed
    assert db.pending_ftp_suggestion_by_id(uid, filed)["source"] == "weekly"
    assert db.set_rider_ftp(uid, 247.0, date_iso=_day(),
                            accept_suggestion_id=filed) is not None
    assert _suggestion(filed)["status"] == "accepted"


# ================================================================ runtime
def _use(client, suggestion_id):
    return client.post("/ftp-suggestion", data={
        "suggestion_id": suggestion_id, "decision": "use"},
        follow_redirects=False)


@pytest.mark.parametrize("starting", STARTING)
def test_legacy_suggestion_post_cannot_change_ftp(starting):
    """The review's fixture: 240 W typed, 228 W pending from two rated
    workouts with no HR. Upgrade, then accept from an old form before any
    maintenance has run. It used to apply 228 W."""
    ids = _legacy_database(starting)
    with TestClient(create_app()) as c:          # startup migrates
        assert c.post("/login", data={"username": "rider", "password": PASSWORD},
                      follow_redirects=False).status_code == 303
        before = _state(ids["rider"])
        r = _use(c, ids["legacy"])
    assert r.status_code == 303
    assert r.headers["location"] == "/settings"  # no "used" claim
    assert _state(ids["rider"]) == before
    assert importer.training_ftp(ids["rider"]) == 240.0
    assert _suggestion(ids["legacy"])["status"] == "superseded"


# A suggestion no weekly check filed, whichever half of that is missing.
_NOT_WEEKLY = pytest.mark.parametrize("source, linked", [
    ("rpe", False), ("rpe", True), ("weekly", False)])


def _not_weekly(uid, source, linked):
    db.set_rider_ftp(uid, 240.0, date_iso=_day(-10))
    suggestion_id = _insert_suggestion(uid, source=source)
    if linked:
        _link_check(uid, suggestion_id)
    return suggestion_id


@_NOT_WEEKLY
def test_nonweekly_suggestion_post_cannot_change_ftp(client, source, linked):
    """The runtime half: the row is pending in a current database."""
    suggestion_id = _not_weekly(client.uid, source, linked)
    before = _state(client.uid)
    r = _use(client, suggestion_id)
    assert r.headers["location"] == "/settings"
    assert _state(client.uid) == before
    assert importer.training_ftp(client.uid) == 240.0


@_NOT_WEEKLY
def test_atomic_writer_rejects_nonweekly_suggestion(client, source, linked):
    suggestion_id = _not_weekly(client.uid, source, linked)
    before = _state(client.uid)
    assert db.set_rider_ftp(client.uid, 228.0, date_iso=_day(),
                            reset_source="suggestion",
                            accept_suggestion_id=suggestion_id) is None
    assert _state(client.uid) == before


@_NOT_WEEKLY
def test_legacy_suggestion_hidden_from_settings_and_profile(client, source, linked):
    uid = client.uid
    suggestion_id = _not_weekly(uid, source, linked)
    assert db.pending_ftp_suggestion(uid) is None
    assert db.pending_ftp_suggestion_by_id(uid, suggestion_id) is None
    for page in ("/settings", "/profile"):
        html = client.get(page).text
        assert 'action="/ftp-suggestion"' not in html
        assert "wattracker's suggestion" not in html
    # The same pages do show the weekly one.
    filed = _weekly_check(uid)["suggestion_id"]
    for page in ("/settings", "/profile"):
        html = client.get(page).text
        assert "wattracker's suggestion" in html
        assert "This week's FTP check" in html
        assert f'name="suggestion_id" value="{filed}"' in html
