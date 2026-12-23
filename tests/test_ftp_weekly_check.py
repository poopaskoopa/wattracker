"""Weekly test-free FTP re-estimation (issue #539)."""
import datetime as dt
import sqlite3

import pytest

from wattracker import db, ftp_check
from wattracker import ftp_estimate as fe
from wattracker.ingest import importer
from wattracker.timeutil import utc_now

NOW = dt.datetime(2026, 12, 20, 12, 0, 0)
CURRENT = 240.0


# ------------------------------------------------------------ synthetic rides
def _ride(days_ago, power, hr=(), cadence=(), rpe=None):
    return fe.Ride(
        when=NOW - dt.timedelta(days=days_ago), duration_s=len(power),
        power=power, heartrate=hr, cadence=cadence, rpe=rpe,
    )


def _effort_ride(days_ago, seconds, watts, base=150.0):
    """Ten easy minutes, one effort of ``seconds`` at ``watts``, ten easy."""
    return _ride(days_ago, [base] * 600 + [watts] * seconds + [base] * 600)


def _cp_rides(cp, wprime, days_ago=3):
    return [
        _effort_ride(days_ago + i, d, cp + wprime / d)
        for i, d in enumerate(fe.PD_DURATIONS)
    ]


def _steady_ride(days_ago, watts, bpm, minutes=60, cadence=None):
    n = minutes * 60
    power = [float(watts)] * n
    hr = [float(bpm)] * n
    cad = [] if cadence is None else cadence(n)
    return _ride(days_ago, power, hr, cad)


def _hr_history(recent_offset_bpm, anomalous_bpm=None):
    rides = []
    # Baseline: 3-7 weeks ago, HR = 60 + 0.5 * power.
    for i, watts in enumerate((150, 170, 190, 160, 180, 200)):
        rides.append(_steady_ride(20 + i * 4, watts, 60 + 0.5 * watts))
    # Recent fortnight: same relationship shifted by the offset.
    for i, watts in enumerate((160, 180, 200)):
        rides.append(_steady_ride(2 + i * 3, watts, 60 + 0.5 * watts + recent_offset_bpm))
    if anomalous_bpm is not None:
        rides.append(_steady_ride(1, 180, 60 + 0.5 * 180 + anomalous_bpm))
    return rides


# ------------------------------------------------------- 1. power-duration
def test_power_duration_fits_critical_power_above_current():
    sig = fe.power_duration_signal(_cp_rides(270, 15000), CURRENT, NOW)
    assert sig.estimate == pytest.approx(270 * fe.CP_TO_FTP, rel=0.03)
    assert sig.confidence > 0.6
    assert "critical power" in sig.reason


def test_power_duration_ignores_submaximal_efforts():
    """Training efforts well below FTP are a lower bound, not a decline."""
    sig = fe.power_duration_signal(_cp_rides(180, 8000), CURRENT, NOW)
    assert sig.estimate is None
    assert sig.confidence == 0.0
    assert "cannot tell" in sig.reason


def test_power_duration_needs_efforts():
    sig = fe.power_duration_signal([], CURRENT, NOW)
    assert sig.estimate is None and sig.confidence == 0.0


# --------------------------------------------------- 2. heart-rate efficiency
def test_lower_heart_rate_at_matched_power_raises_estimate():
    sig = fe.hr_efficiency_signal(_hr_history(-6), CURRENT, NOW)
    assert sig.estimate is not None and sig.estimate > CURRENT
    assert sig.confidence > 0
    assert "lower" in sig.reason


def test_higher_heart_rate_at_matched_power_lowers_estimate():
    sig = fe.hr_efficiency_signal(_hr_history(+6), CURRENT, NOW)
    assert sig.estimate < CURRENT


def test_unchanged_heart_rate_keeps_estimate():
    sig = fe.hr_efficiency_signal(_hr_history(0), CURRENT, NOW)
    assert sig.estimate == pytest.approx(CURRENT, rel=0.005)


def test_anomalous_heart_rate_ride_is_discounted():
    clean = fe.hr_efficiency_signal(_hr_history(0), CURRENT, NOW)
    sick = fe.hr_efficiency_signal(_hr_history(0, anomalous_bpm=30), CURRENT, NOW)
    assert "unusually high heart rate" in sick.reason
    # One feverish ride among four recent ones must not drag FTP down by its
    # full share: undiscounted it alone pulls the estimate down 8% (the
    # signal's clamp); down-weighted to a fifth it costs about 2%.
    assert 0 < (clean.estimate - sick.estimate) / CURRENT < 0.035


def test_rides_without_heart_rate_are_skipped():
    rides = [_ride((NOW - r.when).days, list(r.power)) for r in _hr_history(-6)]
    sig = fe.hr_efficiency_signal(rides, CURRENT, NOW)
    assert sig.estimate is None and sig.confidence == 0.0


def test_less_decoupling_nudges_up():
    def drifting(days_ago, drift_bpm):
        n = 3600
        power = [170.0] * n
        hr = [145.0 + drift_bpm * i / n for i in range(n)]
        return _ride(days_ago, power, hr)
    base = [drifting(20 + i * 5, 12) for i in range(6)]
    recent = [drifting(2 + i * 3, 2) for i in range(3)]
    sig = fe.hr_efficiency_signal(base + recent, CURRENT, NOW)
    assert "HR drift" in sig.reason
    assert sig.estimate > CURRENT


# ------------------------------------------------------ 3. RPE vs strain
def test_expected_rpe_calibration():
    assert fe.expected_rpe(0.65, 3600) == pytest.approx(3.5, abs=0.3)
    assert fe.expected_rpe(1.0, 3600) == pytest.approx(9.5, abs=0.1)
    assert fe.implied_intensity(fe.expected_rpe(0.8, 5400), 5400) == pytest.approx(0.8)


def _rated(rpe, if_=0.85, n=4):
    watts = CURRENT * if_
    return [_ride(2 + i * 5, [watts] * 3600, rpe=rpe) for i in range(n)]


def test_rides_that_feel_easy_raise_estimate():
    sig = fe.rpe_signal(_rated(4), CURRENT, NOW)
    assert sig.estimate > CURRENT
    assert "easier" in sig.reason


def test_rides_that_feel_hard_lower_estimate():
    sig = fe.rpe_signal(_rated(9), CURRENT, NOW)
    assert sig.estimate < CURRENT
    assert "harder" in sig.reason


def test_easy_rides_do_not_count_as_rpe_evidence():
    sig = fe.rpe_signal(_rated(1, if_=0.4), CURRENT, NOW)
    assert sig.estimate is None


# ------------------------------------------------ 4. cadence stability
def _threshold_ride(days_ago, cad_jitter):
    n = 1800
    power = [CURRENT * 0.95] * n
    cadence = [90.0 + (cad_jitter if i % 2 else -cad_jitter) for i in range(n)]
    return _ride(days_ago, power, cadence=cadence)


def test_steadier_cadence_near_threshold_nudges_up_a_little():
    rides = [_threshold_ride(20 + i * 6, 8) for i in range(3)]
    rides += [_threshold_ride(2 + i * 4, 3) for i in range(3)]
    sig = fe.cadence_signal(rides, CURRENT, NOW)
    assert CURRENT < sig.estimate <= CURRENT * (1 + fe.CAD_MAX_NUDGE)
    assert sig.confidence <= 0.25


def test_missing_cadence_degrades_gracefully():
    rides = [_ride(2 + i, [CURRENT * 0.95] * 1800) for i in range(6)]
    sig = fe.cadence_signal(rides, CURRENT, NOW)
    assert sig.estimate is None and sig.confidence == 0.0


# ------------------------------------------------------------- blend
def test_weekly_change_is_capped_at_three_percent():
    signals = [fe.Signal("power_duration", CURRENT * 1.25, 0.9, "big jump")]
    est = fe.blend(CURRENT, signals)
    assert est.capped
    assert est.direction == "up"
    assert est.proposed_ftp == round(CURRENT * (1 + fe.WEEKLY_CAP))
    assert any("limited to 3%" in r for r in est.reasons)


def test_downward_change_is_capped_too():
    signals = [fe.Signal("rpe", CURRENT * 0.7, 0.6, "felt awful"),
               fe.Signal("hr_efficiency", CURRENT * 0.7, 0.6, "hr high")]
    est = fe.blend(CURRENT, signals)
    assert est.direction == "down"
    assert est.proposed_ftp == round(CURRENT * (1 - fe.WEEKLY_CAP))


def test_no_data_is_unchanged_and_low_confidence():
    est = fe.estimate_ftp_from_rides([], CURRENT, NOW)
    assert est.direction == "unchanged"
    assert est.proposed_ftp == CURRENT
    assert est.low_confidence
    assert est.reasons  # still says why


def test_low_confidence_shrinks_the_move():
    weak = fe.blend(CURRENT, [fe.Signal("cadence", CURRENT * 1.01, 0.1, "x")])
    assert weak.low_confidence
    assert weak.direction == "unchanged"


def test_rides_outside_window_are_ignored():
    old = _cp_rides(300, 15000, days_ago=fe.WINDOW_DAYS + 5)
    est = fe.estimate_ftp_from_rides(old, CURRENT, NOW)
    assert est.rides == 0
    assert est.direction == "unchanged"


def test_all_signals_up_together_go_up_with_reasons():
    rides = _cp_rides(265, 15000) + _hr_history(-5) + _rated(5)
    est = fe.estimate_ftp_from_rides(rides, CURRENT, NOW)
    assert est.direction == "up"
    assert CURRENT < est.proposed_ftp <= round(CURRENT * 1.03)
    assert not est.low_confidence
    assert 1 <= len(est.reasons) <= 4


# ------------------------------------------------- DB, clock, suggestion
def _insert_ride(uid, when, power, hr=None, rpe=None, name="ride.fit"):
    streams = {"power": power}
    if hr is not None:
        streams["heartrate"] = hr
    aid = db.insert_activity(uid, {
        "dedup_hash": f"h-{uid}-{when.isoformat()}",
        "filename": name,
        "start_time": when.isoformat(),
        "duration_s": len(power),
        "distance_m": 0.0,
        "avg_power": sum(power) / len(power),
        "avg_hr": 0.0,
        "np": max(power),
        "if_": 0.0,
        "tss": 0.0,
        "streams": streams,
    })
    if rpe is not None:
        conn = db.connect()
        conn.execute("UPDATE activities SET rpe=? WHERE id=?", (rpe, aid))
        conn.commit()
        conn.close()
    return aid


def _seed_strong_rides(uid, now):
    """Rides whose 2-20 minute efforts imply an FTP well above 240 W."""
    for i, d in enumerate(fe.PD_DURATIONS):
        watts = 270 + 15000 / d
        _insert_ride(uid, now - dt.timedelta(days=2 + i),
                     [150.0] * 600 + [watts] * d + [150.0] * 600)


def test_weekly_check_due_logic(user_id):
    assert ftp_check.weekly_check_due(user_id, NOW)
    db.record_ftp_check(
        user_id, current_ftp=240, estimate_ftp=240, proposed_ftp=240,
        direction="unchanged", confidence=0.5, low_confidence=False,
        reasons=[], signals=[], checked=NOW,
    )
    assert not ftp_check.weekly_check_due(user_id, NOW)
    assert not ftp_check.weekly_check_due(user_id, NOW + dt.timedelta(days=6))
    assert ftp_check.weekly_check_due(user_id, NOW + dt.timedelta(days=7))


def test_run_weekly_check_only_runs_when_due(user_id):
    db.set_user_ftp_override(user_id, CURRENT)
    now = utc_now()
    assert ftp_check.run_weekly_check(user_id, now) is not None
    assert ftp_check.run_weekly_check(user_id, now + dt.timedelta(days=3)) is None
    assert ftp_check.run_weekly_check(user_id, now + dt.timedelta(days=7)) is not None
    assert len(db.ftp_checks_list(user_id)) == 2


def test_check_files_a_suggestion_and_never_applies_it(user_id):
    db.set_user_ftp_override(user_id, CURRENT)
    now = utc_now()
    _seed_strong_rides(user_id, now)
    row = ftp_check.run_weekly_check(user_id, now)
    assert row["direction"] == "up"
    assert CURRENT < row["proposed_ftp"] <= round(CURRENT * 1.03)
    pending = db.pending_ftp_suggestion(user_id)
    assert pending["id"] == row["suggestion_id"]
    assert pending["source"] == "weekly"
    assert pending["suggested_ftp"] == row["proposed_ftp"]
    # Nothing moved: the rider decides.
    assert db.get_user_settings(user_id)["ftp"] == CURRENT
    assert float(importer.current_ftp(user_id)) == CURRENT


def test_unchanged_check_files_no_suggestion_but_is_recorded(user_id):
    db.set_user_ftp_override(user_id, CURRENT)
    row = ftp_check.run_weekly_check(user_id, utc_now())
    assert row["direction"] == "unchanged"
    assert row["suggestion_id"] is None
    assert db.pending_ftp_suggestion(user_id) is None
    assert db.latest_ftp_check(user_id)["id"] == row["id"]


def test_declared_ramp_test_is_not_estimator_evidence(user_id):
    from wattracker.prescribe.planner import RAMP_TEST_NAME
    now = utc_now()
    _insert_ride(user_id, now - dt.timedelta(days=1), [400.0] * 1500,
                 name=f"Ride 2026-12-19 {RAMP_TEST_NAME}")
    _insert_ride(user_id, now - dt.timedelta(days=2), [200.0] * 1500)
    rides = ftp_check.rides_for_estimate(user_id, now)
    assert [max(r.power) for r in rides] == [200.0]


def test_rides_for_estimate_reads_workout_rating_and_window(user_id):
    now = utc_now()
    _insert_ride(user_id, now - dt.timedelta(days=3), [200.0] * 1800, rpe=6)
    _insert_ride(user_id, now - dt.timedelta(days=fe.WINDOW_DAYS + 3), [200.0] * 1800)
    rides = ftp_check.rides_for_estimate(user_id, now)
    assert len(rides) == 1
    assert rides[0].rpe == 6


# ------------------------------------------------------------ web routes
pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from wattracker.server import create_app  # noqa: E402


@pytest.fixture()
def client():
    with TestClient(create_app()) as c:
        c.post("/register", data={"username": "rider", "password": "password123"})
        uid = db.get_user_by_username("rider")["id"]
        db.complete_onboarding(uid)
        db.set_user_ftp_override(uid, CURRENT)
        c.uid = uid
        yield c


def _check(uid, direction, proposed, **kw):
    return db.record_ftp_check(
        uid, current_ftp=CURRENT, estimate_ftp=proposed, proposed_ftp=proposed,
        direction=direction, confidence=kw.get("confidence", 0.6),
        low_confidence=kw.get("low", False),
        reasons=kw.get("reasons", ["Power: best efforts fit a critical power of 260 W."]),
        signals=[], rides=5, checked=kw.get("checked"),
    )


def test_unchanged_notice_renders_on_dashboard(client):
    _check(client.uid, "unchanged", CURRENT, low=True)
    html = client.get("/").text
    assert "FTP check: Unchanged at 240 W" in html
    assert "checked" in html
    assert "Low confidence" in html
    assert "critical power of 260 W" in html
    assert "&#9679; unchanged" in html  # tile badge


def test_up_and_down_notices_render(client):
    _check(client.uid, "up", 247.0)
    html = client.get("/").text
    assert "FTP check: Up 240&rarr;247 W" in html
    assert "Use 247 W" in html
    assert "+7 W suggested" in html
    _check(client.uid, "down", 233.0)
    html = client.get("/").text
    assert "FTP check: Down 240&rarr;233 W" in html
    assert "Up 240" not in html  # the newer check retired the older notice


def test_dismissing_the_notice_hides_it_and_dismisses_suggestion(client):
    row = _check(client.uid, "up", 247.0)
    r = client.post("/ftp-check/dismiss", data={"check_id": row["id"]},
                    follow_redirects=False)
    assert r.status_code == 303
    assert db.pending_ftp_suggestion(client.uid) is None
    html = client.get("/").text
    assert "FTP check: Up" not in html
    assert db.get_user_settings(client.uid)["ftp"] == CURRENT


def test_dismiss_is_scoped_to_the_owner(client):
    other = db.create_user("other", "hash")
    row = _check(other, "up", 247.0)
    client.post("/ftp-check/dismiss", data={"check_id": row["id"]})
    assert db.latest_ftp_check(other)["dismissed"] is False
    assert db.pending_ftp_suggestion(other) is not None


def test_accepting_from_dashboard_applies_and_resets_clock(client):
    row = _check(client.uid, "up", 247.0)
    r = client.post("/ftp-suggestion", data={
        "suggestion_id": row["suggestion_id"], "action": "use", "next_path": "/",
    }, follow_redirects=False)
    assert r.headers["location"] == "/?ftp_suggestion=used"
    assert db.get_user_settings(client.uid)["ftp"] == 247.0
    latest = db.latest_ftp_check(client.uid)
    assert latest["kind"] == "reset" and latest["source"] == "suggestion"
    html = client.get("/?ftp_suggestion=used").text
    assert "FTP check: Up" not in html
    assert "Training FTP updated" in html


def test_manual_ftp_overwrites_and_resets_weekly_clock(client):
    six_days_ago = utc_now() - dt.timedelta(days=6)
    _check(client.uid, "up", 247.0, checked=six_days_ago)
    assert ftp_check.weekly_check_due(client.uid, utc_now() + dt.timedelta(days=1))
    client.post("/profile/ftp", data={"ftp": "255"})
    assert float(importer.current_ftp(client.uid)) == 255.0
    latest = db.latest_ftp_check(client.uid)
    assert latest["kind"] == "reset" and latest["current_ftp"] == 255.0
    # The weekly proposal is stale: the rider's number replaced it.
    assert db.pending_ftp_suggestion(client.uid) is None
    # Clock restarted from now, not from the check six days ago.
    assert not ftp_check.weekly_check_due(client.uid, utc_now() + dt.timedelta(days=1))
    assert ftp_check.weekly_check_due(client.uid, utc_now() + dt.timedelta(days=7))
    assert "&#9679; set" in client.get("/").text


def test_ramp_test_accept_resets_weekly_clock(client, monkeypatch):
    from wattracker import server as server_mod
    now = utc_now().replace(microsecond=0)
    from wattracker.prescribe.planner import RAMP_TEST_NAME
    aid = _insert_ride(client.uid, now, [200.0] * 1200,
                       name=f"Ride {now.date().isoformat()} {RAMP_TEST_NAME}")
    monkeypatch.setattr(server_mod.ramp_test_mod, "evaluate", lambda *a, **k: {
        "offer": True, "ftp": 262.0, "completed_ramp": True, "message": "",
    })
    r = client.post("/api/ftp/ramp-test/accept", json={"activity_id": aid})
    assert r.status_code == 200, r.text
    latest = db.latest_ftp_check(client.uid)
    assert latest["kind"] == "reset" and latest["source"] == "ramp_test"
    assert latest["current_ftp"] == 262.0


def test_ftp_series_carries_check_markers(client):
    _check(client.uid, "up", 247.0)
    data = client.get("/api/ftp_series").json()
    assert data["checks"][0]["direction"] == "up"
    assert data["checks"][0]["proposed_ftp"] == 247.0


def test_settings_page_names_weekly_suggestion(client):
    _check(client.uid, "up", 247.0, reasons=["Heart rate: lower at matched power."])
    html = client.get("/settings").text
    assert "This week&#39;s FTP check" in html or "This week's FTP check" in html
    assert "lower at matched power" in html


def test_daily_maintenance_runs_check_once_a_week(user_id, monkeypatch):
    from wattracker import server as server_mod
    monkeypatch.setattr(server_mod.importer, "run_auto_scan",
                        lambda: {"users": 0, "imported": 0, "completed": 0})
    monkeypatch.setattr(server_mod.races, "refresh_race_results",
                        lambda uid, respect_backoff=True: None)
    first = server_mod.run_daily_maintenance()
    second = server_mod.run_daily_maintenance()
    assert first["ftp_checked"] == 1
    assert second["ftp_checked"] == 0
    assert len(db.ftp_checks_list(user_id)) == 1


# ------------------------------------------------------------- migration
def test_v39_migration_adds_ftp_checks_and_suggestion_source(tmp_path):
    path = str(tmp_path / "v39.db")
    db.init_db(path)
    uid = db.create_user("v39-rider", "unused", path=path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO ftp_history(user_id,date,ftp_watts,source) VALUES (?,?,?,?)",
        (uid, "2026-12-01", 250.0, "manual"),
    )
    # Rebuild ftp_suggestions in its v39 shape (no source column).
    conn.execute("DROP TABLE ftp_suggestions")
    conn.execute(
        "CREATE TABLE ftp_suggestions (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "user_id INTEGER NOT NULL, batch_id INTEGER, current_ftp REAL NOT NULL, "
        "suggested_ftp REAL NOT NULL, workouts INTEGER NOT NULL, evidence TEXT NOT NULL, "
        "status TEXT NOT NULL DEFAULT 'pending', created TEXT NOT NULL, resolved TEXT)"
    )
    conn.execute(
        "INSERT INTO ftp_suggestions(user_id,current_ftp,suggested_ftp,workouts,"
        "evidence,created) VALUES (?,250,255,2,'[]','2026-12-01')", (uid,),
    )
    conn.execute("DROP TABLE ftp_checks")
    conn.execute("PRAGMA user_version = 39")
    conn.commit()
    conn.close()

    db.init_db(path)

    conn = sqlite3.connect(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 40
        assert conn.execute(
            "SELECT source, suggested_ftp FROM ftp_suggestions"
        ).fetchall() == [("rpe", 255.0)]
        assert conn.execute(
            "SELECT ftp_watts FROM ftp_history WHERE user_id=?", (uid,)
        ).fetchone()[0] == 250.0
        cols = {r[1] for r in conn.execute("PRAGMA table_info(ftp_checks)")}
        assert {"checked", "kind", "direction", "proposed_ftp", "suggestion_id",
                "dismissed", "reasons"} <= cols
    finally:
        conn.close()
