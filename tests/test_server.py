"""Smoke + auth + isolation tests for the FastAPI app."""
import datetime as dt

import pytest

pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from wattracker import db  # noqa: E402
from wattracker.server import create_app  # noqa: E402
from wattracker.timeutil import utc_today  # noqa: E402


@pytest.fixture()
def client():
    app = create_app()
    with TestClient(app) as c:
        yield c


def _register(client, username="tester", password="password123"):
    return client.post(
        "/register", data={"username": username, "password": password}
    )


def _seed_activity(user_id, start_time="2026-06-01T10:00:00", watts=300.0, seconds=1200):
    db.insert_activity(
        user_id,
        {
            "dedup_hash": f"h-{user_id}-{start_time}",
            "filename": "a.fit",
            "start_time": start_time,
            "duration_s": seconds,
            "distance_m": 0.0,
            "avg_power": watts,
            "avg_hr": 0.0,
            "np": watts,
            "if_": 1.0,
            "tss": 100.0,
            "streams": {"power": [watts] * seconds},
        },
    )


# ------------------------------------------------------------- auth guard
# Both of these log the account back out first. The guard's destination depends
# on whether the install has an account at all - a server with none sends the
# visitor to the first-run wizard instead, which tests/test_first_run.py covers
# - so registering here is what makes these tests about the guard rather than
# about which of the two destinations a fresh database happens to produce.
def test_unauthenticated_root_redirects_to_login(client):
    _register(client)
    client.post("/logout")
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/login"


def test_unauthenticated_api_redirects_to_login(client):
    _register(client)
    client.post("/logout")
    r = client.get("/api/state", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/login"


def test_login_and_register_pages_public(client):
    assert client.get("/login").status_code == 200
    assert client.get("/register").status_code == 200


# -------------------------------------------------------- authed pages
def test_register_then_dashboard(client):
    r = _register(client)  # follows redirect to dashboard
    assert r.status_code == 200
    assert "Dashboard" in r.text
    assert "tester" in r.text  # username shown in nav


def test_authed_pages_and_api(client):
    _register(client)
    for path in ("/", "/activities", "/generate", "/profile", "/settings"):
        assert client.get(path).status_code == 200
    for path in ("/api/state", "/api/load", "/api/curve", "/api/activities", "/api/ftp"):
        r = client.get(path)
        assert r.status_code == 200
        r.json()


def test_dashboard_curve_legend_and_api_variants(client):
    _register(client)
    html = client.get("/").text
    assert 'id="curveLegend"' in html
    assert 'id="curveSource"' not in html
    app_js = client.get("/static/app.js").text
    for label in ("Last 90 days MMP", "All-time MMP", "Last ride MMP", "CP/W' model"):
        assert label in app_js
    assert "independent: true" in app_js
    curve = client.get("/api/curve").json()
    assert {"measured", "all_time", "last_ride"} <= curve.keys()


def test_settings_explains_training_and_recent_best_effort_ftp(client, monkeypatch):
    # The settings page reports a trailing-90-day best effort, measured from a
    # clock `recent_best_effort_ftp` resolves for itself. The activity below is
    # seeded at a hardcoded date, so once real time passes 90 days after it the
    # ride drops out of the window and the "285.0 W" assertion goes stale.
    from wattracker.ingest import importer

    monkeypatch.setattr(importer, "utc_now", lambda: dt.datetime(2026, 6, 2, 12))
    _register(client)
    uid = db.get_user_by_username("tester")["id"]
    _seed_activity(uid, watts=300.0)
    text = client.get("/settings").text
    assert "Current Training FTP" in text
    # Rides alone give no training FTP (#540 revision 8); the best effort is
    # still reported as an estimate, never as the training FTP.
    assert "No FTP yet" in text
    assert "90-day best-effort FTP estimate" in text
    assert "285.0 W" in text
    assert "drives workout targets" in text
    assert "changes only when you change it" in text


def test_dashboard_labels_training_ftp(client):
    r = _register(client)
    assert "Training FTP" in r.text


def test_generate_submit(client):
    _register(client)
    r = client.post("/generate", data={"duration_min": 60})
    assert r.status_code == 200
    assert "Est. TSS" in r.text or "Error" in r.text


@pytest.mark.parametrize("method, url, data", [
    ("GET", "/", None),
    ("GET", "/api/state", None),
    ("GET", "/api/curve", None),
    ("POST", "/generate", {"duration_min": 60}),
])
def test_recent_rides_with_history_start_date_do_not_500(client, method, url, data):
    _register(client)
    uid = db.get_user_by_username("tester")["id"]
    now = db.utc_now()
    for days in (30, 10):
        _seed_activity(uid, (now - dt.timedelta(days=days)).isoformat())
    db.save_user_settings(uid, {
        "history_start_date": (now - dt.timedelta(days=20)).date().isoformat(),
    })
    assert client.request(method, url, data=data).status_code == 200


def test_generate_invalid_duration_shows_error(client):
    _register(client)
    r = client.post("/generate", data={"duration_min": 10})
    assert r.status_code == 200
    assert "Error" in r.text


def test_logout_clears_session(client):
    _register(client)
    assert client.get("/", follow_redirects=False).status_code == 200
    client.post("/logout", follow_redirects=False)
    assert client.get("/", follow_redirects=False).status_code == 303


# ----------------------------------------------------------- isolation
def test_per_user_data_isolation(client):
    # User A registers and gets data seeded.
    _register(client, "alice", "password123")
    a_id = db.get_user_by_username("alice")["id"]
    _seed_activity(a_id)
    db.add_ftp_entry(a_id, utc_today().isoformat(), 300.0, "manual")

    assert len(client.get("/api/activities").json()) == 1
    assert len(client.get("/api/ftp").json()) == 1
    assert client.get("/api/state").json()["ftp"] == pytest.approx(300.0)

    # Switch to a brand-new user B: independent, empty data.
    client.post("/logout")
    _register(client, "bob", "password123")
    assert client.get("/api/activities").json() == []
    assert client.get("/api/ftp").json() == []
    b_state = client.get("/api/state").json()
    assert b_state["ftp"] != pytest.approx(300.0)  # B does not see A's FTP

    # Back to A: data still present.
    client.post("/logout")
    client.post("/login", data={"username": "alice", "password": "password123"})
    assert len(client.get("/api/activities").json()) == 1
    assert client.get("/api/state").json()["ftp"] == pytest.approx(300.0)


# ------------------------------------------------------------- static asset cache-busting

def test_static_url_appends_mtime_version():
    from wattracker.server import static_url, _STATIC_DIR
    import os

    mtime = int(os.path.getmtime(os.path.join(_STATIC_DIR, "app.js")))
    assert static_url("app.js") == f"/static/app.js?v={mtime}"


def test_static_url_missing_file_has_no_version():
    from wattracker.server import static_url

    assert static_url("does-not-exist.js") == "/static/does-not-exist.js"


def test_dashboard_page_references_versioned_app_js(client):
    _register(client)
    r = client.get("/")
    assert "app.js?v=" in r.text


def test_static_response_has_no_cache_header(client):
    r = client.get("/static/app.js")
    assert r.headers["cache-control"] == "no-cache"


@pytest.mark.parametrize(
    "asset",
    ["chart.umd.min.js", "chartjs-plugin-zoom.umd.min.js"],
)
def test_vendored_chart_assets_are_served_and_referenced(client, asset):
    response = client.get(f"/static/vendor/{asset}")
    assert response.status_code == 200
    assert len(response.content) > 1000
    login = client.get("/login")
    assert f"/static/vendor/{asset}?v=" in login.text
    assert "cdn.jsdelivr.net" not in login.text


def test_settings_surfaces_secure_credential_storage_failure(client, monkeypatch):
    from wattracker import credstore

    _register(client)

    def fail(*_args):
        raise credstore.CredentialStorageError("vault unavailable")

    monkeypatch.setattr(credstore, "save_zwift_credentials", fail)
    response = client.post(
        "/settings",
        data={"zwift_email": "rider@example.com", "zwift_password": "secret123"},
    )
    assert response.status_code == 200
    assert "NOT saved securely" in response.text
    assert "vault unavailable" in response.text


def test_frozen_windows_settings_uses_embedded_restore_command(client, monkeypatch):
    import wattracker.server as server

    monkeypatch.setattr(server.sys, "platform", "win32")
    monkeypatch.setattr(server.sys, "frozen", True, raising=False)
    monkeypatch.setattr(server.sys, "executable", r"C:\Program Files\wattracker\wattracker.exe")
    _register(client)
    response = client.get("/settings")
    assert response.status_code == 200
    assert "wattracker-restore.exe" in response.text
    assert "wattracker.exe restore" not in response.text


# ------------------------------------------------------------- LLM settings
def _read_config_json():
    import json
    import os

    from wattracker import config

    path = config.config_path()
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f) or {}


def test_settings_saves_llm_settings(client):
    _register(client)
    response = client.post(
        "/settings",
        data={"llm_endpoint": "openrouter", "llm_model": "x", "api_key": "k"},
    )
    assert response.status_code == 200
    assert "(currently set)" in response.text
    data = _read_config_json()
    assert data["llm_endpoint"] == "openrouter"
    assert data["llm_model"] == "x"
    assert data["api_key"] == "k"
    # The page preselects the saved provider afterwards.
    import re

    collapsed = re.sub(r"\s+", " ", client.get("/settings").text)
    assert 'value="openrouter" selected' in collapsed


def test_settings_legacy_anthropic_api_key_alias_still_accepted(client):
    _register(client)
    response = client.post(
        "/settings",
        data={"llm_endpoint": "anthropic", "anthropic_api_key": "legacy-k"},
    )
    assert response.status_code == 200
    data = _read_config_json()
    assert data["api_key"] == "legacy-k"
    assert "anthropic_api_key" not in data


def test_settings_api_key_field_wins_over_alias(client):
    _register(client)
    client.post(
        "/settings",
        data={"llm_endpoint": "anthropic", "api_key": "new-k",
              "anthropic_api_key": "legacy-k"},
    )
    data = _read_config_json()
    assert data["api_key"] == "new-k"


def test_settings_custom_endpoint_requires_valid_url(client):
    _register(client)
    client.post(
        "/settings",
        data={"llm_endpoint": "custom", "llm_custom_url": "http://h:1/v1",
              "llm_model": "m", "api_key": "k"},
    )
    data = _read_config_json()
    assert data["llm_endpoint"] == "http://h:1/v1"
    assert data["llm_model"] == "m"

    response = client.post(
        "/settings",
        data={"llm_endpoint": "custom", "llm_custom_url": "not a url",
              "llm_model": "m"},
    )
    assert response.status_code == 200
    assert "needs a valid" in response.text
    # Rejected: the stored values are untouched, and the model was NOT wiped.
    data = _read_config_json()
    assert data["llm_endpoint"] == "http://h:1/v1"
    assert data["llm_model"] == "m"


def test_settings_overlong_model_does_not_wipe_stored_model(client):
    from wattracker import config

    _register(client)
    client.post(
        "/settings",
        data={"llm_endpoint": "custom", "llm_custom_url": "http://h:1/v1",
              "llm_model": "good-model"},
    )
    assert config.llm_settings().model == "good-model"
    # A model over 200 chars is rejected and reported - it must NOT be
    # treated as a blank that clears the stored model (which has no default
    # for custom endpoints; the wipe would silently disable the LLM layer).
    response = client.post(
        "/settings",
        data={"llm_endpoint": "custom", "llm_custom_url": "http://h:1/v1",
              "llm_model": "x" * 201},
    )
    assert response.status_code == 200
    assert "at most 200 characters" in response.text
    data = _read_config_json()
    assert data["llm_model"] == "good-model"
    assert config.llm_settings().model == "good-model"


def test_settings_blank_model_clears_stored_model(client):
    from wattracker import config

    _register(client)
    client.post(
        "/settings",
        data={"llm_endpoint": "openrouter", "llm_model": "x", "api_key": "k"},
    )
    assert config.llm_settings().model == "x"
    # A second save with the model left blank clears it (the key is blank =
    # keep, not clear).
    client.post(
        "/settings",
        data={"llm_endpoint": "openrouter", "llm_model": ""},
    )
    data = _read_config_json()
    assert "llm_model" not in data
    assert data["api_key"] == "k"
    # The resolver now reports the provider default.
    assert config.llm_settings().model == "google/gemini-3.7-flash"


# ------------------------------------------------------- /api/activities paging

def test_api_activities_supports_bounded_limit_offset_pagination(client):
    _register(client)
    uid = db.get_user_by_username("tester")["id"]
    for day in range(1, 6):
        _seed_activity(uid, start_time=f"2026-06-0{day}T10:00:00")

    unpaged = client.get("/api/activities")
    assert unpaged.status_code == 200
    assert "x-activities-paged" not in unpaged.headers
    all_ids = [row["id"] for row in unpaged.json()]
    assert len(all_ids) == 5

    p1 = client.get("/api/activities?limit=2&offset=0")
    assert p1.status_code == 200
    assert p1.headers.get("x-activities-paged") == "1"
    p2 = client.get("/api/activities?limit=2&offset=2")
    assert p2.status_code == 200
    p3 = client.get("/api/activities?limit=2&offset=4")
    assert p3.status_code == 200
    p4 = client.get("/api/activities?limit=2&offset=6")
    assert p4.status_code == 200

    assert [len(p1.json()), len(p2.json()), len(p3.json()), len(p4.json())] == [2, 2, 1, 0]
    paged_ids = [row["id"] for page in (p1, p2, p3, p4) for row in page.json()]
    assert paged_ids == all_ids


def test_api_activities_rejects_invalid_pagination_params(client):
    _register(client)
    assert client.get("/api/activities?limit=0").status_code == 400
    assert client.get("/api/activities?limit=1001").status_code == 400
    assert client.get("/api/activities?offset=-1").status_code == 400

