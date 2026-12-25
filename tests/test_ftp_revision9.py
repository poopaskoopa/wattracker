"""#540 revision 9: the verifier's counterexamples, one test each.

Owner rule: FTP comes only from a typed value, a ramp test, or an accepted
weekly suggestion. A rider with no stored FTP has no training FTP - not on the
dashboard chart, not on the phone, not in a ride preview's watts.
"""
import datetime as dt
import sqlite3

import pytest
from fastapi.testclient import TestClient

from wattracker import config, db, ftp_check
from wattracker.analysis import zones
from wattracker.cloud import snapshot
from wattracker.ingest import importer
from wattracker.server import create_app
from wattracker.timeutil import utc_now

from conftest import RIDER_FTP


def _ride(uid, days_ago, watts, minutes=60, tag=""):
    """A steady ride: an hour at ``watts`` is a ride the RPE signal reads."""
    when = utc_now() - dt.timedelta(days=days_ago)
    seconds = minutes * 60
    return db.insert_activity(uid, {
        "dedup_hash": f"r9-{uid}-{days_ago}-{watts}-{tag}",
        "filename": f"r9-{days_ago}{tag}.fit",
        "start_time": when.replace(microsecond=0).isoformat(),
        "duration_s": seconds, "distance_m": 0.0,
        "avg_power": float(watts), "avg_hr": 0.0, "np": float(watts),
        "if_": 0.0, "tss": 0.0,
        "streams": {"power": [float(watts)] * seconds},
    })


def _state(uid):
    """Everything an FTP write could touch."""
    conn = sqlite3.connect(config.db_path())
    try:
        override = conn.execute(
            "SELECT ftp FROM user_settings WHERE user_id=?", (uid,)
        ).fetchone()
        return {
            "history": conn.execute(
                "SELECT date, ftp_watts, source FROM ftp_history WHERE user_id=?"
                " ORDER BY date", (uid,)).fetchall(),
            "override": override[0] if override else None,
            "checks": conn.execute(
                "SELECT id, kind FROM ftp_checks WHERE user_id=?", (uid,)
            ).fetchall(),
        }
    finally:
        conn.close()


@pytest.fixture()
def client():
    with TestClient(create_app()) as c:
        c.post("/register", data={"username": "rider", "password": "password123"})
        c.uid = db.get_user_by_username("rider")["id"]
        db.complete_onboarding(c.uid)
        yield c


# ------------------------------------------------------- 1. dashboard chart
def test_ftp_chart_does_not_plot_the_estimate_as_training_ftp(client):
    """Probe A: two rides and no FTP drew a "Training FTP (est)" line."""
    _ride(client.uid, 3, 250)
    _ride(client.uid, 1, 320)
    assert importer.training_ftp(client.uid) is None
    assert client.get("/api/ftp_series").json() == {"recorded": [], "checks": []}


def test_ftp_chart_plots_the_stored_history_only(client):
    uid = client.uid
    _ride(uid, 1, 320)
    db.add_ftp_entry(uid, "2020-01-01", 0.64, "estimated")   # not an FTP
    db.add_ftp_entry(uid, "2026-01-05", 240.0, "ramp_test")
    data = client.get("/api/ftp_series").json()
    assert data["recorded"] == [
        {"date": "2026-01-05", "ftp_watts": 240.0, "source": "ramp_test"}
    ]


def test_ftp_chart_copy_names_no_estimate(client):
    js = client.get("/static/app.js").text
    assert "Training FTP (est)" not in js
    assert "best 20-min power" not in js
    assert "estimated" not in js


# --------------------------------------------------------- 2. cloud snapshot
def _ftp_state(uid):
    with snapshot.readonly_connection(config.db_path()) as conn:
        return snapshot._ftp_state(
            conn, uid, snapshot._settings(conn, uid),
            snapshot._profile_row(conn, uid),
        )


def _published_profile(uid):
    objects = snapshot.snapshot_objects(config.db_path(), uid)
    return [o.data for o in objects if o.kind == "profile"][0]


def test_snapshot_ignores_a_stale_rider_profile_ftp(client):
    """Probe C: a pre-upgrade ``rider_profile.ftp`` of 287 W reached the phone
    as the rider's FTP."""
    uid = client.uid
    _ride(uid, 1, 300)
    fields = {f: None for f in db.RIDER_PROFILE_FIELDS}
    fields["ftp"] = 287.0
    db.save_rider_profile(uid, fields)
    assert importer.training_ftp(uid) is None
    state = _ftp_state(uid)
    assert state["available"] is False and state["value"] is None
    profile = _published_profile(uid)
    assert profile["ftp"] is None and profile["power"]["zones"] == []


def test_snapshot_ignores_a_legacy_implausible_ftp_row(client):
    """A legacy 0.64 W estimated row is no FTP to ``training_ftp``; the phone
    must not get it as one either."""
    uid = client.uid
    db.add_ftp_entry(uid, "2020-01-01", 0.64, "estimated")
    assert importer.training_ftp(uid) is None
    with snapshot.readonly_connection(config.db_path()) as conn:
        assert snapshot._current_ftp_watts(conn, uid) is None
    assert snapshot.profile_object(config.db_path(), uid) is None
    assert _ftp_state(uid)["available"] is False


def test_snapshot_ignores_an_out_of_range_override(client):
    uid = client.uid
    db.add_ftp_entry(uid, "2026-01-05", 240.0, "ramp_test")
    db.save_user_settings(uid, {"ftp": 5000})     # stored, but no FTP
    assert db.get_user_settings(uid)["ftp"] == 5000
    assert importer.training_ftp(uid) == 240.0
    assert _ftp_state(uid)["value"] == 240.0
    assert snapshot.profile_object(config.db_path(), uid).data["ftp_watts"] == 240.0


def test_snapshot_publishes_the_training_ftp(client):
    uid = client.uid
    db.add_ftp_entry(uid, "2026-01-05", 240.0, "ramp_test")
    state = _ftp_state(uid)
    assert state == {"available": True, "value": 240.0,
                     "source": "Training FTP history"}
    db.set_user_ftp_override(uid, 231.0)
    assert _ftp_state(uid)["value"] == 231.0
    assert snapshot.profile_object(config.db_path(), uid).data["ftp_watts"] == 231.0


# ------------------------------------------------------------ 3. ride preview
def test_ride_preview_has_no_watts_without_an_ftp(client):
    """Probe v8b: the threshold preview showed 200 W targets to a rider with
    no FTP, unlike plan workout detail."""
    _ride(client.uid, 1, 300)
    body = client.get(
        "/ride/workout/preview", params={"type": "threshold", "minutes": "60"}
    ).json()
    assert body["ftp"] is None
    assert body["profile"] == []
    info = body["type_info"]
    assert info["low_watts"] is None and info["high_watts"] is None
    assert info["work_watts"] is None
    for seg in body["segments"]:
        for key in ("watts", "watts_low", "watts_high", "watts_on", "watts_off"):
            assert seg.get(key) is None, (key, seg)
    for by_minutes in body["variant_profiles"].values():
        for option in by_minutes.values():
            assert option["profile"] == []


def test_ride_preview_has_watts_with_an_ftp(client):
    db.set_user_ftp_override(client.uid, 250.0)
    body = client.get(
        "/ride/workout/preview", params={"type": "threshold", "minutes": "60"}
    ).json()
    assert body["ftp"] == 250.0 and body["ftp_is_training"] is True
    assert body["profile"] and body["type_info"]["low_watts"] is not None


def test_simulated_ride_without_an_ftp_keeps_the_placeholder(client):
    from conftest import _receive_until
    from wattracker.metrics.power import DEFAULT_FTP

    _ride(client.uid, 1, 320)
    with client.websocket_connect(
        "/ride/ws?sim=1&type=endurance&minutes=30"
    ) as ws:
        frame = _receive_until(ws, lambda f: f.get("status") == "workout", "workout")
    assert frame["workout"]["ftp"] == pytest.approx(DEFAULT_FTP)
    assert frame["workout"]["ftp_is_training"] is False


def test_ramp_test_ride_without_an_ftp_starts_from_the_estimate(client):
    from conftest import _receive_until

    uid = client.uid
    _ride(uid, 1, 320)
    before = _state(uid)
    with client.websocket_connect(
        "/ride/ws?sim=1&type=ramp_test&minutes=30"
    ) as ws:
        frame = _receive_until(ws, lambda f: f.get("status") == "workout", "workout")
    start = frame["workout"]["ftp"]
    assert start == pytest.approx(round(importer.scoring_ftp(uid), 1))
    assert start > 250
    assert importer.training_ftp(uid) is None
    after = _state(uid)
    assert after["history"] == before["history"]
    assert after["override"] == before["override"]


def test_ride_page_labels_a_ramp_start_as_not_an_ftp(client):
    html = client.get("/ride").text
    assert "(a starting point, not your FTP)" in html       # the preview
    assert "targets scaled to" in html                     # the live ride
    assert "no FTP yet, so no watt targets" in html


# ------------------------------------------------------------ 4. hint window
def test_old_ride_rating_does_not_claim_the_weekly_check(client):
    """Probe B: a 120-day-old ride claimed its rating feeds the weekly check,
    whose window it is not in."""
    uid = client.uid
    db.set_user_ftp_override(uid, 250.0)
    aid = _ride(uid, 120, 240, tag="old")
    assert ftp_check.rides_for_estimate(uid) == []
    assert client.get(f"/api/activity/{aid}").json()["rating_feeds_ftp"] is False
    reply = client.post(f"/api/activity/{aid}/rpe", json={"rpe": 8}).json()
    assert reply["ftp_weekly"] is False


def test_recent_ride_rating_claims_the_weekly_check(client):
    uid = client.uid
    db.set_user_ftp_override(uid, 250.0)
    aid = _ride(uid, 3, 240)
    assert len(ftp_check.rides_for_estimate(uid)) == 1
    assert client.get(f"/api/activity/{aid}").json()["rating_feeds_ftp"] is True


def test_hint_uses_the_window_at_the_next_check(client):
    """A ride inside the window today but out of it by the time the next
    check runs (six days away) does not feed that check."""
    from wattracker.ftp_estimate import WINDOW_DAYS

    uid = client.uid
    db.set_user_ftp_override(uid, 250.0)
    db.record_ftp_clock_reset(uid, 250.0, "manual")         # checked today
    aid = _ride(uid, WINDOW_DAYS - 2, 240, tag="edge")
    assert len(ftp_check.rides_for_estimate(uid)) == 1      # in it today...
    nxt = ftp_check.next_check_at(uid)
    assert ftp_check.rides_for_estimate(uid, now=nxt) == []  # ...not then
    assert importer.rating_feeds_weekly_check(uid, aid) is False


def test_hint_and_estimator_share_the_window():
    now = dt.datetime(2026, 6, 15, 12)
    from wattracker.ftp_estimate import WINDOW_DAYS

    edge = now - dt.timedelta(days=WINDOW_DAYS)
    assert ftp_check.in_estimate_window(edge, now)
    assert not ftp_check.in_estimate_window(edge - dt.timedelta(seconds=1), now)
    assert not ftp_check.in_estimate_window(now + dt.timedelta(seconds=1), now)


# ---------------------------------------------------------- 5. /settings
def test_settings_resave_of_a_ramp_test_ftp_writes_nothing(client):
    """Probe F: typing the current ramp-test FTP wrote an override, a manual
    row and a reset check."""
    uid = client.uid
    db.add_ftp_entry(uid, "2026-12-01", 250.0, "ramp_test")
    before = _state(uid)
    client.post("/settings", data={"ftp": "250"})
    client.post("/settings", data={"ftp": "250.04"})
    assert _state(uid) == before
    assert importer.training_ftp(uid) == 250.0


def test_settings_change_from_a_ramp_test_ftp_is_written(client):
    uid = client.uid
    db.add_ftp_entry(uid, "2026-12-01", 250.0, "ramp_test")
    before = _state(uid)
    # Revision 13: a changed FTP needs the version the form was rendered from.
    client.post("/settings", data={
        "ftp": "255", "ftp_original": "",
        "ftp_version": str(db.latest_ftp_check_id(uid) or 0)})
    after = _state(uid)
    assert after["override"] == 255.0
    assert after["history"][-1][1:] == (255.0, "manual")
    assert len(after["checks"]) == len(before["checks"]) + 1
    assert importer.training_ftp(uid) == 255.0


# ------------------------------------------------------------- 6. copy
def test_ride_page_has_no_leftover_ftp_change_copy(client):
    html = client.get("/ride").text
    assert "so FTP is left alone" not in html
    assert "FTP updated:" not in html


def test_settings_label_does_not_say_override_estimate(client):
    assert "overrides estimate" not in client.get("/settings").text


def test_legacy_rating_suggestion_is_not_actionable(client):
    """A pending row left by the retired per-workout RPE feedback is neither
    shown nor accepted: FTP suggestions come only from the weekly check."""
    uid = client.uid
    db.set_user_ftp_override(uid, 250.0)
    conn = sqlite3.connect(config.db_path())
    suggestion_id = conn.execute(
        "INSERT INTO ftp_suggestions(user_id,current_ftp,suggested_ftp,"
        "workouts,evidence,status,created,source) "
        "VALUES (?,250,262,2,'[]','pending',?,'rpe')",
        (uid, utc_now().isoformat()),
    ).lastrowid
    conn.commit()
    conn.close()
    for page in ("/profile", "/settings"):
        html = client.get(page).text
        assert "wattracker&#39;s suggestion" not in html
        assert "wattracker's suggestion" not in html
        assert 'action="/ftp-suggestion"' not in html
    before = _state(uid)
    client.post("/ftp-suggestion", data={
        "suggestion_id": suggestion_id, "decision": "use"})
    assert _state(uid) == before
    assert importer.training_ftp(uid) == 250.0


# --------------------------------------------------- 7. rider_has_ftp fixture
@pytest.mark.usefixtures("rider_has_ftp")
def test_rider_has_ftp_agrees_in_every_view(client):
    uid = client.uid
    assert importer.training_ftp(uid) == RIDER_FTP
    assert importer.has_ftp_basis(uid) is True
    assert zones.resolve_current_ftp(uid)["value"] == RIDER_FTP
    assert _ftp_state(uid)["value"] == RIDER_FTP
    with snapshot.readonly_connection(config.db_path()) as conn:
        assert snapshot._current_ftp_watts(conn, uid) == RIDER_FTP
    assert client.get("/api/state").json()["ftp"] == RIDER_FTP
