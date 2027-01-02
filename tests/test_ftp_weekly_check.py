"""Weekly test-free FTP re-estimation (issue #539)."""
import dataclasses
import datetime as dt
import sqlite3
import threading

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
    assert "not read as a drop" in sig.reason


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
    """A ride 10 bpm high (inside the 12 bpm fault limit) among three 4 bpm
    high ones counts at a fifth of its weight: undiscounted it would move the
    estimate a further ~1.7%, discounted ~0.5%."""
    clean = fe.hr_efficiency_signal(_hr_history(+4), CURRENT, NOW)
    sick = fe.hr_efficiency_signal(_hr_history(+4, anomalous_bpm=10), CURRENT, NOW)
    assert "unusually high heart rate" in sick.reason
    assert "counted less" in sick.reason
    assert 0 < (clean.estimate - sick.estimate) / CURRENT < 0.01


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


def _drifting_ride(days_ago, offset_bpm, drift_bpm, minutes=60, watts=180):
    """HR ``offset_bpm`` off its prediction on average over the blocks the
    signal compares, rising ``drift_bpm`` across them: changing the drift
    leaves the matched-power comparison alone."""
    n = minutes * 60
    mid, span = (fe.HR_WARMUP_S + n) / 2.0, float(n - fe.HR_WARMUP_S)
    hr = [60 + 0.5 * watts + offset_bpm + drift_bpm * (i - mid) / span
          for i in range(n)]
    return _ride(days_ago, [float(watts)] * n, hr)


def _hr_baseline():
    """Six drift-free baseline rides at HR = 60 + 0.5 * power."""
    return [_steady_ride(20 + i * 4, w, 60 + 0.5 * w)
            for i, w in enumerate((150, 170, 190, 160, 180, 200))]


def _decoupling(ride):
    blocks, possible = fe._steady_blocks(ride, CURRENT)
    return fe._ride_decoupling(ride, len(blocks), possible)


def _nudge(recent):
    """(nudge the recent rides' HR drift adds to the estimate, signal).

    Rides need an offset of a bpm or two the same way: a mean pointed only by
    the anomalous ride holds FTP before drift is read at all."""
    flat = _hr_baseline()
    for r in recent:
        hr = list(r.heartrate)
        mean = sum(hr[fe.HR_WARMUP_S:]) / (len(hr) - fe.HR_WARMUP_S)
        flat.append(_ride((NOW - r.when).days, r.power, [mean] * len(hr)))
    with_drift = fe.hr_efficiency_signal(_hr_baseline() + recent, CURRENT, NOW)
    without = fe.hr_efficiency_signal(flat, CURRENT, NOW)
    return (with_drift.estimate - without.estimate) / CURRENT, with_drift


@pytest.mark.parametrize("drift", [6, 30])
def test_decoupling_from_one_anomalous_ride_cannot_nudge_at_full_strength(drift):
    """Three short normal rides (too short to show drift) and one long one 10
    bpm high: all the drift evidence is anomalous, so weighting the mean
    cancels out and only the scaling holds it to a fifth. A 30 bpm drift would
    otherwise reach the full nudge."""
    short = [_steady_ride(d, w, 62 + 0.5 * w, minutes=30)
             for d, w in ((3, 160), (6, 180), (9, 200))]
    hot = _drifting_ride(1, 10, drift)
    dec = _decoupling(hot)
    assert dec > 1
    full = max(-fe.DECOUPLING_MAX_NUDGE, -fe.DECOUPLING_GAIN * dec)
    nudge, sig = _nudge(short + [hot])
    assert "counted less" in sig.reason
    assert nudge == pytest.approx(fe.HR_ANOMALY_WEIGHT * full, rel=0.01)


def test_decoupling_when_every_ride_is_anomalous_abstains():
    rides = [_drifting_ride(d, 10, 12) for d in (1, 4, 7)]
    assert all(_decoupling(r) > 1 for r in rides)
    sig = fe.hr_efficiency_signal(_hr_baseline() + rides, CURRENT, NOW)
    assert sig.estimate is None and sig.confidence == 0.0
    assert "not used this week" in sig.reason
    assert "HR drift" not in sig.reason


def test_decoupling_in_a_mixed_window_discounts_the_anomalous_ride():
    """The hot ride's drift counts at a fifth in the mean, the nudge keeps the
    share of the evidence left, and the reason quotes the same mean."""
    clean = [_drifting_ride(d, 2, 2) for d in (3, 6, 9)]
    hot = _drifting_ride(1, 10, 14)
    normal_dec, hot_dec = _decoupling(clean[0]), _decoupling(hot)
    w = fe.HR_ANOMALY_WEIGHT
    mean = (3 * normal_dec + w * hot_dec) / (3 + w)
    nudge, sig = _nudge(clean + [hot])
    assert nudge == pytest.approx(-fe.DECOUPLING_GAIN * mean * (3 + w) / 4, rel=0.01)
    assert f"HR drift on long steady rides {mean:.1f}% vs 0.0% before" in sig.reason
    assert "1 ride with unusually high heart rate" in sig.reason


def test_decoupling_of_normal_rides_is_undiscounted():
    # 2 bpm up: heart rate points down, and drift adds its full nudge.
    clean = [_drifting_ride(d, 2, 6) for d in (3, 6, 9)]
    nudge, _ = _nudge(clean)
    assert nudge == pytest.approx(
        -fe.DECOUPLING_GAIN * _decoupling(clean[0]), rel=0.01)


def test_decoupling_alone_never_sets_a_direction():
    """#540 review B2: heart rate the same at matched power, worse drift on
    long rides. The drift nudge alone used to put the estimate below current
    with 0 agreeing rides, and the reason read "the same (-0.6%)"."""
    rides = [_drifting_ride(d, 0, 12) for d in (3, 6, 9)]
    assert all(_decoupling(r) > 1 for r in rides)
    sig = fe.hr_efficiency_signal(_hr_baseline() + rides, CURRENT, NOW)
    assert sig.estimate == pytest.approx(CURRENT)
    assert "the same" in sig.reason and "%" not in sig.reason.split(";")[0]
    assert not fe._points_down(sig, CURRENT)


def test_decoupling_cannot_flip_the_direction_heart_rate_points():
    """Heart rate 1 bpm lower (up), drift much worse: the nudge may cancel
    the move but never turn it into a drop."""
    rides = [_drifting_ride(d, -1.2, 40) for d in (3, 6, 9)]
    sig = fe.hr_efficiency_signal(_hr_baseline() + rides, CURRENT, NOW)
    assert sig.estimate >= CURRENT


# ------------------------------------------------------ 3. RPE vs strain
def test_expected_rpe_calibration():
    # Pinned to the per-workout feedback's neutral (see the test below).
    assert fe.expected_rpe(fe.RPE_THRESHOLD_SESSION_IF, 3600) == pytest.approx(8.0)
    assert fe.expected_rpe(0.65, 3600) == pytest.approx(4.4, abs=0.1)
    assert fe.expected_rpe(1.0, 3600) == 10.0   # clamped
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
    signals = [fe.Signal("rpe", CURRENT * 0.7, 0.6, "felt awful", agreeing=2),
               fe.Signal("hr_efficiency", CURRENT * 0.7, 0.6, "hr high", agreeing=2)]
    est = fe.blend(CURRENT, signals)
    assert est.direction == "down"
    assert est.proposed_ftp == round(CURRENT * (1 - fe.WEEKLY_CAP))


def _pull(current, factor):
    """Effort ratings and heart rate both pointing at ``factor`` * current."""
    return [fe.Signal("rpe", current * factor, 0.6, "x", agreeing=2),
            fe.Signal("hr_efficiency", current * factor, 0.6, "y", agreeing=2)]


@pytest.mark.parametrize("current, low, high", [
    (250.0, 243.0, 257.0),      # 7.5 W: rounding would give 242 / 258
    (217.0, 211.0, 223.0),
    (100.0, 97.0, 103.0),       # 3% is a whole number of watts
    (200.0, 194.0, 206.0),
    (300.0, 291.0, 309.0),
    (249.6, 243.0, 257.0),      # 242.112 .. 257.088
    (250.4, 243.0, 257.0),      # 242.888 .. 257.912
    (216.7, 211.0, 223.0),      # 210.199 .. 223.201
])
def test_cap_is_rounded_inside_three_percent(current, low, high):
    for factor, limit in ((0.5, low), (1.5, high)):
        est = fe.blend(current, _pull(current, factor))
        assert est.capped
        assert est.proposed_ftp == limit


def test_whole_watt_caps_are_not_lost_to_float_error():
    """3% is a whole number of watts only at multiples of 100 W; a product
    landing just under it would cost a watt."""
    for current in range(100, 2001, 100):
        for sign in (1, -1):
            est = fe.blend(float(current), _pull(current, 1 + sign * 0.5))
            assert est.proposed_ftp == current + sign * 3 * current // 100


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
        user_id, expected_latest_id=db.latest_ftp_check_id(user_id),
        current_ftp=240, estimate_ftp=240, proposed_ftp=240,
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
    assert float(importer.scoring_ftp(user_id)) == CURRENT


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
        uid, expected_latest_id=db.latest_ftp_check_id(uid),
        current_ftp=CURRENT, estimate_ftp=proposed, proposed_ftp=proposed,
        direction=direction, confidence=kw.get("confidence", 0.6),
        low_confidence=kw.get("low", False),
        reasons=kw.get("reasons", ["Power: best efforts fit a critical power of 260 W."]),
        signals=[], rides=5, checked=kw.get("checked"),
    )


def test_unchanged_notice_renders_on_dashboard(client):
    _check(client.uid, "unchanged", CURRENT, low=True)
    html = client.get("/").text
    assert "Weekly FTP check: Unchanged at 240 W" in html
    assert "checked" in html
    assert "Low confidence" in html
    assert "critical power of 260 W" in html
    assert "&#9679; unchanged" in html  # tile badge


def test_up_and_down_notices_render(client):
    _check(client.uid, "up", 247.0)
    html = client.get("/").text
    assert "wattracker's suggestion: Up 240&rarr;247 W" in html
    assert "Use 247 W" in html
    assert "+7 W suggested" in html
    _check(client.uid, "down", 233.0)
    html = client.get("/").text
    assert "wattracker's suggestion: Down 240&rarr;233 W" in html
    assert "Up 240" not in html  # the newer check retired the older notice


def test_dismissing_the_notice_hides_it_and_dismisses_suggestion(client):
    row = _check(client.uid, "up", 247.0)
    r = client.post("/ftp-check/dismiss", data={"check_id": row["id"]},
                    follow_redirects=False)
    assert r.status_code == 303
    assert db.pending_ftp_suggestion(client.uid) is None
    html = client.get("/").text
    assert "suggestion: Up" not in html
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
        "suggestion_id": row["suggestion_id"], "decision": "use", "next_path": "/",
    }, follow_redirects=False)
    assert r.headers["location"] == "/?ftp_suggestion=used"
    assert db.get_user_settings(client.uid)["ftp"] == 247.0
    latest = db.latest_ftp_check(client.uid)
    assert latest["kind"] == "reset" and latest["source"] == "suggestion"
    html = client.get("/?ftp_suggestion=used").text
    assert "suggestion: Up" not in html
    assert "Training FTP updated" in html


def test_manual_ftp_overwrites_and_resets_weekly_clock(client):
    six_days_ago = utc_now() - dt.timedelta(days=6)
    _check(client.uid, "up", 247.0, checked=six_days_ago)
    assert ftp_check.weekly_check_due(client.uid, utc_now() + dt.timedelta(days=1))
    client.post("/profile/ftp", data={
        "ftp": "255", "ftp_original": "240",
        "ftp_version": str(db.latest_ftp_check_id(client.uid) or 0)})
    assert float(importer.scoring_ftp(client.uid)) == 255.0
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
    db.set_user_ftp_override(user_id, CURRENT)
    monkeypatch.setattr(server_mod.importer, "run_auto_scan",
                        lambda: {"users": 0, "imported": 0, "completed": 0})
    monkeypatch.setattr(server_mod.races, "refresh_race_results",
                        lambda uid, respect_backoff=True: None)
    first = server_mod.run_daily_maintenance()
    second = server_mod.run_daily_maintenance()
    assert first["ftp_checked"] == 1
    assert second["ftp_checked"] == 0
    assert len(db.ftp_checks_list(user_id)) == 1


# --------------------------------------- FTP changes while a check is running
def _during_estimate(monkeypatch, action):
    """Run ``action`` once the check has read FTP and is estimating."""
    real = ftp_check.estimate_ftp_from_rides

    def estimate(rides, current, now):
        result = real(rides, current, now)
        assert result.direction == "up"    # there is a suggestion to get wrong
        action()
        return result
    monkeypatch.setattr(ftp_check, "estimate_ftp_from_rides", estimate)


def _rows(uid):
    conn = db.connect()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM ftp_checks WHERE user_id=? ORDER BY id", (uid,))]
    finally:
        conn.close()


@pytest.mark.parametrize("earlier", [False, True])
def test_manual_ftp_during_the_estimate_discards_the_check(
        client, monkeypatch, earlier):
    now = utc_now()
    _seed_strong_rides(client.uid, now)
    if earlier:
        _check(client.uid, "up", 247.0, checked=now - dt.timedelta(days=8))
    seen = []

    def change_ftp():
        r = client.post("/profile/ftp", data={
            "ftp": "255", "ftp_original": "240",
            "ftp_version": str(db.latest_ftp_check_id(client.uid) or 0),
        }, follow_redirects=False)
        assert r.status_code == 303
        seen.append(_rows(client.uid))
    _during_estimate(monkeypatch, change_ftp)

    assert ftp_check.run_weekly_check(client.uid, now) is None
    rows = _rows(client.uid)
    assert rows == seen[0]                 # nothing written after the reset
    assert len(rows) == (2 if earlier else 1)
    assert rows[-1]["kind"] == "reset" and rows[-1]["current_ftp"] == 255.0
    assert db.pending_ftp_suggestion(client.uid) is None
    assert float(importer.scoring_ftp(client.uid)) == 255.0


def test_ramp_test_accepted_during_the_estimate_discards_the_check(
        client, monkeypatch):
    from test_ramp_test import _record_ramp_test
    now = utc_now()
    _seed_strong_rides(client.uid, now)
    aid, _ = _record_ramp_test(client.uid)
    seen = []

    def accept():
        r = client.post("/api/ftp/ramp-test/accept", json={"activity_id": aid})
        assert r.status_code == 200, r.text
        seen.append((r.json()["ftp"], _rows(client.uid)))
    _during_estimate(monkeypatch, accept)

    assert ftp_check.run_weekly_check(client.uid, now) is None
    measured, after_accept = seen[0]
    rows = _rows(client.uid)
    assert rows == after_accept
    assert rows[-1]["kind"] == "reset" and rows[-1]["source"] == "ramp_test"
    assert rows[-1]["current_ftp"] == measured
    assert db.pending_ftp_suggestion(client.uid) is None


def test_check_landing_just_before_an_ftp_save_is_retired(
        client, monkeypatch):
    """The FTP, its history row and the reset are one transaction
    (``db.set_rider_ftp``). A check recorded just before it is written, and
    the save that follows must retire it."""
    now = utc_now()
    _seed_strong_rides(client.uid, now)
    real = db.set_rider_ftp
    landed = []

    def save(*args, **kwargs):
        landed.append(ftp_check.run_weekly_check(client.uid, now))
        return real(*args, **kwargs)
    monkeypatch.setattr(db, "set_rider_ftp", save)
    # The check moves the FTP state on under the first save, which is refused;
    # entering the FTP again, on the page that answers with, applies it.
    for _ in range(2):
        client.post("/profile/ftp", data={
            "ftp": "255", "ftp_original": "240",
            "ftp_version": str(db.latest_ftp_check_id(client.uid) or 0)})

    assert landed[0]["suggestion_id"] is not None
    check, reset_row = _rows(client.uid)
    assert check["kind"] == "check" and check["dismissed"] == 1
    assert reset_row["kind"] == "reset"
    assert db.pending_ftp_suggestion(client.uid) is None


def _sweep(uid, now, results, key):
    try:
        results[key] = ftp_check.run_weekly_check(uid, now)
    except BaseException as exc:   # reported by the asserting thread
        results[key] = exc


def test_two_sweeps_estimating_at_once_record_one_check(user_id, monkeypatch):
    db.set_user_ftp_override(user_id, CURRENT)
    now = utc_now()
    _seed_strong_rides(user_id, now)
    barrier = threading.Barrier(2, timeout=30)
    _during_estimate(monkeypatch, barrier.wait)   # both are past the due check

    results = {}
    threads = [threading.Thread(target=_sweep, args=(user_id, now, results, i))
               for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    recorded = [r for r in results.values() if r is not None]
    assert len(results) == 2 and len(recorded) == 1, results
    rows = _rows(user_id)
    assert [r["id"] for r in rows] == [recorded[0]["id"]]
    assert db.pending_ftp_suggestion(user_id)["id"] == recorded[0]["suggestion_id"]


def test_check_recorded_between_due_and_estimate_blocks_the_second(
        user_id, monkeypatch):
    """One sweep passes the due check, then a second runs start to finish
    before the first reads anything else."""
    db.set_user_ftp_override(user_id, CURRENT)
    now = utc_now()
    _seed_strong_rides(user_id, now)
    is_due, resume = threading.Event(), threading.Event()
    real_due = ftp_check.weekly_check_due
    results = {}

    def due(uid, when=None):
        answer = real_due(uid, when)
        if threading.current_thread() is slow:
            is_due.set()
            assert resume.wait(30)
        return answer
    monkeypatch.setattr(ftp_check, "weekly_check_due", due)

    slow = threading.Thread(target=_sweep, args=(user_id, now, results, "slow"))
    slow.start()
    try:
        assert is_due.wait(30)
        fast = ftp_check.run_weekly_check(user_id, now)
    finally:
        resume.set()
        slow.join(60)
    assert fast is not None
    assert results == {"slow": None}
    assert [r["id"] for r in _rows(user_id)] == [fast["id"]]
    assert db.pending_ftp_suggestion(user_id)["id"] == fast["suggestion_id"]


def test_record_ftp_check_requires_the_expected_latest_id(user_id):
    """None says "no rows expected"; leaving it out is an error, not a skip."""
    fields = dict(current_ftp=240.0, estimate_ftp=240.0, proposed_ftp=240.0,
                  direction="unchanged", confidence=0.5, low_confidence=False,
                  reasons=[], signals=[])
    with pytest.raises(TypeError):
        db.record_ftp_check(user_id, **fields)
    first = db.record_ftp_check(user_id, expected_latest_id=None, **fields)
    assert first is not None
    assert db.record_ftp_check(user_id, expected_latest_id=None, **fields) is None
    # Another rider's rows are not this rider's.
    other = db.create_user("other", "hash")
    assert db.latest_ftp_check_id(other) is None
    assert db.record_ftp_check(
        user_id, expected_latest_id=first["id"], **fields) is not None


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
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 43
        assert conn.execute(
            "SELECT source, suggested_ftp FROM ftp_suggestions"
        ).fetchall() == [("rpe", 255.0)]
        assert conn.execute(
            "SELECT ftp_watts FROM ftp_history WHERE user_id=?", (uid,)
        ).fetchone()[0] == 250.0
        cols = {r[1] for r in conn.execute("PRAGMA table_info(ftp_checks)")}
        assert {"checked", "kind", "direction", "proposed_ftp", "suggestion_id",
                "dismissed", "reasons", "signals", "rpe_feedback"} <= cols
    finally:
        conn.close()


# ============================================================ revision 2
# Verifier findings on #540 (probe scripts est2.py / est3.py turned into
# tests) and the owner's decisions: one suggestion, no placeholder rider.
def _two_by_twenty(pct, ftp=200.0):
    """15 min easy, 2x20 at ``pct`` of FTP with 5 min between, 10 min easy."""
    return ([0.6 * ftp] * 900 + [pct * ftp] * 1200 + [0.5 * ftp] * 300
            + [pct * ftp] * 1200 + [0.5 * ftp] * 600)


@pytest.mark.parametrize("pct", [0.95, 0.98, 1.0, 1.02, 1.04])
def test_riding_at_or_above_ftp_never_produces_a_down(pct):
    """est2: 2x20 at 95-104% of FTP read as "down" through the 0.95-1.0 band."""
    rides = [fe.Ride(when=NOW - dt.timedelta(days=d), duration_s=4200,
                     power=_two_by_twenty(pct))
             for d in (2, 5, 9, 12, 16, 19, 23)]
    sig = fe.power_duration_signal(rides, 200.0, NOW)
    assert sig.estimate is None or sig.estimate >= 200.0
    assert fe.estimate_ftp_from_rides(rides, 200.0, NOW).direction != "down"


def test_power_duration_counts_only_at_or_above_current():
    """A fit a little below FTP (the old 0.95-1.0 "in line" band) is not
    evidence, even when two rides each held a 5-minute effort above the
    current FTP's curve: the fit says about 234 W, and below 240 W the signal
    abstains rather than voting down."""
    cp = CURRENT / fe.CP_TO_FTP * 0.99
    offsets = {120: -5, 180: 0, 300: 15, 600: -5, 900: -5, 1200: -5}
    rides = [_effort_ride(2 + i + rep * 7, d, cp + 15000 / d + offsets[d], base=100.0)
             for rep in range(2) for i, d in enumerate(fe.PD_DURATIONS)]
    fit = fe._pd_fit(fe._combine_bests([fe._ride_bests(r, CURRENT, NOW) for r in rides]))
    assert 0.95 * CURRENT <= fit[0] < CURRENT
    sig = fe.power_duration_signal(rides, CURRENT, NOW)
    assert sig.estimate is None and sig.confidence == 0.0


def test_rpe_model_uses_the_per_workout_feedback_neutral():
    """RPE 8 on a full-dose threshold session is neutral, as in
    importer._neutral_rpe; the weekly model used to read it as "harder"."""
    from wattracker.ble.runner import flatten_session
    from wattracker.metrics.power import normalized_power
    from wattracker.prescribe.planner import build_workout

    session = build_workout("threshold", 60)
    blocks, total = flatten_session(session)
    power = []
    for start, end, kind, value in blocks:
        n = end - start
        if kind == "ramp":
            lo, hi = value
            power += [CURRENT * (lo + (hi - lo) * i / max(1, n - 1)) for i in range(n)]
        else:
            power += [CURRENT * value] * n
    assert normalized_power(power) / CURRENT == pytest.approx(
        fe.RPE_THRESHOLD_SESSION_IF, abs=0.002)
    neutral = importer._neutral_rpe("threshold", importer.FTP_REFERENCE_HARD_SECONDS["threshold"])
    assert neutral == 8

    untyped = [fe.Ride(when=NOW - dt.timedelta(days=2 + 4 * i), duration_s=total,
                       power=power, rpe=8) for i in range(4)]
    assert fe.rpe_signal(untyped, CURRENT, NOW).estimate == pytest.approx(CURRENT, rel=0.005)
    # A typed VO2max ride rated at its own neutral (9) is neutral too.
    typed = [fe.Ride(when=NOW - dt.timedelta(days=2 + 4 * i), duration_s=total,
                     power=power, rpe=9, neutral_rpe=9) for i in range(4)]
    assert fe.rpe_signal(typed, CURRENT, NOW).estimate == pytest.approx(CURRENT)


@pytest.mark.parametrize("rpe, direction", [(6, "up"), (7, "up"), (8, "unchanged")])
def test_rpe_on_hard_intervals_reads_against_the_threshold_neutral(rpe, direction):
    """est3: RPE 8 on 2x20 at FTP read as "down"; past a full threshold dose
    anything from the neutral up to the curve is neutral."""
    rides = []
    for d in (2, 5, 9, 12, 16, 19, 23, 27, 31, 35):
        p = _two_by_twenty(1.0)
        rides.append(fe.Ride(when=NOW - dt.timedelta(days=d), duration_s=len(p),
                             power=p, heartrate=[60 + 0.5 * x for x in p],
                             cadence=[90.0] * len(p), rpe=rpe))
    assert fe.estimate_ftp_from_rides(rides, 200.0, NOW).direction == direction


def test_power_outliers_and_dropout_spikes_are_rejected():
    """5000 W for 20 minutes and a single 65535 W sample are faults."""
    faulty = [_ride(2 + i, [150.0] * 600 + [5000.0] * 1200 + [150.0] * 600)
              for i in range(3)]
    spiky = [_ride(8 + i, [150.0] * 1000 + [65535.0] + [150.0] * 1000)
             for i in range(3)]
    est = fe.estimate_ftp_from_rides(faulty + spiky, CURRENT, NOW)
    assert est.direction == "unchanged"
    text = " ".join(est.reasons + [s.reason for s in est.signals])
    for absurd in ("5000", "4750", "65535", "1638"):
        assert absurd not in text
    assert fe.clean_power([100, None, float("nan"), -5, 2500, 65535]).tolist()[0] == 100
    assert sum(1 for v in fe.clean_power([100, 2500, 65535]) if v == v) == 1


def test_an_implausible_effort_for_its_duration_is_ignored():
    """1500 W held for 20 minutes is under the spike cap but not an effort."""
    rides = [_ride(2 + i, [150.0] * 600 + [1500.0] * 1200 + [150.0] * 600)
             for i in range(3)]
    sig = fe.power_duration_signal(rides, CURRENT, NOW)
    assert sig.estimate is None or sig.estimate < CURRENT * 1.5


def test_a_single_ride_cannot_raise_ftp():
    one = [_ride(2, [150.0] * 600 + [400.0] * 120 + [150.0] * 300
                 + [330.0] * 300 + [150.0] * 300 + [290.0] * 1200 + [150.0] * 600)]
    sig = fe.power_duration_signal(one, CURRENT, NOW)
    assert sig.estimate is None
    assert "2 that agree" in sig.reason
    assert fe.estimate_ftp_from_rides(one, CURRENT, NOW).direction == "unchanged"
    # The same effort on two separate days is corroborated.
    two = one + [fe.Ride(when=NOW - dt.timedelta(days=6), duration_s=one[0].duration_s,
                         power=one[0].power)]
    assert fe.power_duration_signal(two, CURRENT, NOW).estimate > CURRENT


def test_one_easy_rating_cannot_raise_ftp():
    rides = [_ride(2, [CURRENT * 0.85] * 3600, rpe=3),
             _ride(6, [CURRENT * 0.85] * 3600, rpe=8)]
    sig = fe.rpe_signal(rides, CURRENT, NOW)
    assert sig.estimate == CURRENT
    assert "holding" in sig.reason


def test_one_low_heart_rate_ride_cannot_raise_ftp():
    rides = _hr_history(0)
    # Make only the newest recent ride efficient.
    rides[-1] = _steady_ride(2, 200, 60 + 0.5 * 200 - 10)
    sig = fe.hr_efficiency_signal(rides, CURRENT, NOW)
    assert sig.estimate == pytest.approx(CURRENT)


@pytest.mark.parametrize("current", [float(w) for w in range(150, 400, 7)] + [217.0, 212.4])
def test_rounding_never_exceeds_the_weekly_cap(current):
    for factor in (1.5, 0.5):
        # Ratings and heart rate both, so a drop is not held back.
        est = fe.blend(current, [fe.Signal("rpe", current * factor, 0.9, "x", agreeing=2),
                                 fe.Signal("hr_efficiency", current * factor, 0.9, "x", agreeing=2)])
        assert abs(est.proposed_ftp - current) <= current * fe.WEEKLY_CAP + 1e-9


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), 0.0, -10.0])
def test_nan_and_nonsense_ftp_are_rejected(bad, user_id):
    with pytest.raises(ValueError):
        fe.blend(bad, [])
    with pytest.raises(ValueError):
        fe.estimate_ftp_from_rides([], bad, NOW)
    with pytest.raises(ValueError):
        db.record_ftp_clock_reset(user_id, bad, "manual")
    with pytest.raises(ValueError):
        db.record_ftp_check(
            user_id, expected_latest_id=db.latest_ftp_check_id(user_id),
            current_ftp=bad, estimate_ftp=None, proposed_ftp=240.0,
            direction="unchanged", confidence=0, low_confidence=True,
            reasons=[], signals=[],
        )
    assert db.latest_ftp_check(user_id) is None


def test_cadence_is_computed_and_logged_but_weighted_zero(user_id):
    assert fe.SIGNAL_WEIGHTS["cadence"] == 0.0
    assert fe.SIGNAL_WEIGHTS["hr_efficiency"] == 0.5
    assert fe.HR_MAX_SHIFT == 0.05
    assert fe.WEEKLY_CAP == 0.03
    rides = [_threshold_ride(20 + i * 6, 8) for i in range(3)]
    rides += [_threshold_ride(2 + i * 4, 3) for i in range(3)]
    est = fe.estimate_ftp_from_rides(rides, CURRENT, NOW)
    cadence = next(s for s in est.signals if s.name == "cadence")
    assert cadence.estimate > CURRENT          # still computed
    assert est.direction == "unchanged"        # and moves nothing
    assert not any(r.startswith("Cadence") for r in est.reasons)


def test_check_row_logs_every_signal_and_the_rpe_feedback_proposal(user_id, monkeypatch):
    """So later ramp tests can score the weekly blend against RPE feedback."""
    db.set_user_ftp_override(user_id, CURRENT)
    monkeypatch.setattr(importer, "rpe_feedback_proposal", lambda uid, now: {
        "current": CURRENT, "proposed": 252.0, "rider_owned": True,
        "ftp_date": "2026-12-01", "chosen": [], "summary": [{"rpe": 6}],
    })
    row = ftp_check.run_weekly_check(user_id, utc_now())
    stored = db.latest_ftp_check(user_id)
    assert stored["id"] == row["id"]
    assert stored["rpe_feedback"] == {
        "current_ftp": CURRENT, "proposed_ftp": 252.0, "direction": "up",
        "workouts": [{"rpe": 6}],
    }
    names = [s["name"] for s in stored["signals"]]
    assert names == ["power_duration", "hr_efficiency", "rpe", "cadence"]
    assert all({"estimate", "confidence", "reason", "rides"} <= set(s) for s in stored["signals"])


def test_check_without_rpe_feedback_evidence_logs_none(user_id):
    db.set_user_ftp_override(user_id, CURRENT)
    ftp_check.run_weekly_check(user_id, utc_now())
    assert db.latest_ftp_check(user_id)["rpe_feedback"]["proposed_ftp"] is None


def test_rider_without_an_ftp_is_not_checked(user_id):
    """No placeholder rider: nothing entered, no ramp test, no check."""
    assert not importer.has_ftp_basis(user_id)
    assert ftp_check.run_weekly_check(user_id, utc_now(), force=True) is None
    assert db.latest_ftp_check(user_id) is None


def test_every_check_supersedes_a_pending_suggestion(user_id):
    """One suggestion: even an unchanged check retires an older proposal,
    including a legacy one RPE feedback filed before #540."""
    db.set_user_ftp_override(user_id, CURRENT)
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO ftp_suggestions(user_id,current_ftp,suggested_ftp,workouts,"
            "evidence,created,source) VALUES (?,240,252,2,'[]','2026-12-01','rpe')",
            (user_id,),
        )
        conn.commit()
    row = ftp_check.run_weekly_check(user_id, utc_now())
    assert row["direction"] == "unchanged"
    assert db.pending_ftp_suggestion(user_id) is None
    with db.connect() as conn:
        assert conn.execute("SELECT status FROM ftp_suggestions WHERE user_id=?",
                            (user_id,)).fetchone()[0] == "superseded"
    weekly = _check(user_id, "up", 247.0)["suggestion_id"]
    assert db.pending_ftp_suggestion(user_id)["id"] == weekly
    ftp_check.run_weekly_check(user_id, utc_now(), force=True)
    assert db.pending_ftp_suggestion(user_id) is None


def test_new_rides_and_the_sweep_never_restart_the_clock(user_id, monkeypatch):
    """#540 revision 7: the passive estimate is never written, so a new ride
    no longer moves an estimated FTP, restarts the weekly clock or retires the
    pending suggestion (it used to, on any whole-watt move)."""
    db.add_ftp_entry(user_id, "2026-12-01", CURRENT, "estimated")
    stale = _check(user_id, "up", 247.0)
    _insert_ride(user_id, utc_now() - dt.timedelta(days=1), [330.0] * 3600)
    monkeypatch.setattr(importer, "scan_activities", lambda *a, **k: {})
    importer.run_auto_scan()
    assert db.latest_ftp_check(user_id)["id"] == stale["id"]
    assert db.pending_ftp_suggestion_by_id(user_id, stale["suggestion_id"]) is not None
    assert db.latest_ftp(user_id)["ftp_watts"] == CURRENT


def test_profile_ftp_reset_is_refused_and_changes_nothing(client):
    """Owner decision (#540 revision 8): no FTP reset. A posted reset (an old
    form, a stale tab) is a 400 that leaves the override, the history, the
    weekly clock and the pending suggestion exactly as they were."""
    db.add_ftp_entry(client.uid, "2026-11-01", 230.0, "manual")
    row = _check(client.uid, "up", 247.0)
    history = db.ftp_history_list(client.uid)
    r = client.post("/profile/ftp", data={"action": "reset"}, follow_redirects=False)
    assert r.status_code == 400
    assert "FTP reset is no longer available" in r.text
    assert db.get_user_settings(client.uid)["ftp"] == CURRENT
    assert db.ftp_history_list(client.uid) == history
    assert db.latest_ftp_check(client.uid)["id"] == row["id"]
    assert db.pending_ftp_suggestion_by_id(client.uid, row["suggestion_id"]) is not None
    assert importer.training_ftp(client.uid) == CURRENT
    page = client.get("/profile").text
    assert 'value="reset"' not in page.split('id="hr-zone-title"')[0]


def test_a_stale_suggestion_is_not_applied_from_the_wrong_base(client):
    row = _check(client.uid, "up", 247.0)
    # FTP changed behind the suggestion's back (no reset row written).
    db.set_user_ftp_override(client.uid, 260.0)
    r = client.post("/ftp-suggestion", data={
        "suggestion_id": row["suggestion_id"], "decision": "use", "next_path": "/",
    }, follow_redirects=False)
    assert r.headers["location"] == "/?ftp_suggestion=stale"
    assert db.get_user_settings(client.uid)["ftp"] == 260.0
    assert db.pending_ftp_suggestion(client.uid) is None
    assert "worked out from an FTP you" in client.get(r.headers["location"]).text


@pytest.fixture()
def fresh_client():
    with TestClient(create_app()) as c:
        c.post("/register", data={"username": "newrider", "password": "password123"})
        c.uid = db.get_user_by_username("newrider")["id"]
        yield c


def test_setup_manual_ftp_restarts_the_clock(fresh_client):
    stale = _check(fresh_client.uid, "up", 247.0)
    r = fresh_client.post("/setup/complete", data={
        "weight_kg": "70", "ftp_choice": "manual", "manual_ftp": "255",
        "zwiftpower": "no",
    })
    assert r.status_code == 200
    latest = db.latest_ftp_check(fresh_client.uid)
    assert latest["kind"] == "reset" and latest["current_ftp"] == 255.0
    assert db.pending_ftp_suggestion_by_id(fresh_client.uid, stale["suggestion_id"]) is None


def test_setup_offers_a_ramp_test_and_refuses_the_placeholder(fresh_client):
    page = fresh_client.get("/setup").text
    assert 'value="ramp_test"' in page
    refused = fresh_client.post("/setup/complete", data={
        "weight_kg": "70", "ftp_choice": "estimated", "zwiftpower": "no",
    })
    assert refused.status_code == 400
    done = fresh_client.post("/setup/complete", data={
        "weight_kg": "70", "ftp_choice": "ramp_test", "zwiftpower": "no",
    })
    assert done.status_code == 200
    assert "Your first ride is the ramp test" in done.text
    assert db.onboarding_complete(fresh_client.uid)
    assert not importer.has_ftp_basis(fresh_client.uid)


def test_first_ride_without_an_ftp_must_be_the_ramp_test(fresh_client):
    page = fresh_client.get("/ride").text
    assert 'id="rideNeedsFtp"' in page
    with fresh_client.websocket_connect("/ride/ws?type=endurance&minutes=30") as ws:
        first = ws.receive_json()
    assert first["status"] == "error"
    assert "Ramp test" in first["error"]
    from wattracker.prescribe.planner import RAMP_TEST_KEY
    with fresh_client.websocket_connect(f"/ride/ws?type={RAMP_TEST_KEY}&minutes=30") as ws:
        assert ws.receive_json()["status"] == "workout"
    # Simulate records nothing real, so it stays open as a preview.
    with fresh_client.websocket_connect("/ride/ws?type=endurance&minutes=30&sim=1") as ws:
        assert ws.receive_json()["status"] == "workout"

    db.set_user_ftp_override(fresh_client.uid, 230.0)
    assert 'id="rideNeedsFtp"' not in fresh_client.get("/ride").text
    with fresh_client.websocket_connect("/ride/ws?type=endurance&minutes=30") as ws:
        assert ws.receive_json()["status"] == "workout"


# ============================================================ revision 3
# Verifier findings on #540, second round (probes a.py, b.py, mig.db).
def test_first_cut_v40_database_gains_rpe_feedback_and_checks_work(tmp_path):
    """mig.db: a database that ran 7fde46d's v40 has ftp_checks without
    rpe_feedback, and every weekly check's INSERT failed on it silently."""
    path = str(tmp_path / "v40.db")
    db.init_db(path)
    uid = db.create_user("v40-rider", "unused", path=path)
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE ftp_checks DROP COLUMN rpe_feedback")
    conn.execute(
        "INSERT INTO ftp_checks(user_id,checked,kind,current_ftp,proposed_ftp,"
        "direction) VALUES (?,'2026-12-01T00:00:00','reset',250,250,'set')", (uid,),
    )
    conn.execute("PRAGMA user_version = 40")
    conn.commit()
    conn.close()

    db.init_db(path)

    conn = sqlite3.connect(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 43
        cols = {r[1] for r in conn.execute("PRAGMA table_info(ftp_checks)")}
        assert "rpe_feedback" in cols
        assert conn.execute("SELECT count(*) FROM ftp_checks").fetchone()[0] == 1
    finally:
        conn.close()
    row = db.record_ftp_check(
        uid, expected_latest_id=db.latest_ftp_check_id(uid, path=path),
        current_ftp=250.0, estimate_ftp=255.0, proposed_ftp=255.0,
        direction="up", confidence=0.6, low_confidence=False, reasons=["r"],
        signals=[], rides=3, rpe_feedback={"proposed_ftp": None}, path=path,
    )
    assert row["rpe_feedback"] == {"proposed_ftp": None}
    # Running the chain again over a current database changes nothing.
    db.init_db(path)


def _at_ftp_rides(recent_rpe, recent_hr_bump, recent_days=(2, 5, 9, 12)):
    """a.py: 2x20 at FTP every few days for five weeks, HR and RPE from the
    rider; the recent ones hotter (HR up) and rated harder."""
    rides = []
    for d in sorted(set(recent_days) | {16, 19, 23, 27, 31, 35}):
        p = _two_by_twenty(1.0)
        recent = d in recent_days
        bump = recent_hr_bump if recent else 0
        rides.append(fe.Ride(
            when=NOW - dt.timedelta(days=d), duration_s=len(p), power=p,
            heartrate=[60 + 0.5 * x + bump for x in p],
            rpe=recent_rpe if recent else 8,
        ))
    return rides


@pytest.mark.parametrize("rpe, bump", [(9, 5), (10, 0), (10, 5), (8, 5)])
def test_riding_at_ftp_floors_the_result_against_hr_and_rpe(rpe, bump):
    """Revision 4: holding 200 W for 20 minutes shows FTP >= 190 W, not >=
    200 W. Hotter, harder-rated rides may take one capped step this week, and
    repeated weekly checks on the same rides stop at the floor."""
    rides = _at_ftp_rides(rpe, bump)
    est = fe.estimate_ftp_from_rides(rides, 200.0, NOW)
    assert est.proposed_ftp >= 194.0
    current = 200.0
    for _ in range(8):
        current = fe.estimate_ftp_from_rides(rides, current, NOW).proposed_ftp
    assert current >= 190.0


def test_floor_needs_two_recent_threshold_rides():
    """One hold is a day, and holds older than a fortnight are not current:
    neither stops HR and RPE evidence from lowering FTP."""
    down = [fe.Signal("rpe", 170.0, 0.6, "hard", agreeing=2),
            fe.Signal("hr_efficiency", 170.0, 0.6, "hr high", agreeing=2)]
    # 192 W FTP, evidence at 170 W: the cap alone allows 187 W.
    assert fe.blend(192.0, down, holds=[200.0]).proposed_ftp == 187.0
    # Two 200 W holds: FTP is at least 190 W.
    assert fe.blend(192.0, down, holds=[200.0, 200.0]).proposed_ftp == 190.0
    one_recent = _at_ftp_rides(10, 5, recent_days=(2,))
    assert fe.threshold_holds(one_recent, 200.0, NOW) == [200.0]


def test_floor_never_caps_an_increase():
    signals = [fe.Signal("power_duration", 230.0, 0.9, "up")]
    est = fe.blend(200.0, signals, holds=[200.0, 205.0])
    assert est.direction == "up"
    assert not any(r.startswith("Held") for r in est.reasons)


def test_threshold_hold_ignores_dropouts():
    """30 s of 0 W inside a 20-minute hold at 96% is a dropout, not easing
    off: averaged in as 0 W it would read 187 W, under the 95% bar."""
    p = [120.0] * 600 + [192.0] * 600 + [0.0] * 30 + [192.0] * 600 + [120.0] * 600
    ride = fe.Ride(when=NOW - dt.timedelta(days=2), duration_s=len(p), power=p)
    assert fe.held_for_20(ride) == pytest.approx(192.0)
    assert fe.threshold_holds([ride, ride], 200.0, NOW) == [192.0, 192.0]
    # Mostly dropout is not a hold at all.
    gappy = [192.0 if i % 4 else 0.0 for i in range(2400)]
    assert fe.held_for_20(fe.Ride(when=NOW, duration_s=2400, power=gappy)) == 0.0


def test_most_rides_with_anomalous_hr_make_the_signal_abstain():
    """b.py: 9 bpm higher on every recent ride (heat, illness, strap) used to
    be "counted less" at full confidence and still pull FTP down 5%."""
    sig = fe.hr_efficiency_signal(_hr_history(+9), CURRENT, NOW)
    assert sig.estimate is None and sig.confidence == 0.0
    assert "not used this week" in sig.reason
    assert "counted less" not in sig.reason
    assert fe.blend(CURRENT, [sig]).direction == "unchanged"


def test_one_anomalous_ride_lowers_hr_confidence_in_absolute_terms():
    clean = fe.hr_efficiency_signal(_hr_history(0), CURRENT, NOW)
    sick = fe.hr_efficiency_signal(_hr_history(0, anomalous_bpm=10), CURRENT, NOW)
    assert "counted less" in sick.reason
    assert sick.confidence < clean.confidence * 0.8


@pytest.mark.parametrize("offset", [-15, -25, 20, 40])
def test_implausible_hr_shift_at_matched_power_abstains(offset):
    """A 15 bpm drop at matched power in a fortnight is not fitness."""
    sig = fe.hr_efficiency_signal(_hr_history(offset), CURRENT, NOW)
    assert sig.estimate is None and sig.confidence == 0.0
    assert "sensor fault or illness" in sig.reason
    assert "counted less" not in sig.reason


def test_plausible_hr_shift_still_counts():
    sig = fe.hr_efficiency_signal(_hr_history(-10), CURRENT, NOW)
    assert sig.estimate > CURRENT and sig.confidence > 0


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_blend_ignores_non_finite_signals(bad):
    """a.py: a NaN estimate came out as a +3% step."""
    for sig in (fe.Signal("power_duration", bad, 0.9, "x"),
                fe.Signal("power_duration", 260.0, bad, "x")):
        est = fe.blend(200.0, [sig])
        assert est.direction == "unchanged" and est.proposed_ftp == 200.0
    good = fe.Signal("rpe", 210.0, 0.6, "y")
    est = fe.blend(200.0, [fe.Signal("power_duration", bad, 0.9, "x"), good])
    assert est.proposed_ftp == fe.blend(200.0, [good]).proposed_ftp


# ============================================================ revision 4
# Verifier round 4 on #540 (probe scripts h.py, p.py, s.py).
def _hr_offsets(offsets, watts=(160, 180, 200, 170, 190, 150)):
    """h.py: the six-ride baseline plus one recent ride per offset (bpm)."""
    rides = [_steady_ride(20 + i * 4, w, 60 + 0.5 * w)
             for i, w in enumerate((150, 170, 190, 160, 180, 200))]
    rides += [_steady_ride(2 + i * 3, watts[i], 60 + 0.5 * watts[i] + off)
              for i, off in enumerate(offsets)]
    return rides


@pytest.mark.parametrize("offsets", [(-30, -30, 20, 20), (-13, -13, -13),
                                     (12.5, 12.5, 12.5)])
def test_hr_faults_are_excluded_per_ride_before_averaging(offsets):
    """-30,-30,+20,+20 averaged to a plausible -5 bpm (after the anomaly
    weighting, -23) and raised FTP; each ride is now checked on its own."""
    sig = fe.hr_efficiency_signal(_hr_offsets(offsets), CURRENT, NOW)
    assert sig.estimate is None and sig.confidence == 0.0
    assert "sensor fault or illness" in sig.reason
    assert fe.blend(CURRENT, [sig]).direction == "unchanged"


@pytest.mark.parametrize("offsets", [(-15, -15, 0, 0), (15, 15, 0, 0, 0)])
def test_hr_figure_comes_from_the_clean_rides_only(offsets):
    """-15,-15,0,0 read as "8 bpm lower" and +5%; the two clean rides say
    nothing changed."""
    sig = fe.hr_efficiency_signal(_hr_offsets(offsets), CURRENT, NOW)
    assert sig.estimate == pytest.approx(CURRENT)
    assert "left out" in sig.reason
    assert "lower" not in sig.reason and "higher" not in sig.reason
    assert "counted less" not in sig.reason
    assert fe.blend(CURRENT, [sig]).direction == "unchanged"


def test_hr_left_out_rides_do_not_cancel_into_a_false_zero():
    """+15,+15,-2,-2,-2 read as "0 bpm higher ... counted less" and down."""
    sig = fe.hr_efficiency_signal(_hr_offsets((15, 15, -2, -2, -2)), CURRENT, NOW)
    assert sig.estimate > CURRENT
    assert "2 bpm lower" in sig.reason
    assert "2 rides more than 12 bpm off left out" in sig.reason
    assert "counted less" not in sig.reason


@pytest.mark.parametrize("offsets", [(0, 0, 11, 11), (0, 0, 0, 11, 11),
                                     (-1, -1, 11, 11)])
def test_anomalous_rides_do_not_count_toward_agreement(offsets):
    """0,0,+11,+11: two rides with fever-high HR were the only ones pointing
    down, and still lowered FTP."""
    sig = fe.hr_efficiency_signal(_hr_offsets(offsets), CURRENT, NOW)
    assert sig.estimate == pytest.approx(CURRENT)
    # -1,-1,+11,+11 weighs to a mean just under 1 bpm: neutral rather than
    # "holding", and either way no direction.
    assert "holding" in sig.reason or "the same" in sig.reason
    assert fe.blend(CURRENT, [sig]).direction == "unchanged"


def test_hr_under_one_bpm_is_neutral():
    """A mean offset that rounds to 0 bpm neither claims a direction nor
    moves the estimate (+0.4 bpm used to give "0 bpm higher" and -0.4%)."""
    sig = fe.hr_efficiency_signal(_hr_offsets((0.4, 0.4, 0.4)), CURRENT, NOW)
    assert sig.estimate == pytest.approx(CURRENT)
    assert "same as 2-7 weeks ago" in sig.reason
    assert "0 bpm" not in sig.reason
    assert "%" not in sig.reason


def test_counted_less_only_when_a_ride_was_down_weighted():
    plain = fe.hr_efficiency_signal(_hr_offsets((3, 3, 3)), CURRENT, NOW)
    assert "counted less" not in plain.reason
    left_out = fe.hr_efficiency_signal(_hr_offsets((3, 3, 3, 30)), CURRENT, NOW)
    assert "counted less" not in left_out.reason
    assert "left out" in left_out.reason
    discounted = fe.hr_efficiency_signal(_hr_offsets((3, 3, 3, 10)), CURRENT, NOW)
    assert "counted less" in discounted.reason


def test_floor_is_95_percent_of_the_second_best_hold():
    assert fe.threshold_floor([150.0, 200.0, 190.0], 250.0) == pytest.approx(180.5)
    assert fe.threshold_floor([300.0], 250.0) is None   # one ride cannot set it
    assert fe.threshold_floor([], 250.0) is None


def test_floor_is_capped_at_the_current_ftp():
    assert fe.threshold_floor([230.0, 230.0], 200.0) == pytest.approx(200.0)


def test_floor_has_no_qualification_gate():
    """Any 20-minute hold counts: 94% of FTP used to be thrown away."""
    easy = [fe.Ride(when=NOW - dt.timedelta(days=d), duration_s=4200,
                    power=_two_by_twenty(0.94)) for d in (2, 5)]
    assert fe.threshold_holds(easy, 200.0, NOW) == [188.0, 188.0]


def test_floor_reason_names_the_hold_and_the_floor():
    down = [fe.Signal("rpe", 150.0, 0.9, "hard", agreeing=2),
            fe.Signal("hr_efficiency", 150.0, 0.9, "higher", agreeing=2)]
    est = fe.blend(185.0, down, holds=[190.0, 190.0, 170.0])
    assert est.reasons[0] == "Held 190 W for 20 min on 2 rides → FTP at least 180 W."
    # 180.5 W is the floor: whole watts round up to it, not down past it.
    assert est.proposed_ftp == 181.0


def _overstated_rides():
    """p.py F6: FTP set 8% high (true ~185 W). Planned 2x20 at 95% (190 W),
    rated 10 with HR 7 bpm up in the last fortnight."""
    rides = []
    for d in (2, 5, 9, 12):
        p = _two_by_twenty(0.95)
        rides.append(fe.Ride(when=NOW - dt.timedelta(days=d), duration_s=len(p),
                             power=p, heartrate=[60 + 0.5 * x + 7 for x in p],
                             rpe=10))
    for d in (16, 19, 23, 27, 31, 35):
        p = _two_by_twenty(0.95)
        rides.append(fe.Ride(when=NOW - dt.timedelta(days=d), duration_s=len(p),
                             power=p, heartrate=[60 + 0.5 * x for x in p], rpe=9))
    return rides


def test_detrained_rider_holding_190_can_come_down_to_about_180():
    """The old floor held this rider at 200 W for good, because 190 W was
    within 95% of FTP. Holding 190 W shows FTP >= 180.5 W, so weekly checks
    step down to it and stop there."""
    rides = _overstated_rides()
    first = fe.estimate_ftp_from_rides(rides, 200.0, NOW)
    assert first.direction == "down" and first.proposed_ftp == 194.0
    current = 200.0
    for _ in range(8):
        est = fe.estimate_ftp_from_rides(rides, current, NOW)
        current = est.proposed_ftp
    # It steps down while the ratings still clear RPE_MIN_EFFECT_POINTS and
    # stops when they read "about as hard" (#540 review B2) - above the
    # 180.5 W floor either way.
    assert 181.0 <= current < 194.0
    assert est.direction == "unchanged"


def test_floor_cannot_lift_the_result():
    """The floor only blocks drops. Two 230 W holds at a 200 W FTP, with no
    other signal, leave FTP unchanged: a raise has to come from the
    power-duration signal, never from the floor."""
    est = fe.blend(200.0, [], holds=[230.0, 230.0])
    assert est.direction == "unchanged" and est.proposed_ftp == 200.0
    assert not any(r.startswith("Held ") for r in est.reasons)


def test_floor_rounding_never_turns_a_drop_into_a_raise():
    """At 250.4 W the floor is capped at 250.4, and ceil() of that is 251:
    a floored drop came out as "up" 251 W. The floor's whole-watt bound
    stops at the rounded current FTP."""
    down = [fe.Signal("rpe", 235.0, 0.8, "r", agreeing=3),
            fe.Signal("hr_efficiency", 235.0, 0.8, "h", agreeing=3)]
    est = fe.blend(250.4, down, holds=[266.0, 265.0])
    assert est.direction == "unchanged" and est.proposed_ftp == 250.0


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), 0.0])
def test_blend_ignores_non_finite_holds(bad):
    """p.py F7: two NaN holds floored the result and printed "Held nan W"."""
    down = [fe.Signal("hr_efficiency", 190.0, 0.6, "x", agreeing=2),
            fe.Signal("rpe", 190.0, 0.6, "x", agreeing=2)]
    est = fe.blend(200.0, down, holds=[bad, bad])
    assert est.direction == "down"
    assert not any("nan" in r or "inf" in r for r in est.reasons)
    # One real hold and a NaN is still one hold: no floor.
    assert fe.blend(200.0, down, holds=[bad, 200.0]).direction == "down"


def _spiky(watts, every, n=3600):
    p = [float(watts)] * n
    for i in range(0, n, every):
        p[i] = 1999.0
    return p


@pytest.mark.parametrize("every", [20, 30, 40, 60])
def test_spikes_under_the_cutoff_do_not_inflate_a_hold(every):
    """s.py / p.py F4: 1999 W samples every 30 s lifted a 150 W ride to a
    212 W hold (every 20 s: 242 W)."""
    ride = fe.Ride(when=NOW - dt.timedelta(days=1), duration_s=3600,
                   power=_spiky(150.0, every))
    assert fe.held_for_20(ride) == pytest.approx(150.0)


def test_random_spikes_on_three_percent_of_samples_are_removed():
    import random
    rng = random.Random(540)
    p = [150.0] * 3600
    for i in rng.sample(range(3600), 108):
        p[i] = 1999.0
    assert fe.held_for_20(fe.Ride(when=NOW, duration_s=3600, power=p)) == \
        pytest.approx(150.0)


@pytest.mark.parametrize("every", [30, 40, 60])
def test_spikes_do_not_move_any_signal(every):
    """s.py: the same week with spikes came out "up" on power and with
    heart rate and RPE silenced; without them it is "down"."""
    def week(spiky):
        p = _spiky(150.0, every) if spiky else [150.0] * 3600
        rides = [_ride(d, p, hr=[60 + 0.5 * 150 + 6] * 3600, rpe=9)
                 for d in (1, 4, 8, 11)]
        rides += [_ride(d, [150.0] * 3600, hr=[60 + 0.5 * 150] * 3600, rpe=6)
                  for d in (18, 22, 26, 30, 34, 38)]
        return fe.estimate_ftp_from_rides(rides, 200.0, NOW)
    with_spikes, without = week(True), week(False)
    assert with_spikes.direction == without.direction == "down"
    assert with_spikes.proposed_ftp == without.proposed_ftp
    for a, b in zip(with_spikes.signals, without.signals):
        assert a.estimate == pytest.approx(b.estimate), a.name


def test_spike_cleaning_keeps_real_efforts():
    """A 20 s sprint, a 2-minute effort and a pedal stroke after coasting are
    the rider, not spikes."""
    p = ([150.0] * 300 + [600.0] * 20 + [150.0] * 300 + [450.0] * 120
         + [150.0] * 300 + [0.0] * 60 + [240.0] + [0.0] * 60)
    assert fe.clean_power(p).tolist() == p


# ============================================================ revision 5
# Owner decision: a drop needs effort ratings AND heart rate pointing down.
_RECENT_WATTS = 180.0


def _expected_rpe():
    return round(fe.expected_rpe(_RECENT_WATTS / CURRENT, 3600))


def _drop_week(hr_off=None, rpe=None, recent=3):
    """Six unrated baseline rides 20-40 days back, then ``recent`` rated
    60-minute rides at 180 W. ``hr_off`` is their heart rate above the
    baseline line in bpm; None means no heart rate on any ride."""
    with_hr = hr_off is not None
    rides = []
    for i, w in enumerate((150, 170, 190, 160, 180, 200)):
        r = _steady_ride(20 + i * 4, w, 60 + 0.5 * w)
        rides.append(r if with_hr else dataclasses.replace(r, heartrate=()))
    for i in range(recent):
        r = _steady_ride(2 + i * 3, _RECENT_WATTS,
                         60 + 0.5 * _RECENT_WATTS + (hr_off or 0))
        if not with_hr:
            r = dataclasses.replace(r, heartrate=())
        rides.append(dataclasses.replace(r, rpe=rpe))
    return fe.estimate_ftp_from_rides(rides, CURRENT, NOW)


def _signal(est, name):
    return next(s for s in est.signals if s.name == name)


def test_rides_felt_harder_but_heart_rate_normal_is_no_drop():
    est = _drop_week(hr_off=0, rpe=_expected_rpe() + 3)
    assert _signal(est, "rpe").estimate < CURRENT          # ratings say down
    assert est.direction == "unchanged" and est.proposed_ftp == CURRENT
    assert est.reasons[0] == "Rides felt harder, but heart rate does not confirm it — no drop."


def test_heart_rate_higher_but_rides_felt_normal_is_no_drop():
    est = _drop_week(hr_off=6, rpe=_expected_rpe())
    assert _signal(est, "hr_efficiency").estimate < CURRENT  # HR says down
    assert est.direction == "unchanged" and est.proposed_ftp == CURRENT
    assert est.reasons[0].startswith("Heart rate is higher at matched power, "
                                     "but rides did not feel harder")


def test_ratings_and_heart_rate_both_down_is_a_drop():
    est = _drop_week(hr_off=6, rpe=_expected_rpe() + 3)
    assert est.direction == "down" and est.proposed_ftp < CURRENT
    assert not any("no drop" in r for r in est.reasons)


def test_no_heart_rate_two_harder_rides_is_no_drop():
    est = _drop_week(hr_off=None, rpe=_expected_rpe() + 3, recent=2)
    assert _signal(est, "hr_efficiency").abstain == "no_data"
    assert _signal(est, "rpe").estimate < CURRENT
    assert est.direction == "unchanged"
    assert "a drop needs 3" in est.reasons[0]


def test_no_heart_rate_three_harder_rides_is_a_drop():
    est = _drop_week(hr_off=None, rpe=_expected_rpe() + 3, recent=3)
    assert _signal(est, "hr_efficiency").abstain == "no_data"
    assert est.direction == "down" and est.proposed_ftp < CURRENT


def test_heart_rate_set_aside_as_anomalous_blocks_a_ratings_drop():
    """Heat, illness or a strap fault is missing confirmation, not a rider
    without heart rate: three harder rides do not drop on ratings alone."""
    est = _drop_week(hr_off=10, rpe=_expected_rpe() + 3, recent=3)
    hr = _signal(est, "hr_efficiency")
    assert hr.estimate is None and hr.abstain == "anomalous"
    assert est.direction == "unchanged" and est.proposed_ftp == CURRENT
    assert "heart rate was set aside" in est.reasons[0]


def test_rpe_alone_with_no_heart_rate_signal_at_all():
    """No hr_efficiency signal in the list is no heart-rate data: RPE alone
    drops only with RPE_ONLY_DROP_RIDES agreeing rides (it used to raise
    AttributeError)."""
    three = fe.blend(250.0, [fe.Signal("rpe", 200.0, 0.8, "r",
                                       agreeing=fe.RPE_ONLY_DROP_RIDES)])
    assert three.direction == "down" and three.proposed_ftp < 250.0
    two = fe.blend(250.0, [fe.Signal("rpe", 200.0, 0.8, "r",
                                     agreeing=fe.RPE_ONLY_DROP_RIDES - 1)])
    assert two.direction == "unchanged" and two.proposed_ftp == 250.0
    assert "a drop needs 3" in two.reasons[0]


def test_raises_are_not_gated_on_heart_rate():
    est = fe.blend(CURRENT, [fe.Signal("rpe", CURRENT * 1.2, 0.9, "easier")])
    assert est.direction == "up"


# Owner decision: setup pre-fills the estimate and stores it as the rider's
# own; existing auto-estimated riders are left as they are and asked once.
def test_setup_confirming_the_prefilled_estimate_is_a_manual_ftp(fresh_client, monkeypatch):
    monkeypatch.setattr(importer, "recent_best_effort_ftp", lambda user_id: 211.6)
    page = fresh_client.get("/setup").text
    assert "Based on your past rides: 212 W. Edit or confirm." in page
    assert 'value="estimated"' not in page
    r = fresh_client.post("/setup/complete", data={
        "weight_kg": "70", "ftp_choice": "manual", "manual_ftp": "212",
        "zwiftpower": "no",
    })
    assert r.status_code == 200
    uid = fresh_client.uid
    assert importer.rider_owns_ftp(uid)
    assert db.latest_ftp(uid)["source"] == "manual"
    reset = db.latest_ftp_check(uid)
    assert reset["kind"] == "reset" and reset["source"] == "manual"
    assert reset["current_ftp"] == 212.0
    assert ftp_check.confirm_prompt(uid) is None


def test_setup_ftp_refuses_the_retired_estimated_choice(fresh_client, monkeypatch):
    monkeypatch.setattr(importer, "recent_best_effort_ftp", lambda user_id: 211.6)
    r = fresh_client.post("/setup/ftp", data={"choice": "estimated"})
    assert r.status_code == 400
    assert db.latest_ftp(fresh_client.uid) is None
    assert db.latest_ftp_check(fresh_client.uid) is None


@pytest.fixture()
def estimated_client(fresh_client):
    """A rider who finished setup on the old "use the estimate" choice."""
    db.complete_onboarding(fresh_client.uid)
    db.add_ftp_entry(fresh_client.uid, "2026-12-01", 231.6, "estimated")
    return fresh_client


def test_auto_estimated_rider_is_left_alone_and_asked_once(estimated_client):
    uid = estimated_client.uid
    assert not importer.rider_owns_ftp(uid)
    assert ftp_check.confirm_prompt(uid) == {"ftp": 232}
    html = estimated_client.get("/").text
    assert "Confirm your FTP: 232 W" in html
    assert importer.scoring_ftp(uid) == pytest.approx(231.6)   # nothing changed


def test_confirming_makes_the_ftp_the_riders_own(estimated_client):
    """Confirm stores the value the prompt showed, computed server-side: a
    posted ``ftp`` (here a tampered 300) is ignored (#540 revision 7)."""
    uid = estimated_client.uid
    r = estimated_client.post("/ftp-confirm", data={"answer": "confirm", "ftp": "300"},
                              follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/?ftp_confirm=confirmed"
    assert db.get_user_settings(uid)["ftp"] == 232.0
    latest = db.latest_ftp(uid)
    assert latest["source"] == "manual" and latest["ftp_watts"] == 232.0
    assert importer.rider_owns_ftp(uid)
    reset = db.latest_ftp_check(uid)
    assert reset["kind"] == "reset" and reset["source"] == "manual"
    assert ftp_check.confirm_prompt(uid) is None
    assert "Confirm your FTP" not in estimated_client.get("/").text


@pytest.mark.parametrize("answer", ["keep", "", "Confirm"])
def test_keeping_it_automatic_is_refused(estimated_client, answer):
    """#540 revision 7: nothing updates FTP automatically, so "Keep it
    automatic" is gone from the prompt and the server refuses it."""
    uid = estimated_client.uid
    page = estimated_client.get("/").text
    assert "Keep it automatic" not in page and 'value="keep"' not in page
    r = estimated_client.post("/ftp-confirm", data={"answer": answer},
                              follow_redirects=False)
    assert r.status_code == 400
    assert db.get_user_settings(uid)["ftp"] is None
    assert not db.ftp_confirm_answered(uid)
    assert db.latest_ftp_check(uid) is None          # the clock was not touched
    assert ftp_check.confirm_prompt(uid) == {"ftp": 232}


def test_the_prompt_stays_and_the_estimate_is_frozen_until_answered(
    estimated_client, monkeypatch,
):
    """Until the rider confirms or enters an FTP, the prompt keeps showing and
    their estimated FTP keeps working for rides, unchanged: a much stronger
    ride imported and a daily sweep later, it is still 231.6 W."""
    uid = estimated_client.uid
    _insert_ride(uid, utc_now() - dt.timedelta(days=1), [320.0] * 3600)
    monkeypatch.setattr(importer, "scan_activities", lambda *a, **k: {})
    importer.run_auto_scan()
    for _ in range(2):
        assert "Confirm your FTP: 232 W" in estimated_client.get("/").text
    assert db.ftp_history_list(uid) == [
        {"date": "2026-12-01", "ftp_watts": 231.6, "source": "estimated"}
    ]
    assert importer.scoring_ftp(uid) == pytest.approx(231.6)
    assert importer.has_ftp_basis(uid)
    with estimated_client.websocket_connect("/ride/ws?type=endurance&minutes=30") as ws:
        assert ws.receive_json()["status"] == "workout"


def test_setting_ftp_elsewhere_answers_the_prompt_for_good(estimated_client):
    """Typed on Profile, then the override cleared: still not asked again."""
    uid = estimated_client.uid
    estimated_client.post("/profile/ftp", data={"ftp": "250"})
    db.set_user_ftp_override(uid, None)
    assert ftp_check.confirm_prompt(uid) is None


def test_no_prompt_for_a_rider_who_owns_their_ftp_or_is_mid_setup(fresh_client):
    uid = fresh_client.uid
    db.add_ftp_entry(uid, "2026-12-01", 231.6, "estimated")
    assert ftp_check.confirm_prompt(uid) is None      # setup not finished
    db.complete_onboarding(uid)
    db.set_user_ftp_override(uid, 240.0)
    assert ftp_check.confirm_prompt(uid) is None      # their own FTP


def test_v41_database_gains_the_confirm_column(tmp_path):
    path = str(tmp_path / "v41.db")
    db.init_db(path)
    uid = db.create_user("v41-rider", "unused", path=path)
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE users DROP COLUMN ftp_confirm_answered")
    conn.execute("PRAGMA user_version = 41")
    conn.commit()
    conn.close()

    db.init_db(path)

    conn = sqlite3.connect(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 43
        assert conn.execute(
            "SELECT ftp_confirm_answered FROM users WHERE id=?", (uid,)
        ).fetchone() == (None,)
    finally:
        conn.close()
    assert db.ftp_confirm_answered(uid, path=path) is False
    assert db.answer_ftp_confirm(uid, path=path) is True
    assert db.answer_ftp_confirm(uid, path=path) is False   # once
    assert db.ftp_confirm_answered(uid, path=path) is True


# ============================================================ revision 7
# Owner decision A on #540: FTP changes only when the rider types one, accepts
# a ramp test or accepts wattracker's suggestion. Nothing changes it on its own.
def test_a_held_back_drop_does_not_also_cite_the_floor():
    """When the floor binds but still allows a drop, and the drop is then held
    back, the hold-back decided the result: only its reason is shown."""
    signals = [
        fe.Signal("rpe", 200.0, 0.8, "rpe reason", agreeing=3),
        fe.Signal("hr_efficiency", 250.0, 0.6, "hr reason", agreeing=2),
    ]
    est = fe.blend(250.0, signals, holds=[250.0, 250.0])
    assert est.direction == "unchanged" and est.proposed_ftp == 250.0
    assert est.reasons[0] == "Rides felt harder, but heart rate does not confirm it — no drop."
    assert not any("for 20 min" in reason for reason in est.reasons)


def test_a_floor_that_decides_is_still_cited():
    """The floor alone pins the result at current: its reason stays."""
    signals = [
        fe.Signal("rpe", 200.0, 0.8, "rpe reason", agreeing=3),
        fe.Signal("hr_efficiency", 200.0, 0.6, "hr reason", agreeing=2),
    ]
    est = fe.blend(250.0, signals, holds=[270.0, 266.0])
    assert est.direction == "unchanged" and est.proposed_ftp == 250.0
    assert est.reasons[0].startswith("Held 266 W for 20 min on 2 rides")


@pytest.mark.parametrize("route", ["profile", "suggestion", "confirm"])
def test_every_rider_ftp_route_records_a_manual_history_row(fresh_client, route):
    """Nothing in the background mirrors a typed FTP into history any more
    (that was ``evaluate_ftp``), so each route that sets the override writes
    the rider's own row itself - which the FTP chart and the per-date rescore
    read."""
    uid = fresh_client.uid
    db.complete_onboarding(uid)
    db.add_ftp_entry(uid, "2026-12-01", 231.6, "estimated")
    if route == "profile":
        fresh_client.post("/profile/ftp", data={"ftp": "250"})
        expected = 250.0
    elif route == "suggestion":
        row = db.record_ftp_check(
            uid, expected_latest_id=db.latest_ftp_check_id(uid),
            current_ftp=231.6, estimate_ftp=238.0, proposed_ftp=238.0,
            direction="up", confidence=0.7, low_confidence=False, reasons=[],
            signals=[], rides=3,
        )
        fresh_client.post("/ftp-suggestion", data={
            "suggestion_id": row["suggestion_id"], "decision": "use", "next_path": "/",
        })
        expected = 238.0
    else:
        fresh_client.post("/ftp-confirm", data={"answer": "confirm"})
        expected = 232.0
    assert db.get_user_settings(uid)["ftp"] == expected
    latest = db.latest_ftp(uid)
    assert latest["source"] == "manual" and latest["ftp_watts"] == expected
