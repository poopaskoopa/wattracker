"""#540 revision 11: the verifier's repros, one test each.

1. An RPE signal points only where its effect size points.
2. Accepting a weekly suggestion marks it accepted in the FTP write's own
   transaction.
3. The override backfill never replaces a row already dated migration day.
4. Accepting a ramp test older than the current FTP needs a confirmation.
"""
import datetime as dt
import itertools
import sqlite3

import pytest
from fastapi.testclient import TestClient

from wattracker import config, db
from wattracker import ftp_estimate as fe
from wattracker.ingest import importer

from test_ftp_revision10 import _day, _history, _ramp, client  # noqa: F401


# ================================================ 1. RPE sign agreement
_NOW = dt.datetime(2026, 12, 24, 12)


def _grid_ride(days, watts, rpe=None):
    s = 3600
    hr = 120 + 0.25 * (watts - 140) + (5 if rpe is not None else 0)
    return fe.Ride(_NOW - dt.timedelta(days=days), s, [float(watts)] * s,
                   [hr] * s, [90] * s, rpe, None)


_BASE = [_grid_ride(d, w) for d, w in
         ((18, 150), (22, 170), (26, 160), (30, 180), (34, 150), (40, 170))]
# sign2.py's grid: 21 of its 81 cases went DOWN while the RPE reason said
# "easier" (240 -> 233 with "0.6 points easier").
_GRID = list(itertools.product((190, 203, 215), (2, 3, 4, 5),
                               (170, 180, 190), (6, 7, 8, 9)))


def _grid_estimate(wa, ra, wb, rb):
    recent = [_grid_ride(1, wa, ra), _grid_ride(5, wb, rb), _grid_ride(7, wb, rb)]
    return fe.estimate_ftp_from_rides(_BASE + recent, 240.0, _NOW)


def test_an_rpe_signal_never_points_against_its_own_effect_size():
    held = 0
    for case in _GRID:
        est = _grid_estimate(*case)
        rpe = {s.name: s for s in est.signals}["rpe"]
        if "easier" in rpe.reason:
            assert rpe.estimate > 240.0, (case, rpe)
        elif "harder" in rpe.reason:
            assert rpe.estimate < 240.0, (case, rpe)
        else:
            assert rpe.estimate in (None, 240.0), (case, rpe)
        if "do not agree" in rpe.reason:
            held += 1
        assert not (est.direction == "down" and "easier" in rpe.reason), case
        assert not (est.direction == "up" and "harder" in rpe.reason), case
    # The mismatch cases exist in this grid and are now held, not pointed.
    assert held >= 21


def _typed(days, rpe):
    s = 3600
    return fe.Ride(_NOW - dt.timedelta(days=days), s, [200.0] * s, [], [90] * s,
                   rpe, 5.0)


def test_harder_ratings_with_a_clamped_upward_mean_do_not_raise():
    """Raise side: one ride far harder (clamped), two a little easier. The
    average gap says harder, the clamped mean says up: hold."""
    sig = fe.rpe_signal([_typed(1, 9), _typed(2, 4), _typed(3, 4)], 240.0, _NOW)
    assert sig.estimate == 240.0
    assert "do not agree" in sig.reason


def test_agreeing_ratings_still_point():
    sig = fe.rpe_signal([_typed(d, 3) for d in (1, 2, 3)], 240.0, _NOW)
    assert sig.estimate > 240.0 and "easier" in sig.reason
    sig = fe.rpe_signal([_typed(d, 7) for d in (1, 2, 3)], 240.0, _NOW)
    assert sig.estimate < 240.0 and "harder" in sig.reason


# ============================================ 2. suggestion accept atomicity
def _state(uid):
    conn = sqlite3.connect(config.db_path())
    try:
        return (
            conn.execute("SELECT ftp FROM user_settings WHERE user_id=?",
                         (uid,)).fetchone(),
            tuple(_history(uid)),
            conn.execute("SELECT ftp_confirm_answered FROM users WHERE id=?",
                         (uid,)).fetchone(),
            conn.execute("SELECT count(*) FROM ftp_checks WHERE user_id=?",
                         (uid,)).fetchone(),
            tuple(conn.execute("SELECT id, status FROM ftp_suggestions "
                               "WHERE user_id=?", (uid,)).fetchall()),
        )
    finally:
        conn.close()


def _sql(statement):
    conn = sqlite3.connect(config.db_path())
    try:
        conn.execute(statement)
        conn.commit()
    finally:
        conn.close()


_FAILING_TRIGGERS = {
    "ftp_history": "CREATE TRIGGER boom BEFORE INSERT ON ftp_history "
                   "BEGIN SELECT RAISE(ABORT, 'boom'); END",
    "ftp_checks": "CREATE TRIGGER boom BEFORE INSERT ON ftp_checks "
                  "BEGIN SELECT RAISE(ABORT, 'boom'); END",
    "confirm_answered": "CREATE TRIGGER boom BEFORE UPDATE OF "
                        "ftp_confirm_answered ON users "
                        "BEGIN SELECT RAISE(ABORT, 'boom'); END",
}


def _pending(uid):
    return db.record_ftp_check(
        uid, expected_latest_id=db.latest_ftp_check_id(uid), current_ftp=240,
        estimate_ftp=247, proposed_ftp=247, direction="up", confidence=0.7,
        low_confidence=False, reasons=[], signals=[])["suggestion_id"]


@pytest.mark.parametrize("failing", sorted(_FAILING_TRIGGERS))
def test_a_failed_suggestion_accept_leaves_it_pending(client, failing):
    uid = client.uid
    db.add_ftp_entry(uid, _day(-5), 240, "manual")
    suggestion_id = _pending(uid)
    before = _state(uid)
    assert dict(before[4])[suggestion_id] == "pending"
    _sql(_FAILING_TRIGGERS[failing])
    try:
        with TestClient(client.app, raise_server_exceptions=False) as c:
            c.cookies = client.cookies
            r = c.post("/ftp-suggestion", data={
                "suggestion_id": suggestion_id, "decision": "use"},
                follow_redirects=False)
    finally:
        _sql("DROP TRIGGER boom")
    assert r.status_code == 500
    assert _state(uid) == before
    assert importer.training_ftp(uid) == 240


def test_a_suggestion_accept_still_applies_and_marks_it_accepted(client):
    uid = client.uid
    db.add_ftp_entry(uid, _day(-5), 240, "manual")
    suggestion_id = _pending(uid)
    r = client.post("/ftp-suggestion", data={
        "suggestion_id": suggestion_id, "decision": "use"},
        follow_redirects=False)
    assert r.status_code == 303
    assert importer.training_ftp(uid) == 247
    assert dict(_state(uid)[4])[suggestion_id] == "accepted"


def test_set_rider_ftp_writes_nothing_for_a_suggestion_no_longer_pending(client):
    uid = client.uid
    db.add_ftp_entry(uid, _day(-5), 240, "manual")
    suggestion_id = _pending(uid)
    db.resolve_ftp_suggestion(uid, suggestion_id, "dismissed")
    before = _state(uid)
    assert db.set_rider_ftp(uid, 247, date_iso=_day(),
                            accept_suggestion_id=suggestion_id) is None
    assert _state(uid) == before


# ================================================ 3. migration backfill
def test_the_override_backfill_never_replaces_a_row_dated_today(tmp_path):
    path = str(tmp_path / "v41.db")
    db.init_db(path)
    uid = db.create_user("stale_today", "x", path=path)
    db.add_ftp_entry(uid, _day(), 262, "ramp_test", path=path)
    db.set_user_ftp_override(uid, 230.0, path=path)
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE users DROP COLUMN ftp_confirm_answered")
    conn.execute("PRAGMA user_version = 41")
    conn.commit()
    conn.close()

    db.init_db(path)

    assert db.ftp_history_all(uid, path) == [
        {"date": _day(), "ftp_watts": 262.0, "source": "ramp_test"}]
    # The override still outranks the row: the training FTP is unchanged.
    assert importer.training_ftp(uid, path=path) == 230


# ================================================ 4. ramp replay
def _accept(client, activity_id, **extra):
    return client.post("/api/ftp/ramp-test/accept",
                       json={"activity_id": activity_id, **extra})


def test_replaying_an_old_ramp_test_needs_confirmation(client):
    uid = client.uid
    old = _ramp(uid, 60, ftp=180)
    first = _accept(client, old).json()
    new = _ramp(uid, 2, ftp=260)
    # The old result was accepted just now, after the new test was ridden, so
    # replacing it is asked about as well (revision 13).
    asked = _accept(client, new)
    assert asked.status_code == 409
    assert asked.json()["current_ftp"] == first["ftp"]
    newer = _accept(client, new, confirm_older=True,
                    ftp_version=asked.json()["ftp_version"]).json()
    assert newer["ftp"] > first["ftp"]
    before = _history(uid)

    r = _accept(client, old)
    assert r.status_code == 409
    body = r.json()
    assert body["needs_confirmation"] is True
    assert body["ride_date"] == _day(-60)
    assert body["current_ftp"] == newer["ftp"]
    assert _history(uid) == before
    assert importer.training_ftp(uid) == newer["ftp"]

    # Accepting the newest again asks too (revision 13): equal watts do not
    # prove the current FTP came from this same ride.
    again = _accept(client, new)
    assert again.status_code == 409
    assert _history(uid) == before
    assert importer.training_ftp(uid) == newer["ftp"]

    confirmed = _accept(client, old, confirm_older=True,
                        ftp_version=body["ftp_version"])
    assert confirmed.status_code == 200
    assert confirmed.json()["date"] == _day()
    assert importer.training_ftp(uid) == first["ftp"]


def test_an_old_ramp_test_does_not_silently_replace_a_typed_ftp(client):
    uid = client.uid
    old = _ramp(uid, 30, ftp=209)
    client.post("/profile/ftp", data={"ftp": "280"})
    r = _accept(client, old)
    assert r.status_code == 409
    assert r.json()["current_ftp"] == 280
    assert importer.training_ftp(uid) == 280
    assert db.get_user_settings(uid)["ftp"] == 280

    ok = _accept(client, old, confirm_older=True,
                 ftp_version=r.json()["ftp_version"]).json()
    assert importer.training_ftp(uid) == ok["ftp"] != 280
    assert ok["cleared_override"] == 280


def test_a_ramp_test_newer_than_the_current_ftp_applies_without_asking(client):
    uid = client.uid
    db.add_ftp_entry(uid, _day(-30), 240, "manual")
    ride_id = _ramp(uid, 2)
    r = _accept(client, ride_id)
    assert r.status_code == 200
    assert r.json()["date"] == _day(-2)
    assert importer.training_ftp(uid) == r.json()["ftp"]

