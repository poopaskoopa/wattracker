"""#540 revision 10: the external review's repros, one test each.

Owner rules: FTP changes only via a typed value, a ramp-test accept or an
accepted weekly suggestion. A drop needs both RPE and HR evidence (an
RPE-only rider needs 3 agreeing rides). A rider with no stored FTP has no
training FTP. ``history_start_date`` is a display and analysis window over
rides: it never hides the FTP the rider is on.
"""
import datetime as dt
import pathlib
import sqlite3

import pytest
from fastapi.testclient import TestClient

from wattracker import config, db, ftp_check
from wattracker import ftp_estimate as fe
from wattracker.cloud import snapshot
from wattracker.ingest import importer
from wattracker.prescribe.planner import RAMP_TEST_NAME
from wattracker.server import create_app
from wattracker.timeutil import utc_now

from test_ramp_test import _ridden_stream

ROOT = pathlib.Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "wattracker" / "web" / "templates"


def _day(offset=0):
    return (utc_now().date() + dt.timedelta(days=offset)).isoformat()


def _history(uid):
    conn = sqlite3.connect(config.db_path())
    try:
        return conn.execute(
            "SELECT date, ftp_watts, source FROM ftp_history WHERE user_id=? "
            "ORDER BY date", (uid,)).fetchall()
    finally:
        conn.close()


def _ride(uid, days_ago, watts=200.0, seconds=3600, name="ride.fit"):
    when = dt.datetime.combine(utc_now().date() - dt.timedelta(days=days_ago),
                               dt.time(0, 5))
    return importer.save_ride_record(
        user_id=uid, started_at=when, duration_s=seconds,
        samples={"power": [float(watts)] * seconds, "cadence": [],
                 "heartrate": []},
        session_name=name, ftp=200,
    )[0]


def _ramp(uid, days_ago, ftp=209):
    stream = _ridden_stream(ftp, steps_completed=13)
    when = dt.datetime.combine(utc_now().date() - dt.timedelta(days=days_ago),
                               dt.time(0, 5))
    return importer.save_ride_record(
        user_id=uid, started_at=when, duration_s=len(stream),
        samples={"power": stream, "cadence": [], "heartrate": []},
        session_name=RAMP_TEST_NAME, ftp=ftp,
    )[0]


def _rescore(uid, activity_id):
    importer.rescore_imported_activities(
        uid, [activity_id], fallback_ftp=importer.scoring_ftp(uid))
    return db.get_activity(uid, activity_id)


@pytest.fixture()
def client():
    with TestClient(create_app()) as c:
        c.post("/register", data={"username": "rider", "password": "password123"})
        c.uid = db.get_user_by_username("rider")["id"]
        db.complete_onboarding(c.uid)
        yield c


# ================================================ B1. the cutoff never hides FTP
def test_history_cutoff_does_not_hide_a_ramp_test_ftp(client):
    """Repro: a 260 W ramp row 40 days old, then /settings with a blank FTP
    and a cutoff 30 days ago, and training_ftp became None."""
    uid = client.uid
    for days in (3, 10, 20):
        _ride(uid, days, 190.0)
    db.add_ftp_entry(uid, _day(-40), 260, "ramp_test", replace_existing=True)
    assert importer.training_ftp(uid) == 260
    r = client.post("/settings", data={"ftp": "", "history_start_date": _day(-30)})
    assert r.status_code == 200
    assert db.get_user_settings(uid)["history_start_date"] == _day(-30)
    assert importer.training_ftp(uid) == 260
    assert importer.has_ftp_basis(uid)
    assert db.latest_ftp(uid)["ftp_watts"] == 260
    with snapshot.readonly_connection(config.db_path()) as conn:
        assert snapshot._training_ftp(conn, uid)[0] == 260
    # A real ride is not refused for want of an FTP.
    with client.websocket_connect("/ride/ws?type=endurance&minutes=30") as ws:
        frame = ws.receive_json()
    assert frame.get("status") == "workout", frame
    assert frame["workout"]["ftp"] == 260


def test_history_cutoff_keeps_the_prefilled_ftp_unchanged(client):
    """The same, with the pre-filled override value left untouched."""
    uid = client.uid
    client.post("/profile/ftp", data={"ftp": "245"})
    conn = sqlite3.connect(config.db_path())
    conn.execute("UPDATE ftp_history SET date=? WHERE user_id=?", (_day(-40), uid))
    conn.commit()
    conn.close()
    client.post("/settings", data={"ftp": "245", "history_start_date": _day(-30)})
    assert importer.training_ftp(uid) == 245
    assert importer.rider_owns_ftp(uid)


def test_history_cutoff_does_not_hide_the_estimate_the_confirm_prompt_asks_about(
        client):
    uid = client.uid
    db.add_ftp_entry(uid, _day(-40), 232, "estimated")
    db.save_user_settings(uid, {"history_start_date": _day(-30)})
    assert ftp_check.confirm_prompt(uid) == {"ftp": 232}


# ===================================================== B2. the drop gate
_NOW = dt.datetime(2026, 12, 24, 12)


def _r(days, watts, hr=None, rpe=None, drift=0.0):
    n = 3600
    heart = [] if hr is None else [hr + drift * (t / n - 0.5) for t in range(n)]
    return fe.Ride(_NOW - dt.timedelta(days=days), n, [float(watts)] * n, heart,
                   [90] * n, rpe)


def _baseline():
    return [_r(d, w, 120 + 0.25 * (w - 140))
            for d, w in ((18, 150), (22, 170), (26, 160), (30, 180),
                         (34, 150), (40, 170))]


def _recent(dh, rpe, drift=0.0, watts=(150, 170, 160, 180)):
    return [_r(d, w, 120 + 0.25 * (w - 140) + dh, rpe, drift)
            for d, w in zip((1, 4, 7, 10), watts)]


@pytest.mark.parametrize("drift", [0.05, 0.5, 2.0])
def test_heart_rate_the_same_cannot_confirm_a_drop(drift):
    """Repro: 0.05 bpm of drift took 240 W down to 236, and the banner said
    heart rate "is the same (-0.1%)"."""
    est = fe.estimate_ftp_from_rides(_baseline() + _recent(0, 6, drift), 240, _NOW)
    assert est.direction == "unchanged" and est.proposed_ftp == 240
    hr = next(s for s in est.signals if s.name == "hr_efficiency")
    assert hr.estimate == pytest.approx(240)
    assert "the same" in hr.reason and "%" not in hr.reason
    assert est.reasons[0] == "Rides felt harder, but heart rate does not confirm it — no drop."


@pytest.mark.parametrize("expected", [4.9, 4.95])
def test_rating_noise_cannot_confirm_a_drop(expected):
    """Repro: rides expected at RPE 4.95, rated 5, HR +1 bpm: 240 -> 236."""
    watts = 240 * fe.implied_intensity(expected, 3600)
    rides = _baseline() + [
        _r(d, watts, 120 + 0.25 * (watts - 140) + 1, 5) for d in (1, 4, 7, 10)
    ]
    est = fe.estimate_ftp_from_rides(rides, 240, _NOW)
    assert est.direction == "unchanged" and est.proposed_ftp == 240
    rpe = next(s for s in est.signals if s.name == "rpe")
    assert rpe.estimate == pytest.approx(240)
    assert "about as hard" in rpe.reason


def test_heart_rate_under_one_bpm_points_nowhere():
    """The neutral band is the 1 bpm the reason text uses: 0.7 bpm used to
    round to "1 bpm higher" and point down."""
    from test_ftp_weekly_check import CURRENT, NOW, _hr_offsets

    sig = fe.hr_efficiency_signal(_hr_offsets((0.7, 0.7, 0.7)), CURRENT, NOW)
    assert sig.estimate == pytest.approx(CURRENT)
    assert "the same" in sig.reason
    sig = fe.hr_efficiency_signal(_hr_offsets((1.2, 1.2, 1.2)), CURRENT, NOW)
    assert sig.estimate < CURRENT and "1 bpm higher" in sig.reason


def test_a_real_drop_still_goes_through():
    """HR 5 bpm up and rides rated hard on 4 rides: the drop the gate is for."""
    est = fe.estimate_ftp_from_rides(_baseline() + _recent(5, 7), 240, _NOW)
    assert est.direction == "down" and est.proposed_ftp < 240


def test_rpe_under_half_a_point_holds():
    """0.4 points harder is rounding, not a direction (RPE_MIN_EFFECT_POINTS)."""
    sig = fe.Signal("rpe", 240.0, 0.6, "x", agreeing=4)
    assert not fe._points_down(sig, 240.0)
    watts = 240 * fe.implied_intensity(5.6, 3600)       # rated 6: 0.4 harder
    held = fe.rpe_signal([_r(d, watts, None, 6) for d in (1, 4, 7, 10)], 240, _NOW)
    assert held.estimate == pytest.approx(240)
    watts = 240 * fe.implied_intensity(5.3, 3600)       # rated 6: 0.7 harder
    moved = fe.rpe_signal([_r(d, watts, None, 6) for d in (1, 4, 7, 10)], 240, _NOW)
    assert moved.estimate < 240 and "harder" in moved.reason


def test_a_signal_without_two_agreeing_rides_does_not_point_down():
    for agreeing in (0, 1):
        assert not fe._points_down(fe.Signal("rpe", 200.0, 0.6, "x",
                                             agreeing=agreeing), 240.0)
    assert fe._points_down(fe.Signal("rpe", 200.0, 0.6, "x", agreeing=2), 240.0)
    signals = [fe.Signal("rpe", 200.0, 0.8, "r", agreeing=1),
               fe.Signal("hr_efficiency", 200.0, 0.8, "h", agreeing=3)]
    assert fe.blend(240.0, signals).direction == "unchanged"


# ===================================================== B3. ride details, no FTP
def test_ride_details_handle_a_null_ftp():
    html = (TEMPLATES / "ride.html").read_text()
    start = html.index("function setupWorkout(")
    body = html[start:html.index("var prescribed", start)]
    assert "workout.ftp == null" in body
    assert "no FTP yet, so no watt targets" in body


# ============================================================ S1. scoring
def test_import_after_an_override_with_no_history_row_scores_at_the_override(
        client):
    """Repro: a 200 W estimated row 60 days old, an override of 300 with no
    row (main's /profile/ftp), a 240 W hour imported: IF 1.2 / TSS 144."""
    uid = client.uid
    db.add_ftp_entry(uid, _day(-60), 200, "estimated")
    db.set_user_ftp_override(uid, 300.0)
    act = _rescore(uid, _ride(uid, 0, 240.0))
    assert act["if_"] == pytest.approx(0.8)
    assert act["tss"] == pytest.approx(64.0)


def test_rides_before_the_newest_row_keep_the_history_of_their_date(client):
    uid = client.uid
    db.add_ftp_entry(uid, _day(-60), 200, "manual")
    db.add_ftp_entry(uid, _day(-10), 250, "manual")
    db.set_user_ftp_override(uid, 250.0)
    old = _rescore(uid, _ride(uid, 30, 200.0))
    assert old["if_"] == pytest.approx(1.0)
    new = _rescore(uid, _ride(uid, 1, 200.0))
    assert new["if_"] == pytest.approx(0.8)


@pytest.mark.parametrize("route,data", [
    ("/profile/ftp", {"ftp": "250"}),
    ("/settings", {"ftp": "250"}),
])
def test_a_failed_save_leaves_no_override_without_its_row(client, monkeypatch, route,
                                                          data):
    """The override, the history row and the clock reset are one transaction:
    a failure in any of them leaves none of them."""
    uid = client.uid
    db.add_ftp_entry(uid, _day(-5), 232, "manual")
    before = (db.get_user_settings(uid)["ftp"], _history(uid),
              db.latest_ftp_check_id(uid))

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(db, "_record_ftp_change", boom)
    with TestClient(client.app, raise_server_exceptions=False) as c:
        c.cookies = client.cookies
        r = c.post(route, data=data)
    assert r.status_code == 500
    after = (db.get_user_settings(uid)["ftp"], _history(uid),
             db.latest_ftp_check_id(uid))
    assert after == before
    assert importer.training_ftp(uid) == 232


def test_every_setter_writes_the_override_with_its_row(client):
    uid = client.uid
    client.post("/profile/ftp", data={"ftp": "251"})
    assert db.get_user_settings(uid)["ftp"] == 251
    assert _history(uid)[-1] == (_day(), 251.0, "manual")
    # Revision 13: a changed FTP needs the version the form was rendered from.
    client.post("/settings", data={
        "ftp": "252", "ftp_original": "251",
        "ftp_version": str(db.latest_ftp_check_id(uid) or 0)})
    assert db.get_user_settings(uid)["ftp"] == 252
    assert _history(uid)[-1] == (_day(), 252.0, "manual")


def test_migration_backfills_a_row_for_an_override_with_none(tmp_path):
    path = str(tmp_path / "v41.db")
    db.init_db(path)
    lone = db.create_user("lone", "x", path=path)
    matched = db.create_user("matched", "x", path=path)
    wild = db.create_user("wild", "x", path=path)
    db.add_ftp_entry(lone, "2026-01-01", 200, "estimated", path=path)
    db.set_user_ftp_override(lone, 300.0, path=path)
    db.add_ftp_entry(matched, "2026-01-01", 240, "manual", path=path)
    db.set_user_ftp_override(matched, 240.0, path=path)
    db.set_user_ftp_override(wild, 5000.0, path=path)   # no FTP at all
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE users DROP COLUMN ftp_confirm_answered")
    conn.execute("PRAGMA user_version = 41")
    conn.commit()
    conn.close()

    db.init_db(path)

    conn = sqlite3.connect(path)
    try:
        rows = lambda u: conn.execute(  # noqa: E731
            "SELECT date, ftp_watts, source FROM ftp_history WHERE user_id=? "
            "ORDER BY date", (u,)).fetchall()
        assert rows(lone) == [("2026-01-01", 200.0, "estimated"),
                              (_day(), 300.0, "manual")]
        assert rows(matched) == [("2026-01-01", 240.0, "manual")]
        assert rows(wild) == []
    finally:
        conn.close()
    db.init_db(path)     # idempotent: nothing more is written
    assert len(db.ftp_history_all(lone, path)) == 2


# ============================================================ S2. scoring
def test_a_legacy_implausible_row_does_not_zero_every_import(client):
    """Repro: a 0.64 W estimated row scored every import IF 0 / TSS 0."""
    uid = client.uid
    db.add_ftp_entry(uid, _day(-60), 0.64, "estimated")
    act = _rescore(uid, _ride(uid, 1, 200.0))
    assert act["if_"] > 0 and act["tss"] > 0


def test_an_implausible_row_falls_back_to_the_previous_plausible_one(client):
    uid = client.uid
    db.add_ftp_entry(uid, _day(-90), 250, "estimated")
    db.add_ftp_entry(uid, _day(-60), 0.64, "estimated")
    act = _rescore(uid, _ride(uid, 1, 200.0))
    assert act["if_"] == pytest.approx(0.8)


# ============================================== 4. typing the estimate confirms
def test_typing_the_estimated_value_in_settings_stores_it_as_manual(client):
    uid = client.uid
    db.add_ftp_entry(uid, _day(-5), 232, "estimated")
    assert ftp_check.confirm_prompt(uid) == {"ftp": 232}
    client.post("/settings", data={"ftp": "232"})
    assert db.get_user_settings(uid)["ftp"] == 232
    assert _history(uid)[-1] == (_day(), 232.0, "manual")
    assert ftp_check.confirm_prompt(uid) is None
    assert db.ftp_confirm_answered(uid)


# ===================================== 5. a ramp accept behind a newer FTP
@pytest.mark.parametrize("route", ["profile", "settings", "suggestion"])
def test_accepting_an_older_ramp_test_makes_it_the_current_ftp(client, route):
    """Repro: ramp ridden 2 days ago, FTP typed today, then the ramp accepted:
    it reported success and the training FTP stayed at the typed value."""
    uid = client.uid
    ride_id = _ramp(uid, 2)
    if route == "profile":
        client.post("/profile/ftp", data={"ftp": "245"})
    elif route == "settings":
        client.post("/settings", data={"ftp": "245"})
    else:
        db.set_user_ftp_override(uid, 250.0)
        row = db.record_ftp_check(
            uid, expected_latest_id=db.latest_ftp_check_id(uid),
            current_ftp=250, estimate_ftp=245, proposed_ftp=245,
            direction="down", confidence=0.7, low_confidence=False,
            reasons=[], signals=[])
        client.post("/ftp-suggestion", data={
            "suggestion_id": row["suggestion_id"], "decision": "use"})
    assert importer.training_ftp(uid) == 245
    # Revision 11: the FTP was set after the test, so accepting the older
    # result needs the rider's confirmation (nothing changes without it).
    refused = client.post("/api/ftp/ramp-test/accept",
                          json={"activity_id": ride_id})
    assert refused.status_code == 409 and refused.json()["needs_confirmation"]
    assert importer.training_ftp(uid) == 245
    reply = client.post("/api/ftp/ramp-test/accept",
                        json={"activity_id": ride_id,
                              "confirm_older": True,
                              "ftp_version": refused.json()["ftp_version"],
                              }).json()
    assert reply["effective_ftp"] == reply["ftp"] != 245
    assert importer.training_ftp(uid) == reply["ftp"]
    assert reply["date"] == _day() and reply["ride_date"] == _day(-2)
    assert db.latest_ftp(uid) == {"date": _day(), "ftp_watts": reply["ftp"],
                                  "source": "ramp_test"}
    assert reply["replaced"]["ftp_watts"] == 245
    assert db.get_user_settings(uid)["ftp"] is None


def test_accepting_a_ramp_test_with_nothing_newer_keeps_its_own_date(client):
    uid = client.uid
    db.add_ftp_entry(uid, _day(-30), 240, "manual")
    ride_id = _ramp(uid, 2)
    reply = client.post("/api/ftp/ramp-test/accept",
                        json={"activity_id": ride_id}).json()
    assert reply["date"] == reply["ride_date"] == _day(-2)
    assert importer.training_ftp(uid) == reply["ftp"]


# ========================================= 6. confirm is a compare-and-set
def test_confirm_does_not_overwrite_a_ramp_accept_that_lands_in_between(
        client, monkeypatch):
    uid = client.uid
    db.add_ftp_entry(uid, _day(-5), 232, "estimated")
    ride_id = _ramp(uid, 0)
    real = ftp_check.confirm_prompt
    accepted = []

    def prompt(user_id):
        value = real(user_id)
        if not accepted:
            accepted.append(client.post("/api/ftp/ramp-test/accept",
                                        json={"activity_id": ride_id}).json())
        return value
    monkeypatch.setattr(ftp_check, "confirm_prompt", prompt)
    r = client.post("/ftp-confirm", data={"answer": "confirm"},
                    follow_redirects=False)
    assert r.headers["location"] == "/?ftp_confirm=stale"
    ramp_ftp = accepted[0]["ftp"]
    assert importer.training_ftp(uid) == ramp_ftp != 232
    assert db.get_user_settings(uid)["ftp"] is None
    assert db.latest_ftp(uid)["source"] == "ramp_test"


def test_confirm_with_nothing_in_between_still_confirms(client):
    uid = client.uid
    db.add_ftp_entry(uid, _day(-5), 232, "estimated")
    r = client.post("/ftp-confirm", data={"answer": "confirm"},
                    follow_redirects=False)
    assert r.headers["location"] == "/?ftp_confirm=confirmed"
    assert db.get_user_settings(uid)["ftp"] == 232


# ===================================== 7. no control named "action"
def _pending_check(uid, current=240.0, proposed=247.0, direction="up"):
    return db.record_ftp_check(
        uid, expected_latest_id=db.latest_ftp_check_id(uid),
        current_ftp=current, estimate_ftp=proposed, proposed_ftp=proposed,
        direction=direction, confidence=0.7, low_confidence=False,
        reasons=["x"], signals=[])


def test_no_ftp_form_names_a_control_action(client):
    uid = client.uid
    db.set_user_ftp_override(uid, 240.0)
    db.set_user_hr_max(uid, 190)
    _pending_check(uid)
    for path in ("/", "/settings", "/profile"):
        html = client.get(path).text
        assert 'name="action"' not in html, path
    assert 'name="decision" value="use"' in client.get("/").text


def test_suggestion_use_reads_the_decision_field(client):
    uid = client.uid
    db.set_user_ftp_override(uid, 240.0)
    row = _pending_check(uid)
    r = client.post("/ftp-suggestion", data={
        "suggestion_id": row["suggestion_id"], "decision": "use",
        "next_path": "/"}, follow_redirects=False)
    assert r.headers["location"] == "/?ftp_suggestion=used"
    assert importer.training_ftp(uid) == 247


def test_hr_max_reset_reads_the_hr_action_field(client):
    uid = client.uid
    db.set_user_hr_max(uid, 190)
    client.post("/profile/hr-max", data={"hr_action": "reset"})
    assert db.get_user_settings(uid)["hr_max"] is None


# ===================================== 8. badge after Dismiss
def test_badge_stops_saying_suggested_after_dismiss(client):
    uid = client.uid
    db.set_user_ftp_override(uid, 240.0)
    row = _pending_check(uid, 240.0, 233.0, "down")
    assert "W suggested" in client.get("/").text
    client.post("/ftp-check/dismiss", data={"check_id": row["id"]})
    html = client.get("/").text
    assert "W suggested" not in html
    assert "ftp-check-badge-unchanged" in html and "checked" in html


# ===================================== 9. readable race flash
def test_race_flash_explains_no_ftp_in_words(client, monkeypatch):
    """The race flash showed reflow's machine reason, "(no_ftp)"."""
    from urllib.parse import unquote

    from wattracker.prescribe import reflow

    monkeypatch.setattr(db, "get_active_plan",
                        lambda *a, **k: {"id": 1, "name": "P"})
    monkeypatch.setattr(reflow, "reflow_plan",
                        lambda *a, **k: {"status": "skipped", "reason": "no_ftp"})
    day = (utc_now().date() + dt.timedelta(days=14)).isoformat()
    r = client.post("/race/add", data={
        "date": day, "priority": "B", "name": "R", "duration_min": "60"},
        follow_redirects=False)
    flash = unquote(r.headers["location"])
    assert "no_ftp" not in flash
    assert "could not be recomputed (you have no FTP yet: take a ramp test " \
        "or enter one)." in flash


# ===================================== 10. copy
def test_calendar_and_quickstart_copy_is_current():
    calendar = (TEMPLATES / "calendar.html").read_text()
    assert "estimated FTP calculations" not in calendar
    assert "weekly FTP check" in calendar
    quickstart = (ROOT / "docs" / "quickstart.md").read_text()
    assert "estimated or manual FTP" not in quickstart
    assert "ramp test" in quickstart


# ===================================== 11. the hint leaves ramp tests out
def test_a_ramp_test_rating_does_not_claim_the_weekly_check(client):
    """The ride itself would be read by the RPE signal; only its being a
    declared ramp test keeps it out."""
    uid = client.uid
    db.set_user_ftp_override(uid, 200.0)
    stream = _ridden_stream(200, steps_completed=13) + [150.0] * 600
    when = dt.datetime.combine(utc_now().date() - dt.timedelta(days=1),
                               dt.time(0, 5))
    ride_id = importer.save_ride_record(
        user_id=uid, started_at=when, duration_s=len(stream),
        samples={"power": stream, "cadence": [], "heartrate": []},
        session_name=RAMP_TEST_NAME, ftp=200,
    )[0]
    act = db.get_activity(uid, ride_id)
    assert fe.rpe_intensity(int(act["duration_s"]),
                            act["streams"]["power"], 200.0) is not None
    assert importer.rating_feeds_weekly_check(uid, ride_id) is False
    conn = db.connect()
    conn.execute("UPDATE activities SET filename='plain.fit' WHERE id=?", (ride_id,))
    conn.commit()
    conn.close()
    assert importer.rating_feeds_weekly_check(uid, ride_id) is True
