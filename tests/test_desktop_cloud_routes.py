"""Desktop cloud controls stay local to the request and scheduler seam."""

import base64
import datetime as dt
import json
import re
import time

import pytest

pytest.importorskip("httpx")
from fastapi.testclient import TestClient

from wattracker import db
from wattracker.cloud.client import SyncCredentials
from wattracker.cloud.credentials import CloudCredentialStore
from wattracker.cloud.desktop_sync import (
    CloudCredentialUnreadable,
    CloudInstallationBusy,
    CloudInstallationChanged,
    CloudInstallationIncomplete,
    DesktopCloudSync,
)
import wattracker.server as server


class FakeSync:
    def __init__(self, path):
        self.calls = []
        self.state = {"enabled": False, "enrolled": False, "pending": 0,
                      "last_success": None, "last_error": None,
                      "retry": 0, "devices": [],
                      "read_endpoint": "https://cloud.example",
                      "sync_endpoint": "https://server-sync.example"}
        self.revoke_result = True
        self.wipe_result = True
        self.enroll_error = None
        self.installations = {}
        self.during_pairing = lambda: None
        # Runs once, between the next status read and the use of its result.
        self.after_status = None

    def start(self): pass
    def stop(self): pass
    def status(self, uid):
        installation = self.installations.get(uid, "first")
        reference = f"{installation}-reference" if self.state["enrolled"] else None
        status = {**self.state, "installation": installation,
                  "installation_reference": reference}
        after, self.after_status = self.after_status, None
        if after is not None:
            after()
        return status
    def set_enabled(self, uid, enabled): self.calls.append(("enabled", enabled)); self.state["enabled"] = enabled
    def request_sync(self, uid): self.calls.append(("request", uid))
    def sync_once(self, uid): self.calls.append(("sync", uid))
    def enroll(self, uid, endpoint, invitation):
        self.calls.append(("enroll", endpoint, invitation))
        if self.enroll_error:
            raise self.enroll_error
        self.state["enrolled"] = True
        self.state["read_endpoint"] = endpoint
        self.installations[uid] = "second"
    def mint_pairing_code(self, uid):
        self.calls.append(("pairing", uid))
        sequence = self.calls.count(("pairing", uid))
        minted_by = self.installations.get(uid, "first")
        self.during_pairing()
        return {"pairing_code": "123456", "expires_at": time.time() + 900,
                "installation": minted_by, "sequence": sequence}
    def list_devices(self, uid):
        self.calls.append(("list", uid))
        return list(self.state["devices"])
    def revoke_device(self, uid, credential_id):
        self.calls.append(("revoke", credential_id))
        return self.revoke_result
    def set_device_capabilities(self, uid, credential_id, annotate):
        self.calls.append(("capabilities", credential_id, annotate))
        return True
    def wipe_cloud_data(self, uid, reference):
        self.calls.append(("wipe", reference))
        return self.wipe_result


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(server, "DesktopCloudSync", FakeSync)
    app = server.create_app()
    with TestClient(app) as client:
        client.post("/register", data={"username": "rider", "password": "password123"})
        yield client, app.state.cloud_sync


def test_cloud_is_off_by_default_and_has_no_secret_echo(client):
    web, sync = client
    text = web.get("/settings").text
    assert 'name="enabled"' in text
    assert 'name="read_endpoint"' in text
    assert 'name="sync_endpoint"' not in text
    assert "Queued/offline" not in text
    assert "value=\"\"" in text
    assert "123456" not in text
    assert "Generate pairing code</button>" in text
    assert "Generate pairing code" in text and "disabled" in text


@pytest.mark.parametrize(
    "state, label",
    [
        ({"enabled": False}, "Disabled"),
        ({"enabled": True, "last_success": 1_750_000_000.0}, "Up to date"),
        (
            {"enabled": True, "last_success": None,
             "last_success_at": 1_750_000_000.0},
            "Up to date",
        ),
        ({"enabled": True, "pending": 3}, "Queued (3 objects)"),
        ({"enabled": True}, "Waiting for first sync"),
        ({"enabled": True, "last_error": "Cloud upload failed"}, "Cloud upload failed"),
        ({"enabled": True, "retry": 2}, "Retry scheduled (attempt 2)"),
    ],
)
def test_cloud_status_labels_distinguish_sync_states(client, state, label):
    web, sync = client
    sync.state.update(state)

    text = web.get("/settings").text

    assert label in text
    assert "Queued/offline" not in text


def test_cloud_last_success_is_local_and_never_raw(client):
    web, sync = client
    timestamp = dt.datetime(
        2026, 7, 15, 18, 4, 5, tzinfo=dt.timezone.utc
    ).timestamp()
    db.save_user_settings(db.user_ids()[0], {"timezone": "America/New_York"})
    sync.state.update(enabled=True, last_success=timestamp)

    text = web.get("/settings").text

    assert "2026-07-15 14:04:05 EDT" in text
    assert str(timestamp) not in text


def test_cloud_last_success_with_an_invalid_timestamp_is_never(client):
    web, sync = client
    sync.state.update(enabled=True, last_success=10**1000)

    text = web.get("/settings").text

    assert "<dt>Last successful push</dt><dd>Never</dd>" in text


def test_enable_disable_and_enrollment_are_local_controls(client):
    web, sync = client
    web.post(
        "/settings/cloud",
        data={
            "enabled": "on",
            "read_endpoint": "https://read.example",
            "sync_endpoint": "https://crafted.example",
            "invitation": "invite",
        },
    )
    assert ("enroll", "https://read.example", "invite") in sync.calls
    assert sync.state["read_endpoint"] == "https://read.example"
    assert sync.state["sync_endpoint"] == "https://server-sync.example"
    assert ("enabled", True) in sync.calls
    assert [call[0] for call in sync.calls] == ["enroll", "enabled"]
    sync.calls.clear()
    web.post(
        "/settings/cloud",
        data={
            "read_endpoint": "https://read.example",
        },
    )
    assert ("enabled", False) in sync.calls
    assert not any(call[0] == "enroll" for call in sync.calls)


@pytest.mark.parametrize(
    "initial_enabled,submitted_enabled,expected_enabled,expected_calls",
    [
        (False, "on", False, []),
        (True, "on", True, []),
        (False, "", False, [("enabled", False)]),
        (True, "", False, [("enabled", False)]),
    ],
)
@pytest.mark.parametrize("read_endpoint", ["https://new.example", ""])
def test_endpoint_edit_without_invitation_only_applies_disable(
    client, initial_enabled, submitted_enabled, expected_enabled, expected_calls,
    read_endpoint,
):
    web, sync = client
    sync.state.update(enabled=initial_enabled, enrolled=True)
    before = dict(sync.state)
    response = web.post(
        "/settings/cloud", data={
            "read_endpoint": read_endpoint, "invitation": "  ",
            "enabled": submitted_enabled,
        }, follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/settings"
    assert sync.state == {**before, "enabled": expected_enabled}
    assert sync.calls == expected_calls
    message = "Enter an invitation to enroll against a new endpoint"
    page = web.get(response.headers["location"])
    assert message in page.text
    assert 'value="https://cloud.example"' in page.text
    assert message not in web.get("/settings").text


def test_read_endpoint_change_requires_an_invitation(client):
    web, sync = client
    sync.state.update(enabled=True, enrolled=True)
    data = {
        "enabled": "on",
        "read_endpoint": "https://cloud.example",
    }
    data["read_endpoint"] = "https://new.example"
    response = web.post("/settings/cloud", data=data, follow_redirects=False)
    assert response.status_code == 303
    assert sync.calls == []
    assert "Enter an invitation to enroll against a new endpoint" in web.get(
        response.headers["location"]
    ).text


@pytest.mark.parametrize("initial_enabled", [False, True])
@pytest.mark.parametrize("error,message", [
    (server.CloudDependencyUnavailable(), "Install wattracker[cloud] and try again."),
    (server.CloudCredentialUnavailable(), "OS secure credential storage is unavailable."),
    (ValueError("private invitation"), "Enter a valid HTTPS cloud endpoint and invitation."),
    (RuntimeError("private invitation"), "Cloud enrollment could not be completed."),
])
def test_failed_enrollment_does_not_change_enabled_state(client, initial_enabled, error, message):
    web, sync = client
    sync.state.update(enabled=initial_enabled, enrolled=initial_enabled)
    before = dict(sync.state)
    sync.enroll_error = error
    response = web.post(
        "/settings/cloud", data={
            "read_endpoint": "https://new-read.example",
            "invitation": "private invitation",
            "enabled": "on",
        }, follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/settings"
    assert sync.state == before
    assert [call[0] for call in sync.calls] == ["enroll"]
    page = web.get("/settings")
    assert message in page.text
    assert "private invitation" not in page.text


def test_missing_endpoint_does_not_enable_or_enroll(client):
    web, sync = client
    page = web.post(
        "/settings/cloud",
        data={
            "enabled": "on",
            "endpoint": "https://read.example",
            "invitation": "invite",
        },
    )
    assert "Enter a valid HTTPS cloud endpoint and invitation." in page.text
    assert not sync.calls
    assert not sync.state["enabled"]


@pytest.mark.parametrize("path,data,operation", [
    ("/settings/cloud", {
        "read_endpoint": "https://cloud.example",
        "enabled": "on",
    }, "enabled"),
    ("/settings/cloud/pairing", {}, "pairing"),
    ("/settings/cloud/devices", {}, "list"),
])
def test_cloud_posts_redirect_and_settings_refresh_does_not_repeat_actions(client, path, data, operation):
    web, sync = client
    assert web.get("/settings").status_code == 200
    assert sync.calls == []
    response = web.post(path, data=data, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/settings"
    assert [call[0] for call in sync.calls] == [operation]
    calls = list(sync.calls)
    for _ in range(2):
        page = web.get(response.headers["location"])
        assert page.status_code == 200
        if operation == "pairing":
            assert "123456" in page.text
    assert sync.calls == calls


@pytest.mark.parametrize("path,method,message", [
    ("/settings/cloud/pairing", "mint_pairing_code", "A pairing code could not be generated right now."),
    ("/settings/cloud/devices", "list_devices", "Paired devices could not be loaded right now."),
])
def test_cloud_action_errors_survive_redirect_once(client, monkeypatch, path, method, message):
    web, sync = client

    def fail(uid):
        raise RuntimeError("private credential")

    monkeypatch.setattr(sync, method, fail)
    response = web.post(path, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/settings"
    page = web.get("/settings")
    assert message in page.text
    assert "private credential" not in page.text
    assert message not in web.get("/settings").text


@pytest.mark.parametrize("error", [
    CloudCredentialUnreadable, CloudInstallationBusy, CloudInstallationChanged,
    CloudInstallationIncomplete,
])
@pytest.mark.parametrize("path,method,data", [
    ("/settings/cloud", "enroll",
     {"read_endpoint": "https://cloud.example", "invitation": "I" * 32}),
    ("/settings/cloud/pairing", "mint_pairing_code", {}),
    ("/settings/cloud/devices", "list_devices", {}),
    ("/settings/cloud/devices/device-1/revoke", "revoke_device", {}),
    ("/settings/cloud/devices/device-1/capabilities", "set_device_capabilities",
     {"annotate": "true"}),
    ("/settings/cloud/wipe", "wipe_cloud_data", {"confirmation": "DELETE ALL CLOUD DATA"}),
])
def test_cloud_action_says_why_it_was_not_attempted(
    client, monkeypatch, path, method, data, error,
):
    web, sync = client
    monkeypatch.setenv("WATTRACKER_DESKTOP_ALLOW_ACCOUNT_WIPE", "1")

    def refuse(*_args):
        raise error()

    monkeypatch.setattr(sync, method, refuse)
    assert web.post(path, data=data, follow_redirects=False).status_code == 303
    assert str(error()) in web.get("/settings").text


@pytest.mark.parametrize("path,data,message", [
    ("/settings/cloud/devices/device-1/revoke", {}, "Paired device revoked."),
    ("/settings/cloud/devices/device-1/capabilities", {"annotate": "true"},
     "Paired device permissions updated."),
])
def test_failed_device_refresh_does_not_misreport_a_completed_change(
    client, monkeypatch, path, data, message,
):
    web, sync = client

    def busy(_uid):
        raise CloudInstallationBusy()

    monkeypatch.setattr(sync, "list_devices", busy)
    web.post(path, data=data, follow_redirects=False)
    assert message in web.get("/settings").text


def test_sync_route_only_queues(client):
    web, sync = client
    response = web.post("/settings/cloud/sync", follow_redirects=False)
    assert response.status_code == 303
    assert any(call[0] == "request" for call in sync.calls)


@pytest.mark.parametrize("path", [
    "/settings/cloud", "/settings/cloud/sync",
    "/settings/cloud/pairing", "/settings/cloud/devices",
    "/settings/cloud/wipe", "/settings/cloud/devices/device-1/capabilities",
])
def test_cloud_state_changes_require_same_origin(client, path):
    web, sync = client
    response = web.post(
        path, headers={"Origin": "http://evil.example"},
        follow_redirects=False,
    )
    assert response.status_code == 403
    assert not sync.calls


def test_pairing_payload_stays_out_of_the_session(client):
    web, sync = client
    sync.state["enabled"] = True
    text = web.post("/settings/cloud/pairing").text
    assert "123456" in text
    assert "Scan the QR code" in text
    assert '<svg class="cloud-qr-svg"' in text
    assert 'data-expires-at="' in text
    cookie = web.cookies.get("wattracker_session")
    payload = cookie.split(".", 1)[0]
    decoded = base64.b64decode(payload + "=" * (-len(payload) % 4))
    assert b"123456" not in decoded
    pairing = next(iter(web.app.state.cloud_pairings.values()))
    assert pairing["code"] == "123456"


@pytest.mark.parametrize("revoked,message", [
    (True, "Paired device revoked."),
    (False, "Paired device could not be revoked. Try again."),
])
def test_revoke_redirects_with_one_time_message_and_does_not_repeat(client, revoked, message):
    web, sync = client
    sync.state["devices"] = [{"id": "device-1", "label": "Phone"}]
    sync.revoke_result = revoked

    response = web.post(
        "/settings/cloud/devices/device-1/revoke", follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/settings"
    assert sync.calls[0] == ("revoke", "device-1")
    assert [call[0] for call in sync.calls] == ["revoke", "list"]
    calls = list(sync.calls)

    page = web.get(response.headers["location"])
    assert message in page.text
    assert sync.calls == calls

    refreshed = web.get("/settings")
    assert message not in refreshed.text
    assert sync.calls == calls


def _wipe_form(page):
    """What the rendered wipe form sends once the phrase is typed."""
    form = page.split('action="/settings/cloud/wipe"', 1)[1].split("</form>", 1)[0]
    hidden = re.findall(r'<input type="hidden" name="([^"]+)"[^>]*?\svalue="([^"]*)"', form)
    return {**dict(hidden), "confirmation": "DELETE ALL CLOUD DATA"}


def test_cloud_wipe_is_distinct_and_requires_typed_confirmation(client, monkeypatch):
    web, sync = client
    sync.state.update(enabled=True, enrolled=True)
    # The desktop-side setting is deliberately separate from the cloud route's
    # server flag and is off by default.
    monkeypatch.setenv("WATTRACKER_DESKTOP_ALLOW_ACCOUNT_WIPE", "1")
    text = web.get("/settings").text
    assert "Delete all cloud data" in text
    assert "This permanently destroys" in text
    assert "DELETE ALL CLOUD DATA" in text
    assert "at <strong>cloud.example</strong>" in text

    rejected = web.post(
        "/settings/cloud/wipe",
        data={**_wipe_form(text), "confirmation": "delete all cloud data"},
        follow_redirects=False,
    )
    assert rejected.status_code == 303
    assert not [call for call in sync.calls if call[0] == "wipe"]
    assert "Type DELETE ALL CLOUD DATA to confirm" in web.get("/settings").text

    accepted = web.post(
        "/settings/cloud/wipe",
        data=_wipe_form(text),
        follow_redirects=False,
    )
    assert accepted.status_code == 303
    assert sync.calls == [("wipe", "first-reference")]
    assert "Cloud data permanently deleted." in web.get("/settings").text


def test_cloud_wipe_button_and_action_are_off_by_default(client, monkeypatch):
    web, sync = client
    monkeypatch.delenv("WATTRACKER_DESKTOP_ALLOW_ACCOUNT_WIPE", raising=False)
    sync.state.update(enabled=True, enrolled=True)
    text = web.get("/settings").text
    assert "Delete all cloud data" not in text
    assert "/settings/cloud/wipe" not in text
    response = web.post(
        "/settings/cloud/wipe",
        data={"confirmation": "DELETE ALL CLOUD DATA"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert not [call for call in sync.calls if call[0] == "wipe"]
    assert "Cloud data wipe is disabled in desktop settings." in web.get("/settings").text


def test_cloud_wipe_does_not_retry_an_unconfirmed_request(client, monkeypatch):
    web, sync = client
    monkeypatch.setenv("WATTRACKER_DESKTOP_ALLOW_ACCOUNT_WIPE", "1")
    sync.state.update(enabled=True, enrolled=True)
    sync.wipe_result = None

    response = web.post(
        "/settings/cloud/wipe",
        data=_wipe_form(web.get("/settings").text),
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "Cloud data wipe could not be confirmed" in web.get("/settings").text
    assert [call[0] for call in sync.calls] == ["wipe"]


@pytest.mark.parametrize("state", [
    {"installation": None, "installation_reference": None, "enrolled": False},
    {"installation": None, "installation_reference": None, "enrolled": False, "busy": True},
    {"installation_reference": None},
], ids=["not-enrolled", "busy", "unusable-endpoint"])
def test_cloud_wipe_is_not_offered_without_a_confirmable_installation(
    client, monkeypatch, state,
):
    web, sync = client
    monkeypatch.setenv("WATTRACKER_DESKTOP_ALLOW_ACCOUNT_WIPE", "1")
    sync.state["enrolled"] = True
    assert "/settings/cloud/wipe" in web.get("/settings").text
    status = sync.status
    monkeypatch.setattr(sync, "status", lambda uid: {**status(uid), **state})
    page = web.get("/settings").text
    assert "/settings/cloud/wipe" not in page
    assert ("Busy with another cloud operation." in page) is state.get("busy", False)


def test_cloud_wipe_404_reports_operator_follow_up(client, monkeypatch):
    web, sync = client
    monkeypatch.setenv("WATTRACKER_DESKTOP_ALLOW_ACCOUNT_WIPE", "1")
    sync.state.update(enabled=True, enrolled=True)
    sync.wipe_result = False
    response = web.post(
        "/settings/cloud/wipe",
        data=_wipe_form(web.get("/settings").text),
        follow_redirects=False,
    )
    assert response.status_code == 303
    page = web.get(response.headers["location"])
    assert "The cloud did not recognise this installation." in page.text
    assert "Local sync has been turned off" in page.text
    assert "server credential is gone" not in page.text


def test_expired_pairing_is_removed_from_server_state(client):
    web, sync = client
    sync.state["enabled"] = True
    web.post("/settings/cloud/pairing")
    uid = next(iter(web.app.state.cloud_pairings))
    web.app.state.cloud_pairings[uid]["expires_at"] = time.time() - 1

    text = web.get("/settings").text

    assert "123456" not in text
    assert uid not in web.app.state.cloud_pairings


def _enroll_again(web):
    return web.post("/settings/cloud", data={
        "enabled": "on", "read_endpoint": "https://cloud.example", "invitation": "I" * 32,
    }, follow_redirects=False)


def _shows_code(web):
    text = web.get("/settings").text
    assert ("123456" in text) == ("Scan the QR code" in text)
    return "123456" in text


def test_enrolling_again_drops_the_old_installations_pairing_code(client):
    web, sync = client
    web.post("/settings/cloud/pairing")
    assert _shows_code(web)

    _enroll_again(web)
    assert web.app.state.cloud_pairings == {}
    assert not _shows_code(web)
    web.post("/settings/cloud/pairing")
    assert _shows_code(web)


@pytest.mark.parametrize("installation", ["second", None], ids=["replaced", "unknown"])
def test_pairing_code_is_shown_only_for_the_enrolled_installation(client, installation):
    # Covers a replacement the page did not make: another process, or an
    # enrollment that failed after the credential had changed.
    web, sync = client
    web.post("/settings/cloud/pairing")
    uid = next(iter(web.app.state.cloud_pairings))
    sync.installations[uid] = installation
    assert not _shows_code(web)
    assert web.app.state.cloud_pairings == {}


def test_delayed_pairing_response_is_not_kept_for_the_new_installation(client):
    web, sync = client
    sync.during_pairing = lambda: _enroll_again(web)
    web.post("/settings/cloud/pairing", follow_redirects=False)
    assert web.app.state.cloud_pairings == {}
    text = web.get("/settings").text
    assert "123456" not in text
    assert "A pairing code could not be generated right now." in text


@pytest.mark.parametrize("result", [True, False, None])
def test_wipe_drops_the_pairing_code(client, monkeypatch, result):
    web, sync = client
    monkeypatch.setenv("WATTRACKER_DESKTOP_ALLOW_ACCOUNT_WIPE", "1")
    sync.state["enrolled"] = True
    page = web.post("/settings/cloud/pairing").text
    assert len(web.app.state.cloud_pairings) == 1
    sync.wipe_result = result
    web.post("/settings/cloud/wipe", data=_wipe_form(page), follow_redirects=False)
    assert web.app.state.cloud_pairings == {}


def _pair(web):
    web.post("/settings/cloud/pairing", follow_redirects=False)


def test_page_that_found_a_stale_code_keeps_the_one_generated_meanwhile(client):
    web, sync = client
    _pair(web)
    (uid, stale), = web.app.state.cloud_pairings.items()
    sync.installations[uid] = "second"
    sync.after_status = lambda: _pair(web)
    web.get("/settings")
    assert web.app.state.cloud_pairings[uid] is not stale
    assert _shows_code(web)


@pytest.mark.parametrize("delayed", ["pairing", "page"])
def test_delayed_request_keeps_the_new_installations_code(client, delayed):
    """Its status is from before the replacement, the cached code from after."""
    web, sync = client

    def replace_and_pair():
        _enroll_again(web)
        _pair(web)

    sync.after_status = replace_and_pair
    _pair(web) if delayed == "pairing" else web.get("/settings")
    pairing, = web.app.state.cloud_pairings.values()
    assert pairing["installation"] == "second"
    page = web.get("/settings").text
    assert "123456" in page
    assert ("could not be generated" in page) is (delayed == "pairing")


def test_delayed_pairing_response_keeps_a_newer_code_found_on_retry(client):
    """Losing the cached code it expected makes the delayed request try again."""
    web, sync = client
    _pair(web)
    pairings, newer = web.app.state.cloud_pairings, []

    def generate_newer():
        _pair(web)
        newer.extend(pairings.values())

    def drop_expected():
        pairings.clear()
        sync.after_status = generate_newer

    sync.after_status = drop_expected
    _pair(web)
    assert [pairing["sequence"] for pairing in newer] == [3]
    assert next(iter(pairings.values())) is newer[0]
    page = web.get("/settings").text
    assert f'data-expires-at="{newer[0]["expires_at"]}"' in page
    assert "could not be generated" not in page


def test_old_installations_late_code_does_not_displace_the_current_one(client):
    web, sync = client
    _pair(web)
    (uid, old), = web.app.state.cloud_pairings.items()
    _enroll_again(web)
    sync.after_status = lambda: web.app.state.cloud_pairings.update({uid: old})
    _pair(web)
    assert web.app.state.cloud_pairings[uid]["installation"] == "second"
    assert _shows_code(web)


def test_every_pairing_cache_access_holds_the_lock(client, monkeypatch):
    web, sync = client
    monkeypatch.setenv("WATTRACKER_DESKTOP_ALLOW_ACCOUNT_WIPE", "1")
    sync.state["enrolled"] = True
    accesses = []

    class Guarded(dict):
        def _locked(name):
            def access(self, *args):
                accesses.append((name, web.app.state.cloud_pairings_lock.locked()))
                return getattr(dict, name)(self, *args)
            return access

        get, pop, __setitem__ = map(_locked, ("get", "pop", "__setitem__"))

    web.app.state.cloud_pairings = Guarded()
    _pair(web)
    _enroll_again(web)
    _pair(web)
    web.post("/settings/cloud/wipe", data=_wipe_form(web.get("/settings").text))
    assert {name for name, _ in accesses} == {"get", "pop", "__setitem__"}
    assert all(locked for _, locked in accesses), accesses


def test_enrolling_again_keeps_another_riders_pairing_code(client, monkeypatch):
    web, sync = client
    monkeypatch.setenv("WATTRACKER_ALLOW_REGISTRATION", "1")
    other = TestClient(web.app)
    other.post("/register", data={"username": "second", "password": "password123"})
    web.post("/settings/cloud/pairing")
    other.post("/settings/cloud/pairing")
    assert len(web.app.state.cloud_pairings) == 2

    _enroll_again(web)
    assert not _shows_code(web)
    assert _shows_code(other)


def test_missing_cloud_extra_and_retry_status_are_clear(client):
    web, sync = client
    sync.enroll_error = server.CloudDependencyUnavailable()
    response = web.post(
        "/settings/cloud",
        data={"read_endpoint": "https://cloud.example", "invitation": "invite"},
    )
    assert "Install wattracker[cloud] and try again." in response.text

    sync.enroll_error = None
    sync.state.update({"enabled": True, "retry": 3})
    text = web.get("/settings").text
    assert "Retry scheduled (attempt 3)" in text


class _MemorySecrets:
    def __init__(self):
        self.values = {}

    def get(self, account):
        return self.values.get(account)

    def set(self, account, value):
        self.values[account] = value

    def delete(self, account):
        self.values.pop(account, None)


@pytest.fixture()
def cold_disabled_cloud(monkeypatch):
    """The real DesktopCloudSync behind the routes, enrolled but switched off.

    The fake above cannot answer the question this covers - whether a signed
    request actually leaves - so these tests drive the real adapter over a
    captured transport, with a device cache that has never been filled.
    """
    captured = []
    store = CloudCredentialStore(_MemorySecrets())

    def transport(url, headers, body, method):
        captured.append((method, url))
        if url.endswith("/api/v1/devices"):
            return 200, json.dumps({"devices": [
                {"credential_id": "b" * 64, "label": "Phone"},
            ]}).encode()
        if url.endswith("/revoke"):
            return 200, b'{"revoked":true}'
        if url.endswith("pairing-codes"):
            return 200, b'{"pairing_code":"123456","expires_at":1800000000}'
        raise AssertionError(f"unexpected cloud URL while disabled: {url}")

    monkeypatch.setattr(
        server, "DesktopCloudSync",
        lambda path: DesktopCloudSync(path, store, transport=transport),
    )
    app = server.create_app()
    with TestClient(app) as web:
        web.post("/register", data={"username": "rider", "password": "password123"})
        uid = db.get_user_by_username("rider")["id"]
        store.save_writer(
            SyncCredentials("c" * 64, "subscription", b"signing-key", namespace="a" * 64),
            user_id=uid,
        )
        db.save_cloud_sync_state(
            uid,
            {
                "read_endpoint": "https://cloud.example",
                "sync_endpoint": "https://server-sync.example",
                "enabled": False,
            },
        )
        assert app.state.cloud_sync.status(uid).devices == []
        yield web, app.state.cloud_sync, captured, uid


def test_refresh_reaches_the_revoke_button_with_sync_off(cold_disabled_cloud):
    """After a restart with sync off, the rider can still reach Revoke.

    This is the case the revocation exception exists for - a lost phone, sync
    killed - and before this it was the one case that could not get to the
    button, because the device cache is in memory only and the refresh control
    was disabled alongside everything else.
    """
    web, sync, captured, uid = cold_disabled_cloud

    text = web.get("/settings").text
    refresh_form = text.split('action="/settings/cloud/devices"', 1)[1].split("</form>", 1)[0]
    assert "Refresh paired devices" in refresh_form
    assert "disabled" not in refresh_form
    # Nothing to revoke yet: the cache is cold and the page has not asked.
    assert "/revoke" not in text
    assert captured == []

    text = web.post("/settings/cloud/devices").text
    assert captured == [("GET", "https://cloud.example/api/v1/devices")]
    revoke_form = f'action="/settings/cloud/devices/{"b" * 64}/revoke"'
    assert revoke_form in text
    assert "Phone" in text
    revoke_button = text.split(revoke_form, 1)[1].split("</form>", 1)[0]
    assert "disabled" not in revoke_button
    assert not sync.status(uid).enabled

    captured.clear()
    assert "Paired device revoked." in web.post(
        f"/settings/cloud/devices/{'b' * 64}/revoke"
    ).text
    assert captured[0] == (
        "POST", "https://cloud.example/api/v1/devices/" + "b" * 64 + "/revoke",
    )
    assert not sync.status(uid).enabled


def test_pairing_and_sync_stay_gated_while_disabled(cold_disabled_cloud):
    """The exception is exactly two calls wide; nothing else may leave.

    Asserted on the transport rather than the response, so widening the
    exception later cannot pass by returning the same page.
    """
    web, sync, captured, uid = cold_disabled_cloud

    text = web.get("/settings").text
    pairing_button = text.split('action="/settings/cloud/pairing"', 1)[1].split("</form>", 1)[0]
    assert "disabled" in pairing_button
    sync_button = text.split('action="/settings/cloud/sync"', 1)[1].split("</form>", 1)[0]
    assert "disabled" in sync_button

    assert sync.mint_pairing_code(uid) is None
    assert web.post("/settings/cloud/sync", follow_redirects=False).status_code == 303
    assert sync.sync_once(uid) == []
    assert captured == []


@pytest.mark.parametrize("annotate", ["true", "false"])
def test_desktop_capability_route_submits_boolean_and_refreshes(client, annotate):
    web, sync = client
    response = web.post("/settings/cloud/devices/device-1/capabilities", data={"annotate": annotate})
    assert response.status_code == 200
    assert "Paired device permissions updated." in response.text
    assert ("capabilities", "device-1", annotate == "true") in sync.calls
    assert any(call[0] == "list" for call in sync.calls)


@pytest.mark.parametrize("annotate", ["", "1", "on", "no"])
def test_desktop_capability_route_rejects_non_boolean_form(client, annotate):
    web, sync = client
    response = web.post("/settings/cloud/devices/device-1/capabilities", data={"annotate": annotate})
    assert response.status_code == 400
    assert not sync.calls


def test_device_annotation_toggle_reflects_grant_and_omits_revoked_devices(client):
    import re
    web, sync = client
    sync.state["devices"] = [
        {"credential_id": "a" * 64, "capabilities": ["read"], "label": "Read only"},
        {"credential_id": "b" * 64, "capabilities": ["read", "annotate"], "label": "Editor"},
        {"credential_id": "c" * 64, "capabilities": ["read", "annotate"], "label": "Gone", "revoked": True},
    ]
    page = web.get("/settings").text
    for device_id, granted in [("a", False), ("b", True)]:
        action = f'action="/settings/cloud/devices/{device_id * 64}/capabilities"'
        assert action in page
        form = page.split(action, 1)[1].split("</form>", 1)[0]
        checkbox = re.search(r'<input type="checkbox"[^>]*>', form).group()
        assert bool(re.search(r"\schecked(?:\s|>|=)", checkbox)) is granted
        assert "Allow this device to edit rides" in form
        assert "Lets this phone or tablet set RPE on rides from the last 30 days." in form
    assert f'action="/settings/cloud/devices/{"c" * 64}/capabilities"' not in page
