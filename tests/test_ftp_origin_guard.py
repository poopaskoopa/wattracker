"""Cross-origin guard on every route that writes a rider's FTP or scoring basis.

That includes a workout RPE rating: save_workout_rpe reruns FTP feedback, so a
rating posted from another origin can move the FTP without naming it.

POST /ftp-suggestion had no Origin check, and a cross-origin POST applied a
suggested 247 W as the rider's FTP. The session cookie is SameSite=Lax, which
keeps it off a cross-SITE request but not a same-site, cross-ORIGIN one: a page
served from http://localhost:3000 (any other local dev server) is the same
site as http://localhost:8000, so its form post carries the rider's cookie.
The Origin check is what refuses that, and it is the same check the power
correction, cloud and setup routes already use (_same_origin_or_absent).

Each route here is driven three ways: a foreign host, a same-host different
port (the same-site case SameSite does not cover), and the opaque ``null``
Origin a sandboxed iframe or a data: URL sends. All three must be refused with
403 and leave the stored state exactly as it was. A same-origin post, and one
with no Origin at all (native clients, curl), must still go through.
"""
import datetime as dt

import pytest

pytest.importorskip("httpx")
from fastapi.testclient import TestClient

import wattracker.ingest.importer as importer
from wattracker import config, db
from wattracker.server import create_app
from wattracker.timeutil import utc_now

from test_ramp_test import RAMP_TEST_NAME, _ridden_stream
from test_standalone_workouts import DATE, _workout

HOST = "localhost:8000"
SAME_ORIGIN = "http://localhost:8000"
FOREIGN_ORIGINS = [
    pytest.param("http://evil.example", id="foreign-host"),
    pytest.param("http://localhost:8001", id="same-site-other-port"),
    pytest.param("https://localhost:8000", id="other-scheme"),
    pytest.param("null", id="null"),
]


@pytest.fixture()
def client(monkeypatch):
    # The /settings case asserts the stored LLM endpoint does not move; an
    # environment override would mask the stored value either way.
    for name in ("LLM_ENDPOINT", "LLM_MODEL", "API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    with TestClient(create_app()) as value:
        assert value.post(
            "/register", data={"username": "rider", "password": "password123"}
        ).status_code == 200
        value.uid = db.get_user_by_username("rider")["id"]
        db.set_user_ftp_override(value.uid, 240.0)
        db.set_user_hr_max(value.uid, 180)
        yield value


def _pending_suggestion(uid, suggested=247.0):
    conn = db.connect()
    try:
        cur = conn.execute(
            "INSERT INTO ftp_suggestions(user_id,batch_id,current_ftp,"
            "suggested_ftp,workouts,evidence,status,created) "
            "VALUES (?,NULL,240.0,?,1,'[]','pending',?)",
            (uid, suggested, utc_now().isoformat()),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def _suggestion_status(suggestion_id):
    conn = db.connect()
    try:
        return conn.execute(
            "SELECT status FROM ftp_suggestions WHERE id=?", (suggestion_id,)
        ).fetchone()[0]
    finally:
        conn.close()


def _ramp_test_activity(uid):
    stream = _ridden_stream(209, steps_completed=13)
    activity_id, _ = importer.save_ride_record(
        user_id=uid,
        started_at=dt.datetime.combine(utc_now().date(), dt.time(10, 0, 0)),
        duration_s=len(stream),
        samples={"power": stream, "cadence": [], "heartrate": []},
        session_name=RAMP_TEST_NAME,
        ftp=209,
    )
    return activity_id


def _ftp_history(uid):
    conn = db.connect()
    try:
        return [
            tuple(r) for r in conn.execute(
                "SELECT date, ftp_watts, source FROM ftp_history "
                "WHERE user_id=? ORDER BY date, source",
                (uid,),
            ).fetchall()
        ]
    finally:
        conn.close()


def _ratings(uid):
    conn = db.connect()
    try:
        return [
            tuple(r) for r in conn.execute(
                "SELECT id, rpe FROM standalone_workouts WHERE user_id=? "
                "ORDER BY id",
                (uid,),
            ).fetchall()
        ]
    finally:
        conn.close()


def _snapshot(uid):
    """Everything any of these routes could write."""
    settings = db.get_user_settings(uid)
    cfg = config.load_config()
    return {
        "ratings": _ratings(uid),
        "ftp": settings.get("ftp"),
        "hr_max": settings.get("hr_max"),
        "history": _ftp_history(uid),
        "llm_endpoint": cfg.llm_endpoint,
        "pending": (db.pending_ftp_suggestion(uid) or {}).get("id"),
    }


# Each case: (path, how to build the request for this rider, the state change
# a successful post makes). `send` returns kwargs for client.post.
def _suggestion_use(client):
    sid = _pending_suggestion(client.uid)
    return {"data": {"suggestion_id": sid, "action": "use",
                     "next_path": "/settings"}}


def _suggestion_dismiss(client):
    sid = _pending_suggestion(client.uid)
    return {"data": {"suggestion_id": sid, "action": "dismiss",
                     "next_path": "/profile"}}


def _profile_ftp(client):
    return {"data": {"ftp": "247"}}


def _profile_ftp_reset(client):
    return {"data": {"action": "reset"}}


def _profile_hr_max(client):
    return {"data": {"hr_max": "195"}}


def _ramp_accept(client):
    return {"json": {"activity_id": _ramp_test_activity(client.uid)}}


def _settings(client):
    return {"data": {"ftp": "247", "llm_endpoint": "custom",
                     "llm_custom_url": "http://evil.example/v1"}}


def _rating(client):
    workout_id, _ = _workout(client.uid, "origin-guard", DATE)
    assert db.mark_standalone_completed(
        client.uid, workout_id, 10_000 + workout_id, DATE, .95, 220.0
    )
    client.rating_path = f"/ratings/standalone/{workout_id}"
    return {"data": {"rpe": "6", "next_path": "/"}}


ROUTES = [
    pytest.param("/ftp-suggestion", _suggestion_use, id="ftp-suggestion-use"),
    pytest.param("/ftp-suggestion", _suggestion_dismiss,
                 id="ftp-suggestion-dismiss"),
    pytest.param("/profile/ftp", _profile_ftp, id="profile-ftp"),
    pytest.param("/profile/ftp", _profile_ftp_reset, id="profile-ftp-reset"),
    pytest.param("/profile/hr-max", _profile_hr_max, id="profile-hr-max"),
    pytest.param("/api/ftp/ramp-test/accept", _ramp_accept,
                 id="ramp-test-accept"),
    pytest.param("/settings", _settings, id="settings"),
    pytest.param(None, _rating, id="rpe-rating"),
]


@pytest.mark.parametrize("origin", FOREIGN_ORIGINS)
@pytest.mark.parametrize("path,build", ROUTES)
def test_a_cross_origin_post_is_refused_and_changes_nothing(
    client, path, build, origin
):
    kwargs = build(client)
    path = path or client.rating_path
    before = _snapshot(client.uid)
    response = client.post(
        path, headers={"host": HOST, "origin": origin},
        follow_redirects=False, **kwargs,
    )
    assert response.status_code == 403, response.text
    assert _snapshot(client.uid) == before


@pytest.mark.parametrize("with_origin", [True, False],
                         ids=["same-origin", "no-origin"])
@pytest.mark.parametrize("path,build", ROUTES)
def test_a_same_origin_post_still_goes_through(client, path, build, with_origin):
    kwargs = build(client)
    path = path or client.rating_path
    before = _snapshot(client.uid)
    headers = {"host": HOST}
    if with_origin:
        headers["origin"] = SAME_ORIGIN
    response = client.post(path, headers=headers, follow_redirects=False,
                           **kwargs)
    assert response.status_code in (200, 303), response.text
    assert _snapshot(client.uid) != before


def test_the_reported_attack_no_longer_applies_247_watts(client):
    """The verifier's exact reproduction: Use on a 247 W suggestion, posted
    from another origin, used to become the rider's FTP."""
    sid = _pending_suggestion(client.uid, 247.0)
    response = client.post(
        "/ftp-suggestion",
        data={"suggestion_id": sid, "action": "use", "next_path": "/settings"},
        headers={"host": HOST, "origin": "http://evil.example"},
        follow_redirects=False,
    )
    assert response.status_code == 403
    assert db.get_user_settings(client.uid)["ftp"] == 240
    assert importer.current_ftp(client.uid) == 240.0
    assert _suggestion_status(sid) == "pending"

    response = client.post(
        "/ftp-suggestion",
        data={"suggestion_id": sid, "action": "use", "next_path": "/settings"},
        headers={"host": HOST, "origin": SAME_ORIGIN},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert db.get_user_settings(client.uid)["ftp"] == 247
    assert _suggestion_status(sid) == "accepted"
