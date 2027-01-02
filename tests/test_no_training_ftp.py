"""A rider with no FTP of their own has no training FTP (#540 revision 8).

Under the owner's rules an FTP is typed, or comes from a ramp test taken as
the first ride. ``importer.current_ftp`` used to fall back to the live
estimate from past rides, which drifted with every import (237 -> 304 W in
the verifier's run) and was shown as "Training FTP" and used to prescribe,
export and adapt. Now ``training_ftp`` is None for such a rider and only
``scoring_ftp`` (scoring imported rides, the setup prefill) keeps the
estimate.
"""
import datetime as dt
import re

import pytest
from fastapi.testclient import TestClient

from wattracker import db, ftp_check
from wattracker.analysis import pipeline, zones
from wattracker.ingest import importer
from wattracker.metrics.power import DEFAULT_FTP
from wattracker.prescribe import adapt, reflow
from wattracker.server import create_app
from wattracker.timeutil import utc_now


def _hard_ride(uid, days_ago, watts, minutes=30):
    """A ride whose best 20 minutes give the passive estimator ~0.95x watts."""
    when = utc_now() - dt.timedelta(days=days_ago)
    seconds = minutes * 60
    return db.insert_activity(uid, {
        "dedup_hash": f"h-{uid}-{days_ago}-{watts}",
        "filename": f"ride-{days_ago}.fit",
        "start_time": when.replace(microsecond=0).isoformat(),
        "duration_s": seconds, "distance_m": 0.0,
        "avg_power": float(watts), "avg_hr": 0.0, "np": float(watts),
        "if_": 0.0, "tss": 0.0,
        "streams": {"power": [float(watts)] * seconds},
    })


@pytest.fixture()
def client():
    with TestClient(create_app()) as c:
        c.post("/register", data={"username": "rider", "password": "password123"})
        uid = db.get_user_by_username("rider")["id"]
        db.complete_onboarding(uid)
        c.uid = uid
        yield c


# ------------------------------------------------------------- resolution
def test_rides_alone_give_a_scoring_estimate_but_no_training_ftp(client):
    uid = client.uid
    _hard_ride(uid, 3, 250)
    first = importer.scoring_ftp(uid)
    _hard_ride(uid, 1, 320)
    second = importer.scoring_ftp(uid)
    # The estimate still scores imports, and it drifts with them...
    assert second > first > DEFAULT_FTP
    # ...which is exactly why it is nobody's training FTP.
    assert importer.training_ftp(uid) is None
    assert importer.has_ftp_basis(uid) is False
    assert pipeline.build_state(uid).ftp is None
    assert pipeline.build_state(uid).to_dict()["ftp"] is None


def test_a_typed_ftp_is_the_training_ftp(client):
    _hard_ride(client.uid, 1, 320)
    db.set_user_ftp_override(client.uid, 231.0)
    assert importer.training_ftp(client.uid) == 231.0
    assert pipeline.build_state(client.uid).ftp == 231.0


def test_a_legacy_estimate_below_the_floor_is_no_ftp(client):
    """It must not fall through to the moving estimate either."""
    uid = client.uid
    _hard_ride(uid, 1, 300)
    db.add_ftp_entry(uid, "2020-01-01", 0.64, "estimated")
    assert importer.scoring_ftp(uid) > 250      # scoring may still estimate
    assert importer.training_ftp(uid) is None
    assert importer.has_ftp_basis(uid) is False
    assert pipeline.build_state(uid).ftp is None


# --------------------------------------------------------------- dashboard
def test_dashboard_tile_says_no_ftp_yet(client):
    _hard_ride(client.uid, 1, 300)
    page = client.get("/").text
    tile = re.search(r'class="card dash-tile-ftp".*?</div>', page, re.S).group(0)
    assert "No FTP yet" in tile
    assert "take a ramp test or enter one" in tile
    assert 'href="/profile"' in tile
    assert not re.search(r"\d+(\.\d+)? W</span>", tile)


def test_dashboard_tile_shows_a_typed_ftp(client):
    db.set_user_ftp_override(client.uid, 231.0)
    page = client.get("/").text
    tile = re.search(r'class="card dash-tile-ftp".*?</div>', page, re.S).group(0)
    assert "231.0 W" in tile
    assert "No FTP yet" not in tile


def test_settings_and_profile_say_no_ftp_yet(client):
    _hard_ride(client.uid, 1, 300)
    settings = client.get("/settings").text
    assert "No FTP yet" in settings
    profile = client.get("/profile").text
    assert 'id="noFtpYet"' in profile
    assert zones.resolve_current_ftp(client.uid)["available"] is False


# ------------------------------------------------- legacy implausible row
def test_legacy_implausible_estimate_gets_the_set_your_ftp_prompt(client):
    uid = client.uid
    db.add_ftp_entry(uid, "2020-01-01", 0.64, "estimated")
    assert ftp_check.confirm_prompt(uid) == {"ftp": None}
    page = client.get("/").text
    assert "No FTP yet: take a ramp test or enter one" in page
    assert "Confirm 1 W" not in page and "Confirm 0 W" not in page
    # Confirming has nothing to confirm: it sends the rider to Profile and
    # writes nothing.
    response = client.post(
        "/ftp-confirm", data={"answer": "confirm"}, follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/profile"
    assert db.get_user_settings(uid).get("ftp") is None
    assert importer.training_ftp(uid) is None


def test_a_plausible_legacy_estimate_still_gets_the_confirm_prompt(client):
    db.add_ftp_entry(client.uid, "2020-01-01", 222.0, "estimated")
    assert ftp_check.confirm_prompt(client.uid) == {"ftp": 222}


# ------------------------------------------------ prescribe / export / adapt
def _plan_form():
    return {
        "name": "Base", "weeks": "4", "hours_per_week": "6",
        "hit_days_per_week": "1", "days": ["0", "2", "4"],
    }


def test_plan_generation_refuses_without_a_training_ftp(client):
    _hard_ride(client.uid, 1, 300)
    page = client.post("/generate/plan", data=_plan_form()).text
    assert "No FTP yet: take a ramp test or enter one" in page
    assert db.list_plans(client.uid) == []


def test_plan_generation_stamps_the_training_ftp(client):
    _hard_ride(client.uid, 1, 320)
    db.set_user_ftp_override(client.uid, 231.0)
    client.post("/generate/plan", data=_plan_form())
    (plan,) = db.list_plans(client.uid)
    rows = db.plan_workouts_for_plan(client.uid, plan["id"])
    assert rows and {r["export_ftp"] for r in rows} == {231.0}


def test_single_workout_generation_refuses_without_a_training_ftp(client):
    _hard_ride(client.uid, 1, 300)
    page = client.post("/generate", data={"duration_min": "60"}).text
    assert "No FTP yet: take a ramp test or enter one" in page
    assert client.uid not in client.app.state.last


def _seed_plan(uid, export_ftp=231.0):
    db.set_user_ftp_override(uid, export_ftp)
    recipe = reflow.build_recipe([0, 1, 2, 3, 4, 5, 6], 6.0, 2)
    from wattracker.prescribe import plan as planmod

    start = utc_now().date() - dt.timedelta(days=utc_now().weekday())
    generated = planmod.generate_plan(
        "Base", start, 4, recipe["days_of_week"], recipe["hours_per_week"],
        recipe["hit_days_per_week"], model=recipe["model"],
    )
    plan_id = db.create_plan(uid, "Base", generated["start_date"], 4,
                             model=generated["model"], recipe=recipe)
    from wattracker.prescribe import zwo

    for w in generated["workouts"]:
        db.add_plan_workout(
            plan_id, uid, w["date"], w["name"], w["type"], w["duration_s"],
            w["tss"], zwo.zwo_string(w["session"]), variant=w.get("variant"),
            origin=reflow.GENERATED, export_ftp=export_ftp,
        )
    # The rider loses their FTP basis (an unusable legacy row, no override).
    db.set_user_ftp_override(uid, None)
    return plan_id


def test_adaptation_skips_and_says_so_without_a_training_ftp(client):
    uid = client.uid
    plan_id = _seed_plan(uid)
    before = db.plan_workouts_for_plan(uid, plan_id, include_zwo=True)
    state = pipeline.build_state(uid)
    state.overreach = True   # would ease every upcoming workout
    summary = adapt.apply_adaptations(uid, state)
    assert summary["adjusted"] == 0
    assert summary["no_ftp"] is True
    assert db.plan_workouts_for_plan(uid, plan_id, include_zwo=True) == before
    banner = adapt.banner_for(state, summary)
    assert "no FTP yet" in banner["ftp_note"]


def test_reflow_refuses_without_a_training_ftp(client):
    uid = client.uid
    plan_id = _seed_plan(uid)
    before = db.plan_workouts_for_plan(uid, plan_id, include_zwo=True)
    result = reflow.reflow_plan(uid, plan_id)
    assert result == {"status": "not_reflowable", "reason": "no_ftp"}
    assert db.plan_workouts_for_plan(uid, plan_id, include_zwo=True) == before


def test_plan_workout_detail_has_no_watt_targets_without_a_training_ftp(client):
    uid = client.uid
    plan_id = _seed_plan(uid)
    _hard_ride(uid, 1, 300)
    row = db.plan_workouts_for_plan(uid, plan_id)[0]
    detail = client.get(f"/api/plan/workout/{row['id']}").json()
    assert detail["ftp"] is None
    assert detail["profile"] == []
    for seg in detail["segments"]:
        assert seg["watts"] is None and seg["watts_low"] is None
        assert seg["watts_on"] is None


# ------------------------------------------------------------------ rides
def test_a_no_ftp_ramp_test_starts_from_the_estimate_from_rides(client):
    """#540 revision 9: a strong rider with no FTP is not faced with an
    overlong ramp from 200 W. The start is ``scoring_ftp``, and it stays a
    start: nothing is stored and there is still no training FTP."""
    uid = client.uid
    _hard_ride(uid, 1, 320)
    before = db.ftp_history_list(uid)
    preview = client.get(
        "/ride/workout/preview", params={"type": "ramp_test", "minutes": "30"}
    )
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["ftp"] == pytest.approx(round(importer.scoring_ftp(uid), 1))
    assert body["ftp"] > DEFAULT_FTP + 50
    assert body["ftp_is_training"] is False
    assert importer.training_ftp(uid) is None
    assert db.ftp_history_list(uid) == before
    assert db.get_user_settings(uid).get("ftp") is None


def test_a_no_ftp_ramp_test_without_rides_starts_at_the_placeholder(client):
    preview = client.get(
        "/ride/workout/preview", params={"type": "ramp_test", "minutes": "30"}
    ).json()
    assert preview["ftp"] == pytest.approx(DEFAULT_FTP)


def test_a_ramp_test_with_an_ftp_starts_from_it(client):
    _hard_ride(client.uid, 1, 320)
    db.set_user_ftp_override(client.uid, 231.0)
    preview = client.get(
        "/ride/workout/preview", params={"type": "ramp_test", "minutes": "30"}
    ).json()
    assert preview["ftp"] == pytest.approx(231.0)
    assert preview["ftp_is_training"] is True


# --------------------------------------------------------------- settings
def test_settings_save_leaves_an_unchanged_ftp_history_alone(client):
    uid = client.uid
    client.post("/settings", data={"ftp": "231"})
    rows = db.ftp_history_list(uid)
    assert [r["ftp_watts"] for r in rows] == [231.0]
    # Pretend the row was written yesterday: an unchanged re-save must not
    # write a second manual row for today.
    conn = db.connect()
    conn.execute("UPDATE ftp_history SET date='2020-01-01' WHERE user_id=?", (uid,))
    conn.commit()
    conn.close()
    client.post("/settings", data={"ftp": "231"})
    assert db.ftp_history_list(uid) == [
        {"date": "2020-01-01", "ftp_watts": 231.0, "source": "manual"}
    ]
    # Revision 13: a changed FTP needs the version the form was rendered from.
    client.post("/settings", data={
        "ftp": "240", "ftp_original": "231",
        "ftp_version": str(db.latest_ftp_check_id(uid) or 0)})
    assert [r["ftp_watts"] for r in db.ftp_history_list(uid)] == [231.0, 240.0]


def test_rate_ride_reads_the_ftp_from_the_db_it_was_given(tmp_path):
    """``rate_ride(path=...)`` judges the weekly claim against that DB's FTP,
    not the default DB's (where this rider does not even exist)."""
    other = str(tmp_path / "other.db")
    db.init_db(other)
    uid = db.create_user("elsewhere", "h", path=other)
    db.save_user_settings(uid, {"ftp": 200}, path=other)
    aid = db.insert_activity(uid, {
        "dedup_hash": "elsewhere", "filename": "ride.fit",
        "start_time": (utc_now() - dt.timedelta(days=2)).replace(
            microsecond=0).isoformat(),
        "duration_s": 3600,
        "distance_m": 0.0, "avg_power": 200.0, "avg_hr": 0.0, "np": 200.0,
        "if_": 1.0, "tss": 100.0, "streams": {"power": [200.0] * 3600},
    }, path=other)
    assert importer.has_ftp_basis(uid, path=other) is True
    assert importer.rate_ride(uid, aid, 5, path=other)["ftp_weekly"] is True
