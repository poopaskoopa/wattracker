import datetime as dt
import json
import logging
import sqlite3
import threading
import time

import pytest

from wattracker import db
from wattracker.cloud.client import (
    CloudEnrollmentError,
    CloudSyncClient,
    SyncCredentials,
    UPLOAD_TIMEOUT_MESSAGE,
    canonical_request,
    digest_body,
    sign_request,
    validate_cloud_endpoint,
)
from wattracker.cloud.credentials import CloudCredentialStore, CloudCredentialUnavailable
from wattracker.cloud.desktop_sync import (
    CloudDependencyUnavailable,
    DesktopCloudSync,
    EditPullSchedule,
)
from wattracker.cloud.models import SyncBatch
from wattracker.cloud.security import PublicKeyUnavailable
from wattracker.cloud.snapshot import snapshot_objects
from wattracker.cloud.storage import MemoryTenantStore


class MemorySecrets:
    def __init__(self):
        self.values = {}

    def get(self, account):
        return self.values.get(account)

    def set(self, account, value):
        self.values[account] = value

    def delete(self, account):
        self.values.pop(account, None)


def _fixture_db(tmp_path, count=2):
    path = tmp_path / "desktop-cloud.db"
    db.init_db(str(path))
    user_id = db.create_user("rider", "not-a-password", path=str(path))
    db.save_user_settings(user_id, {"ftp": 240, "timezone": "UTC"}, path=str(path))
    for number in range(1, count + 1):
        db.insert_activity(
            user_id,
            {
                "dedup_hash": f"desktop-cloud-{number}",
                "filename": f"ride-{number}.fit",
                "start_time": f"2026-08-{number:02d}T10:00:00",
                "duration_s": 60,
                "distance_m": 1000.0,
                "avg_power": 180.0,
                "avg_hr": 140.0,
            },
            path=str(path),
        )
    return path, user_id


def _add_stream_activity(path, user_id, number=1):
    return db.insert_activity(
        user_id,
        {
            "dedup_hash": f"desktop-cloud-stream-{number}",
            "filename": f"stream-ride-{number}.fit",
            "start_time": f"2026-08-{number:02d}T10:00:00",
            "duration_s": 3,
            "distance_m": 1000.0,
            "avg_power": 180.0,
            "avg_hr": 140.0,
            "streams": {
                "time": [0, 1, 2],
                "power": [180, None, 205],
                "heartrate": [120, 121, 123],
                "cadence": [85, 86, 87],
            },
        },
        path=str(path),
    )


def _credentials():
    return SyncCredentials(
        "c" * 64, "subscription", b"signing-key", namespace="a" * 64,
    )


def _wipe(sync, user_id):
    """Wipe what Settings would show now."""
    return sync.wipe_cloud_data(user_id, sync.status(user_id).installation_reference)


def _configured_edit_sync(path, user_id, transport, *, clock):
    store = CloudCredentialStore(MemorySecrets())
    store.save_writer(_credentials(), user_id=user_id)
    db.save_cloud_sync_state(
        user_id,
        {
            "read_endpoint": "https://cloud.example",
            "sync_endpoint": "https://sync.example",
            "enabled": True,
        },
        path=str(path),
    )
    return DesktopCloudSync(
        str(path), store, transport=transport, clock=clock,
        include_derived=False,
    )


def _two_rider_sync(tmp_path):
    path, first_user_id = _fixture_db(tmp_path, count=1)
    second_user_id = db.create_user("second-rider", "not-a-password", path=str(path))
    db.insert_activity(
        second_user_id,
        {
            "dedup_hash": "desktop-cloud-second",
            "filename": "second-ride.fit",
            "start_time": "2026-08-03T10:00:00",
            "duration_s": 60,
            "distance_m": 1000.0,
            "avg_power": 180.0,
            "avg_hr": 140.0,
        },
        path=str(path),
    )
    store = CloudCredentialStore(MemorySecrets())
    for user_id in (first_user_id, second_user_id):
        store.save_writer(_credentials(), user_id=user_id)
        db.save_cloud_sync_state(
            user_id,
            {
                "read_endpoint": "https://cloud.example",
                "sync_endpoint": "https://sync.example",
                "enabled": True,
            },
            path=str(path),
        )
    sync = DesktopCloudSync(
        str(path), store, transport=lambda *_args: (200, b'{"revision":1}'),
        include_derived=False,
    )
    assert sync.sync_once(first_user_id)[0].ok
    assert sync.sync_once(second_user_id)[0].ok
    return sync, first_user_id, second_user_id


def test_default_off_enable_disable_and_status_is_dict_compatible(tmp_path):
    path, user_id = _fixture_db(tmp_path, count=0)
    store = CloudCredentialStore(MemorySecrets())
    sync = DesktopCloudSync(str(path), store, transport=lambda *_args: (503, b"{}"))

    status = sync.status(user_id)
    assert not status.enabled
    assert not status.enrolled
    assert status.pending == 0
    assert dict(status)["devices"] == []
    assert sync.set_enabled(user_id, True).enabled
    assert not sync.set_enabled(user_id, False).enabled


def test_desktop_sync_publishes_streams_by_default(tmp_path):
    path, user_id = _fixture_db(tmp_path, count=0)
    activity_id = _add_stream_activity(path, user_id)
    store = CloudCredentialStore(MemorySecrets())
    store.save_writer(_credentials(), user_id=user_id)
    calls = []

    def transport(_url, _headers, body):
        if _url.endswith("/api/v1/edits/pull"):
            return 200, b'{"edits":[]}'
        calls.append(json.loads(body))
        return 200, b'{"revision":1}'

    sync = DesktopCloudSync(str(path), store, transport=transport)
    db.save_cloud_sync_state(
        user_id,
        {
            "read_endpoint": "https://cloud.example",
            "sync_endpoint": "https://sync.example",
            "enabled": True,
        },
        path=str(path),
    )
    try:
        results = sync.sync_once(user_id)
        assert results and all(result.ok for result in results)
        assert any(
            obj["id"] == f"stream-{activity_id}"
            for call in calls
            for obj in call["objects"]
        )
    finally:
        sync.stop()


def test_stream_option_gate_uploads_only_new_stream_objects(tmp_path):
    path, user_id = _fixture_db(tmp_path, count=0)
    activity_id = _add_stream_activity(path, user_id)
    store = CloudCredentialStore(MemorySecrets())
    store.save_writer(_credentials(), user_id=user_id)
    calls = []

    def transport(_url, _headers, body):
        if _url.endswith("/api/v1/edits/pull"):
            return 200, b'{"edits":[]}'
        calls.append(json.loads(body))
        return 200, b'{"revision":1}'

    sync = DesktopCloudSync(
        str(path), store, transport=transport, include_streams=False,
    )
    db.save_cloud_sync_state(
        user_id,
        {
            "read_endpoint": "https://cloud.example",
            "sync_endpoint": "https://sync.example",
            "enabled": True,
        },
        path=str(path),
    )
    try:
        first = sync.sync_once(user_id)
        assert first and all(result.ok for result in first)
        first_request_count = len(calls)
        assert all(
            obj["kind"] != "stream"
            for call in calls
            for obj in call["objects"]
        )

        sync.include_streams = True
        second = sync.sync_once(user_id)
        assert second and all(result.ok for result in second)
        second_objects = [
            obj
            for call in calls[first_request_count:]
            for obj in call["objects"]
        ]
        assert [obj["id"] for obj in second_objects] == [
            f"stream-{activity_id}"
        ]
    finally:
        sync.stop()


def test_enrollment_failure_never_writes_keyring_or_database(tmp_path, monkeypatch):
    path, user_id = _fixture_db(tmp_path, count=0)
    backend = MemorySecrets()
    monkeypatch.setattr(
        "wattracker.cloud.security.generate_signing_keypair",
        lambda: (b"p" * 32, b"u" * 32),
    )

    def offline(_url, _headers, _body):
        return 503, b'{"detail":"offline"}'

    sync = DesktopCloudSync(str(path), CloudCredentialStore(backend), transport=offline)
    with pytest.raises(CloudEnrollmentError):
        sync.enroll(user_id, "https://cloud.example", "I" * 32)
    assert backend.values == {}
    raw = path.read_bytes()
    assert b"cloud.example" not in raw
    assert b"subscription" not in raw


def test_enrollment_probes_secure_storage_before_consuming_invitation(tmp_path):
    path, user_id = _fixture_db(tmp_path, count=0)
    calls = []

    class BrokenSecrets(MemorySecrets):
        def set(self, account, value):
            raise CloudCredentialUnavailable("keyring unavailable")

    def transport(*args):
        calls.append(args)
        return 200, b"{}"

    sync = DesktopCloudSync(
        str(path), CloudCredentialStore(BrokenSecrets()), transport=transport,
    )
    with pytest.raises(CloudCredentialUnavailable):
        sync.enroll(user_id, "https://cloud.example", "I" * 32)
    assert calls == []


def test_enrollment_reports_missing_optional_crypto_before_network(tmp_path, monkeypatch):
    path, user_id = _fixture_db(tmp_path, count=0)
    backend = MemorySecrets()
    calls = []

    def missing_crypto():
        raise PublicKeyUnavailable("missing cryptography")

    monkeypatch.setattr(
        "wattracker.cloud.security.generate_signing_keypair", missing_crypto,
    )
    sync = DesktopCloudSync(
        str(path), CloudCredentialStore(backend),
        transport=lambda *args: calls.append(args) or (200, b"{}"),
    )
    with pytest.raises(CloudDependencyUnavailable, match=r"wattracker\[cloud\]"):
        sync.enroll(user_id, "https://cloud.example", "I" * 32)
    assert calls == []
    assert backend.values == {}


def test_endpoint_validation_is_https_only_and_rejects_authority_secrets():
    assert validate_cloud_endpoint("https://cloud.example/") == "https://cloud.example"
    for endpoint in (
        "http://cloud.example",
        "https://user:password@cloud.example",
        "https://cloud.example?token=secret",
        "https://cloud.example/#fragment",
        "https://cloud.example:bad",
    ):
        with pytest.raises(ValueError):
            validate_cloud_endpoint(endpoint)


def test_enrollment_success_stores_private_material_only_in_keyring(tmp_path, monkeypatch):
    path, user_id = _fixture_db(tmp_path, count=0)
    backend = MemorySecrets()
    calls = []
    monkeypatch.setattr(
        "wattracker.cloud.security.generate_signing_keypair",
        lambda: (b"p" * 32, b"u" * 32),
    )

    def enrolled(url, headers, body):
        calls.append((url, headers, json.loads(body)))
        return 200, json.dumps({
            "credential": "d" * 64,
            "subscription_key": "subscription-secret",
            "signature_algorithm": "ed25519",
            "signing_namespace": "e" * 64,
            "sync_endpoint": "https://server-sync.example",
        }).encode()

    sync = DesktopCloudSync(
        str(path), CloudCredentialStore(backend), transport=enrolled,
    )
    status = sync.enroll(
        user_id,
        "https://read.example",
        "I" * 32,
    )
    assert status.read_endpoint == "https://read.example"
    assert status.sync_endpoint == "https://server-sync.example"
    stored = db.get_cloud_sync_state(user_id, path=str(path))
    assert stored["read_endpoint"] == "https://read.example"
    assert stored["sync_endpoint"] == "https://server-sync.example"
    assert status.enrolled
    assert calls[0][0].endswith("/api/v1/enrollment/complete")
    assert calls[0][2]["invitation"] == "I" * 32
    assert len(calls[0][2]["public_key"]) == 64
    raw = path.read_bytes()
    assert b"subscription-secret" not in raw
    assert b"I" * 32 not in raw
    assert b"private_key" not in raw


@pytest.mark.parametrize(
    "bad_sync_endpoint",
    [
        "http://sync.example",
        "https://user:password@sync.example",
        "https://sync.example?q",
        "https://sync.example/#fragment",
        None,
        42,
        "",
    ],
    ids=["http", "userinfo", "query", "fragment", "null", "non-string", "empty"],
)
def test_enrollment_rejects_untrusted_sync_endpoint_without_persistence(
    tmp_path, monkeypatch, bad_sync_endpoint,
):
    path, user_id = _fixture_db(tmp_path, count=0)
    backend = MemorySecrets()
    monkeypatch.setattr(
        "wattracker.cloud.security.generate_signing_keypair",
        lambda: (b"p" * 32, b"u" * 32),
    )

    def enrolled(_url, _headers, _body):
        return 200, json.dumps({
            "credential": "d" * 64,
            "subscription_key": "subscription-secret",
            "signature_algorithm": "ed25519",
            "signing_namespace": "e" * 64,
            "sync_endpoint": bad_sync_endpoint,
        }).encode()

    sync = DesktopCloudSync(str(path), CloudCredentialStore(backend), transport=enrolled)
    before = db.get_cloud_sync_state(user_id, path=str(path))
    with pytest.raises(CloudEnrollmentError):
        sync.enroll(user_id, "https://read.example", "I" * 32)
    assert backend.values == {}
    assert db.get_cloud_sync_state(user_id, path=str(path)) == before


def test_enrollment_and_signing_are_scoped_to_each_local_user(tmp_path, monkeypatch):
    path, first_user_id = _fixture_db(tmp_path, count=1)
    second_user_id = db.create_user("second-rider", "not-a-password", path=str(path))
    un_enrolled_user_id = db.create_user("third-rider", "not-a-password", path=str(path))
    assert second_user_id is not None
    assert un_enrolled_user_id is not None
    db.insert_activity(
        second_user_id,
        {
            "dedup_hash": "desktop-cloud-second",
            "filename": "second-ride.fit",
            "start_time": "2026-08-03T10:00:00",
            "duration_s": 60,
            "distance_m": 1000.0,
            "avg_power": 180.0,
            "avg_hr": 140.0,
        },
        path=str(path),
    )
    monkeypatch.setattr(
        "wattracker.cloud.security.generate_signing_keypair",
        lambda: (b"p" * 32, b"u" * 32),
    )
    monkeypatch.setattr(
        "wattracker.cloud.client.sign_request_ed25519",
        lambda signing_key, canonical: sign_request(signing_key, canonical),
    )
    enrollment = {
        "A" * 32: ("a" * 64, "subscription-a", "1" * 64),
        "B" * 32: ("b" * 64, "subscription-b", "2" * 64),
    }
    signed_requests = []

    def transport(url, headers, body):
        if url.endswith("/api/v1/enrollment/complete"):
            invitation = json.loads(body)["invitation"]
            credential, subscription, namespace = enrollment[invitation]
            return 200, json.dumps({
                "credential": credential,
                "subscription_key": subscription,
                "signature_algorithm": "ed25519",
                "signing_namespace": namespace,
                "sync_endpoint": "https://sync.example",
            }).encode()
        if url.endswith("/api/v1/sync/batches"):
            signed_requests.append((headers, body))
            return 200, b'{"revision":1}'
        raise AssertionError(f"unexpected cloud URL: {url}")

    store = CloudCredentialStore(MemorySecrets())
    sync = DesktopCloudSync(str(path), store, transport=transport)
    assert sync.enroll(first_user_id, "https://cloud.example", "A" * 32).enrolled
    assert sync.enroll(second_user_id, "https://cloud.example", "B" * 32).enrolled
    assert not sync.status(un_enrolled_user_id).enrolled

    db.save_cloud_sync_state(
        first_user_id, {"enabled": True}, path=str(path),
    )
    db.save_cloud_sync_state(
        second_user_id, {"enabled": True}, path=str(path),
    )
    assert sync.sync_once(first_user_id)[0].ok
    assert sync.sync_once(second_user_id)[0].ok

    assert [headers["X-Writer-Credential"] for headers, _body in signed_requests] == [
        "a" * 64, "b" * 64,
    ]
    users_by_credential = {
        "a" * 64: first_user_id,
        "b" * 64: second_user_id,
    }
    for headers, body in signed_requests:
        credential = store.load_writer(
            user_id=users_by_credential[headers["X-Writer-Credential"]],
        )
        canonical = canonical_request(
            "POST", "/api/v1/sync/batches", credential.namespace,
            int(headers["X-Writer-Timestamp"]), headers["X-Writer-Nonce"],
            digest_body(body), headers["X-Writer-Idempotency-Key"],
            headers["X-Writer-Revision"],
        )
        assert sign_request(credential.signing_key, canonical) == headers[
            "X-Writer-Signature"
        ]


def test_offline_queue_retry_and_drain_preserves_snapshot_ledger(tmp_path):
    path, user_id = _fixture_db(tmp_path, count=1)
    backend = MemorySecrets()
    store = CloudCredentialStore(backend)
    store.save_writer(_credentials(), user_id=user_id)
    responses = [(503, b'{"detail":"offline"}'), (200, b'{"revision":1}')]

    def transport(_url, _headers, _body):
        if _url.endswith("/api/v1/edits/pull"):
            return 404, b"{}"
        return responses.pop(0)

    sync = DesktopCloudSync(
        str(path), store, transport=transport, retry_base_seconds=1,
    )
    db.save_cloud_sync_state(
        user_id,
        {
            "read_endpoint": "https://cloud.example",
            "sync_endpoint": "https://sync.example",
            "enabled": True,
        },
        path=str(path),
    )
    first = sync.sync_once(user_id)
    assert first[0].status_code == 503
    assert sync.status(user_id).pending > 0
    assert sync.status(user_id).retry == 1
    second = sync.sync_once(user_id)
    assert second[0].ok
    assert sync.status(user_id).pending == 0
    assert sync.status(user_id).retry == 0
    assert sync.status(user_id).last_success is not None


def test_default_batch_limit_uses_the_measured_100_object_page(tmp_path):
    path, user_id = _fixture_db(tmp_path, count=101)
    store = CloudCredentialStore(MemorySecrets())
    store.save_writer(_credentials(), user_id=user_id)
    bodies = []

    def transport(_url, _headers, body):
        if _url.endswith("/api/v1/edits/pull"):
            return 200, b'{"edits":[]}'
        bodies.append(json.loads(body))
        return 200, b'{"revision":1}'

    sync = DesktopCloudSync(
        str(path), store, transport=transport, include_derived=False,
    )
    db.save_cloud_sync_state(
        user_id,
        {
            "read_endpoint": "https://cloud.example",
            "sync_endpoint": "https://sync.example",
            "enabled": True,
        },
        path=str(path),
    )
    results = sync.sync_once(user_id)

    assert all(result.ok for result in results)
    assert [len(body["objects"]) for body in bodies] == [100, 1]


def test_timeout_then_retry_replays_same_batch_and_records_success(tmp_path):
    path, user_id = _fixture_db(tmp_path, count=1)
    credentials = _credentials()
    store = CloudCredentialStore(MemorySecrets())
    store.save_writer(credentials, user_id=user_id)
    db.save_cloud_sync_state(
        user_id,
        {
            "read_endpoint": "https://cloud.example",
            "sync_endpoint": "https://sync.example",
            "enabled": True,
        },
        path=str(path),
    )
    server_store = MemoryTenantStore()
    requests = []

    def transport(_url, headers, body):
        if _url.endswith("/api/v1/edits/pull"):
            return 404, b"{}"
        wire = json.loads(body)
        requests.append((dict(headers), wire))
        batch = SyncBatch.from_wire(wire)
        applied = server_store.apply(credentials.namespace, str(user_id), batch)
        if len(requests) == 1:
            raise TimeoutError("server committed before the client timed out")
        return 200, json.dumps({
            "revision": applied.revision,
            "replayed": applied.replay,
        }).encode()

    sync = DesktopCloudSync(
        str(path), store, transport=transport, include_derived=False,
        retry_base_seconds=1,
    )
    first = sync.sync_once(user_id)
    first_status = sync.status(user_id)
    assert first and not first[0].ok
    assert first[0].status_code is None
    assert first[0].detail == UPLOAD_TIMEOUT_MESSAGE
    assert first_status.pending > 0
    assert first_status.retry == 1
    assert first_status.last_error == UPLOAD_TIMEOUT_MESSAGE
    assert "server committed" not in first_status.last_error

    second = sync.sync_once(user_id)
    second_status = sync.status(user_id)
    assert second and second[0].ok and second[0].replayed
    assert len(requests) == 2
    assert requests[0][0]["X-Writer-Idempotency-Key"] == requests[1][0][
        "X-Writer-Idempotency-Key"
    ]
    assert requests[0][1]["batch_id"] == requests[1][1]["batch_id"]
    assert requests[0][1] == requests[1][1]
    assert second_status.pending == 0
    assert second_status.retry == 0
    assert second_status.last_error is None
    assert second_status.last_success is not None


def test_disable_between_pages_stops_before_the_next_outbound_request(tmp_path):
    path, user_id = _fixture_db(tmp_path, count=2)
    store = CloudCredentialStore(MemorySecrets())
    store.save_writer(_credentials(), user_id=user_id)
    calls = []
    sync = None

    def transport(url, _headers, _body):
        if url.endswith("/api/v1/edits/pull"):
            return 404, b"{}"
        calls.append(url)
        sync.set_enabled(user_id, False)
        return 200, b'{"revision":1}'

    sync = DesktopCloudSync(
        str(path), store, transport=transport, batch_limit=1,
        include_derived=False,
    )
    db.save_cloud_sync_state(
        user_id,
        {
            "read_endpoint": "https://cloud.example",
            "sync_endpoint": "https://sync.example",
            "enabled": True,
        },
        path=str(path),
    )
    sync.sync_once(user_id)
    assert calls == ["https://sync.example/api/v1/sync/batches"]
    conn = sqlite3.connect(path)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM cloud_publication_ledger WHERE user_id = ?",
            (user_id,),
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_derived_first_is_opt_in_and_activity_order_is_newest_first(tmp_path):
    path, user_id = _fixture_db(tmp_path, count=2)
    legacy = snapshot_objects(str(path), user_id, include_derived=True)
    ordered = snapshot_objects(
        str(path), user_id, include_derived=True, derived_first=True,
    )
    assert legacy[0].kind == "activity"
    assert ordered[0].kind not in {"activity", "activity_detail", "stream"}
    activities = [obj for obj in ordered if obj.kind == "activity"]
    assert [obj.object_id for obj in activities] == ["activity-2", "activity-1"]


def test_request_sync_only_enqueues_and_pairing_uses_exact_signed_routes(tmp_path, monkeypatch):
    path, user_id = _fixture_db(tmp_path, count=0)
    credentials = _credentials()
    captured = []

    def transport(url, headers, body, method):
        captured.append((method, url, headers, body))
        if url.endswith("pairing-codes"):
            return 200, b'{"pairing_code":"ABCD-EFGH-JKMN","expires_at":1800000000,"expires_in":900}'
        if url.endswith("/devices"):
            return 200, json.dumps({"devices": [{
                "credential_id": "b" * 64, "label": "Phone", "subscription_key": "leak",
            }]}).encode()
        return 200, b'{"revoked":true}'

    store = CloudCredentialStore(MemorySecrets())
    store.save_writer(credentials, user_id=user_id)
    sync = DesktopCloudSync(str(path), store, transport=transport)
    db.save_cloud_sync_state(
        user_id,
        {
            "read_endpoint": "https://cloud.example",
            "sync_endpoint": "https://sync.example",
            "enabled": True,
        },
        path=str(path),
    )
    before = len(captured)
    assert sync.request_sync(user_id)
    assert len(captured) == before
    assert sync.mint_pairing_code(user_id)["pairing_code"] == "ABCD-EFGH-JKMN"
    assert sync.list_devices(user_id)[0] == {"credential_id": "b" * 64, "label": "Phone"}
    assert sync.revoke_device(user_id, "b" * 64)
    assert [(method, url) for method, url, _headers, _body in captured] == [
        ("POST", "https://cloud.example/api/v1/devices/pairing-codes"),
        ("GET", "https://cloud.example/api/v1/devices"),
        ("POST", "https://cloud.example/api/v1/devices/" + "b" * 64 + "/revoke"),
    ]
    for method, url, headers, body in captured:
        path_part = url.split("cloud.example", 1)[1]
        canonical = canonical_request(
            method, path_part, credentials.namespace, int(headers["X-Writer-Timestamp"]),
            headers["X-Writer-Nonce"], digest_body(body),
            headers["X-Writer-Idempotency-Key"], headers["X-Writer-Revision"],
        )
        assert sign_request(credentials.signing_key, canonical) == headers["X-Writer-Signature"]

    sync.set_enabled(user_id, False)
    captured.clear()
    # Pairing a new device is gated by the kill switch; reading the device list
    # and revoking one are the two deliberate exceptions, because that pair is
    # the rider's recovery path after losing a device.
    assert sync.mint_pairing_code(user_id) is None
    assert sync.list_devices(user_id)[0] == {"credential_id": "b" * 64, "label": "Phone"}
    assert sync.revoke_device(user_id, "b" * 64)
    assert [(method, url) for method, url, _headers, _body in captured] == [
        ("GET", "https://cloud.example/api/v1/devices"),
        ("POST", "https://cloud.example/api/v1/devices/" + "b" * 64 + "/revoke"),
    ]


def test_cloud_wipe_uses_signed_empty_request_and_clears_local_credential(tmp_path):
    path, user_id = _fixture_db(tmp_path, count=0)
    credentials = _credentials()
    captured = []

    def transport(url, headers, body, method):
        captured.append((method, url, headers, body))
        return 200, b'{"wiped":true}'

    store = CloudCredentialStore(MemorySecrets())
    store.save_writer(credentials, user_id=user_id)
    sync = DesktopCloudSync(str(path), store, transport=transport)
    db.save_cloud_sync_state(
        user_id,
        {
            "read_endpoint": "https://cloud.example",
            "sync_endpoint": "https://sync.example",
            "enabled": True,
        },
        path=str(path),
    )

    assert _wipe(sync, user_id) is True
    assert store.load_writer(user_id=user_id) is None
    assert db.get_cloud_sync_state(user_id, path=str(path))["enabled"] is False
    assert [(method, url) for method, url, _headers, _body in captured] == [
        ("POST", "https://cloud.example/api/v1/account/wipe"),
    ]
    method, _url, headers, body = captured[0]
    canonical = canonical_request(
        method, "/api/v1/account/wipe", credentials.namespace,
        int(headers["X-Writer-Timestamp"]), headers["X-Writer-Nonce"],
        digest_body(body), headers["X-Writer-Idempotency-Key"],
        headers["X-Writer-Revision"],
    )
    assert body == b""
    assert sign_request(credentials.signing_key, canonical) == headers["X-Writer-Signature"]


def test_cloud_wipe_404_clears_local_credential_disables_sync_and_forces_republish(tmp_path):
    path, user_id = _fixture_db(tmp_path, count=1)
    credentials = _credentials()
    calls = []

    def transport(url, headers, body, method):
        calls.append((method, url))
        return 404, b'{"detail":"not found"}'

    store = CloudCredentialStore(MemorySecrets())
    store.save_writer(credentials, user_id=user_id)
    db.save_cloud_sync_state(
        user_id,
        {
            "read_endpoint": "https://cloud.example",
            "sync_endpoint": "https://sync.example",
            "enabled": True,
        },
        path=str(path),
    )
    sync = DesktopCloudSync(str(path), store, transport=transport, include_derived=False)
    assert _wipe(sync, user_id) is False
    assert store.load_writer(user_id=user_id) is None
    assert not db.get_cloud_sync_state(user_id, path=str(path))["enabled"]

    # A new enrollment can use the same local database and must publish the
    # local snapshot again after the remote scope disappeared.
    replacement = _credentials()
    store.save_writer(replacement, user_id=user_id)
    db.save_cloud_sync_state(user_id, {"enabled": True}, path=str(path))
    payloads = []

    def republish_transport(_url, _headers, body, _method):
        payloads.append(body)
        return 200, b'{"revision":1}'

    sync.transport = republish_transport
    sync._transport_accepts_method = True
    results = sync.sync_once(user_id)
    assert results and results[0].ok
    assert payloads, "wipe must clear publication acknowledgements"


def test_cloud_wipe_503_keeps_local_writer_and_sync_enabled(tmp_path):
    path, user_id = _fixture_db(tmp_path, count=0)
    credentials = _credentials()

    store = CloudCredentialStore(MemorySecrets())
    store.save_writer(credentials, user_id=user_id)
    db.save_cloud_sync_state(
        user_id,
        {
            "read_endpoint": "https://cloud.example",
            "sync_endpoint": "https://sync.example",
            "enabled": True,
        },
        path=str(path),
    )
    sync = DesktopCloudSync(
        str(path), store,
        transport=lambda *_args: (503, b'{"detail":"unavailable"}'),
    )

    assert _wipe(sync, user_id) is None
    assert store.load_writer(user_id=user_id) is not None
    assert db.get_cloud_sync_state(user_id, path=str(path))["enabled"] is True


def test_cloud_wipe_transport_exception_keeps_local_writer_and_sync_enabled(tmp_path):
    path, user_id = _fixture_db(tmp_path, count=0)
    credentials = _credentials()

    def transport(*_args):
        raise OSError("network unavailable")

    store = CloudCredentialStore(MemorySecrets())
    store.save_writer(credentials, user_id=user_id)
    db.save_cloud_sync_state(
        user_id,
        {
            "read_endpoint": "https://cloud.example",
            "sync_endpoint": "https://sync.example",
            "enabled": True,
        },
        path=str(path),
    )
    sync = DesktopCloudSync(str(path), store, transport=transport)

    assert _wipe(sync, user_id) is None
    assert store.load_writer(user_id=user_id) is not None
    assert db.get_cloud_sync_state(user_id, path=str(path))["enabled"] is True


def test_unchanged_sync_skips_snapshot_rebuild(tmp_path, monkeypatch):
    path, user_id = _fixture_db(tmp_path, count=1)
    store = CloudCredentialStore(MemorySecrets())
    store.save_writer(_credentials(), user_id=user_id)
    calls = []

    def transport(_url, _headers, body):
        if _url.endswith("/api/v1/edits/pull"):
            return 200, b'{"edits":[]}'
        calls.append(json.loads(body))
        return 200, b'{"revision":1}'

    sync = DesktopCloudSync(
        str(path), store, transport=transport, include_derived=False,
    )
    db.save_cloud_sync_state(
        user_id,
        {
            "read_endpoint": "https://cloud.example",
            "sync_endpoint": "https://sync.example",
            "enabled": True,
        },
        path=str(path),
    )
    try:
        assert sync.sync_once(user_id)[0].ok
        assert len(calls) == 1

        monkeypatch.setattr(
            "wattracker.cloud.snapshot._all_snapshot_objects",
            lambda *_args, **_kwargs: pytest.fail("unchanged snapshot rebuilt"),
        )
        assert sync.sync_once(user_id) == []
        assert len(calls) == 1
    finally:
        sync.stop()


def test_edit_pull_runs_before_snapshot_gate_and_publish_precedes_ack(tmp_path):
    path, user_id = _fixture_db(tmp_path, count=1)
    now = [dt.datetime(2026, 8, 15, 12, tzinfo=dt.timezone.utc).timestamp()]
    edit = {
        "edit_id": "a" * 32, "activity_id": 1, "rpe": 6,
        "base_rpe": None, "created_at": now[0],
    }
    calls = []
    published = []
    pull_count = 0

    def transport(url, _headers, body):
        nonlocal pull_count
        if url.endswith("/api/v1/edits/pull"):
            calls.append("pull")
            pull_count += 1
            return 200, json.dumps({"edits": [] if pull_count == 1 else [edit]}).encode()
        if url.endswith("/api/v1/sync/batches"):
            calls.append("publish")
            published.append(json.loads(body))
            return 200, b'{"revision":1}'
        if url.endswith("/api/v1/edits/ack"):
            calls.append("ack")
            assert json.loads(body) == {
                "results": [{"edit_id": "a" * 32, "status": "applied"}]
            }
            return 200, b'{"acked":1}'
        pytest.fail(f"unexpected cloud request: {url}")

    sync = _configured_edit_sync(path, user_id, transport, clock=lambda: now[0])
    try:
        first_results = sync.sync_once(user_id)
        assert first_results and all(result.ok for result in first_results)
        now[0] += 600
        results = sync.sync_once(user_id)
    finally:
        sync.stop()

    assert results and all(result.ok for result in results)
    assert calls == ["pull", "publish", "pull", "publish", "ack"]
    activity = next(obj for obj in published[1]["objects"] if obj["kind"] == "activity")
    assert activity["data"]["rpe"] == 6
    assert db.get_activity(user_id, 1, path=str(path))["rpe"] == 6


def test_failed_publish_retries_edit_without_duplicate_write(tmp_path, monkeypatch):
    path, user_id = _fixture_db(tmp_path, count=1)
    now = dt.datetime(2026, 8, 15, 12, tzinfo=dt.timezone.utc).timestamp()
    edit = {
        "edit_id": "b" * 32, "activity_id": 1, "rpe": 6,
        "base_rpe": None, "created_at": now,
    }
    calls = []
    publish_attempts = 0
    writes = []
    original_set = db.set_activity_rpe

    def set_activity_rpe(*args, **kwargs):
        writes.append((args, kwargs))
        return original_set(*args, **kwargs)

    monkeypatch.setattr(db, "set_activity_rpe", set_activity_rpe)

    def transport(url, _headers, body):
        if url.endswith("/api/v1/edits/pull"):
            calls.append("pull")
            return 200, json.dumps({"edits": [edit]}).encode()
        if url.endswith("/api/v1/sync/batches"):
            calls.append("publish")
            nonlocal publish_attempts
            publish_attempts += 1
            if publish_attempts == 1:
                return 503, b'{"detail":"offline"}'
            return 200, b'{"revision":2}'
        if url.endswith("/api/v1/edits/ack"):
            calls.append("ack")
            return 200, b'{"acked":1}'
        pytest.fail(f"unexpected cloud request: {url}")

    sync = _configured_edit_sync(path, user_id, transport, clock=lambda: now)
    try:
        results = sync.sync_once(user_id)
        assert results and not results[0].ok
        assert calls == ["pull", "publish"]
        assert sync._edit_schedule(user_id).pending
        retry = sync.sync_once(user_id)
        assert retry and all(result.ok for result in retry)
    finally:
        sync.stop()
    assert calls == ["pull", "publish", "pull", "publish", "ack"]
    assert len(writes) == 1
    assert db.get_activity(user_id, 1, path=str(path))["rpe"] == 6


def test_edit_ack_429_retry_after_defers_the_next_pull(tmp_path):
    path, user_id = _fixture_db(tmp_path, count=1)
    now = dt.datetime(2026, 8, 15, 12, tzinfo=dt.timezone.utc).timestamp()
    edit = {
        "edit_id": "e" * 32, "activity_id": 1, "rpe": 6,
        "base_rpe": None, "created_at": now,
    }

    def transport(url, _headers, _body):
        if url.endswith("/api/v1/edits/pull"):
            return 200, json.dumps({"edits": [edit]}).encode()
        if url.endswith("/api/v1/sync/batches"):
            return 200, b'{"revision":1}'
        if url.endswith("/api/v1/edits/ack"):
            return 429, b'{"detail":"quota"}', {"Retry-After": "120"}
        pytest.fail(f"unexpected cloud request: {url}")

    sync = _configured_edit_sync(path, user_id, transport, clock=lambda: now)
    try:
        assert all(result.ok for result in sync.sync_once(user_id))
        schedule = sync._edit_schedule(user_id)
        assert schedule.retry_until == now + 120
        assert schedule.next_due(now) == now + 120
    finally:
        sync.stop()


def test_cloud_sync_state_read_error_counts_one_pull_and_sets_retry_backoff(
    tmp_path, monkeypatch,
):
    path, user_id = _fixture_db(tmp_path, count=1)
    now = 100_000.0
    calls = []

    def transport(url, _headers, _body):
        calls.append(url)
        if url.endswith("/api/v1/edits/pull"):
            pytest.fail("a state-read error must not attempt an edit pull")
        if url.endswith("/api/v1/sync/batches"):
            return 200, b'{"revision":1}'
        pytest.fail(f"unexpected cloud request: {url}")

    sync = _configured_edit_sync(path, user_id, transport, clock=lambda: now)
    original_get_state = db.get_cloud_sync_state
    read_count = 0

    def fail_edit_schedule_read(uid, *, path=None):
        nonlocal read_count
        read_count += 1
        if read_count == 2:
            raise sqlite3.OperationalError("temporary state read failure")
        return original_get_state(uid, path=path)

    monkeypatch.setattr(db, "get_cloud_sync_state", fail_edit_schedule_read)
    try:
        results = sync.sync_once(user_id)
        schedule = sync._edit_schedule(user_id)
        assert results and all(result.ok for result in results)
        assert schedule.pulls_today == 1
        assert schedule.retry_until == now + 60
        assert schedule.next_due(now) == now + 60
        assert calls and all(url.endswith("/api/v1/sync/batches") for url in calls)
    finally:
        sync.stop()


def test_sync_once_recovers_pending_ftp_feedback_before_pulling(tmp_path, monkeypatch):
    path, user_id = _fixture_db(tmp_path, count=1)
    calls = []

    def transport(url, _headers, _body):
        calls.append("pull" if url.endswith("/api/v1/edits/pull") else "publish")
        if url.endswith("/api/v1/edits/pull"):
            return 200, b'{"edits":[]}'
        return 200, b'{"revision":1}'

    sync = _configured_edit_sync(path, user_id, transport, clock=lambda: 100)
    from wattracker.ingest import importer
    expected_path = str(path)

    def recover(uid, now, *, path):
        assert uid == user_id
        assert now.timestamp() == 100
        assert path == expected_path
        calls.append("recover")
        return 1

    monkeypatch.setattr(importer, "retry_pending_cloud_rpe_feedback", recover)
    try:
        assert all(result.ok for result in sync.sync_once(user_id))
        assert calls == ["recover", "pull", "publish"]
    finally:
        sync.stop()


def test_replaced_edit_stale_ack_is_noop_then_new_edit_conflicts(tmp_path):
    path, user_id = _fixture_db(tmp_path, count=1)
    now = dt.datetime(2026, 8, 15, 12, tzinfo=dt.timezone.utc).timestamp()
    assert db.set_activity_rpe(user_id, 1, 4, path=str(path))
    first = {
        "edit_id": "c" * 32, "activity_id": 1, "rpe": 6,
        "base_rpe": 4, "created_at": now,
    }
    replacement = {
        "edit_id": "d" * 32, "activity_id": 1, "rpe": 8,
        "base_rpe": 4, "created_at": now + 1,
    }
    pending = [first]
    pulls = []
    acks = []
    publishes = []

    def transport(url, _headers, body):
        if url.endswith("/api/v1/edits/pull"):
            pulls.append(1)
            return 200, json.dumps({"edits": list(pending)}).encode()
        if url.endswith("/api/v1/sync/batches"):
            publishes.append(json.loads(body))
            return 200, b'{"revision":1}'
        if url.endswith("/api/v1/edits/ack"):
            results = json.loads(body)["results"]
            acks.extend(results)
            if results[0]["edit_id"] == first["edit_id"]:
                # The phone replaced E1 before its acknowledgement arrived.
                pending[:] = [replacement]
                return 200, b'{"acked":0}'
            pending.clear()
            return 200, b'{"acked":1}'
        pytest.fail(f"unexpected cloud request: {url}")

    sync = _configured_edit_sync(path, user_id, transport, clock=lambda: now)
    try:
        assert all(result.ok for result in sync.sync_once(user_id))
        assert sync.sync_once(user_id) == []
    finally:
        sync.stop()

    assert len(pulls) == 2
    assert len(publishes) == 1
    assert acks == [
        {"edit_id": first["edit_id"], "status": "applied"},
        {"edit_id": replacement["edit_id"], "status": "conflict"},
    ]
    assert db.get_activity(user_id, 1, path=str(path))["rpe"] == 6


def test_edit_pull_404_backs_off_without_recording_failure_or_skipping_publish(tmp_path):
    path, user_id = _fixture_db(tmp_path, count=1)
    now = dt.datetime(2026, 8, 15, 12, tzinfo=dt.timezone.utc).timestamp()
    calls = []

    def transport(url, _headers, _body):
        if url.endswith("/api/v1/edits/pull"):
            calls.append("pull")
            return 404, b'{}'
        if url.endswith("/api/v1/sync/batches"):
            calls.append("publish")
            return 200, b'{"revision":1}'
        pytest.fail(f"unexpected cloud request: {url}")

    sync = _configured_edit_sync(path, user_id, transport, clock=lambda: now)
    try:
        results = sync.sync_once(user_id)
        assert results and all(result.ok for result in results)
        state = db.get_cloud_sync_state(user_id, path=str(path))
        assert state["retry_count"] == 0
        assert state["next_retry_at"] is None
        assert state["last_error"] is None
        assert calls == ["pull", "publish"]
        assert sync._edit_schedule(user_id).unsupported_until == now + 86_400
    finally:
        sync.stop()


def test_edit_pull_schedule_decays_and_caps_idle_polls(tmp_path):
    schedule = EditPullSchedule(clock=lambda: 0.0)
    schedule.start(0)
    assert schedule.due(0)
    schedule.pulled(0, has_edits=False)
    assert schedule.next_due(0) == 600
    assert not schedule.due(599)
    assert schedule.due(600)
    schedule.pulled(600, has_edits=False)
    assert schedule.next_due(600) == 1_800
    assert not schedule.due(1_799)
    assert schedule.due(1_800)
    schedule.pulled(1_800, has_edits=False)
    assert schedule.next_due(1_800) == 7_200
    assert not schedule.due(7_199)
    assert schedule.due(7_200)
    schedule.pulled(7_200, has_edits=False)
    assert schedule.next_due(7_200) == 21_600
    assert not schedule.due(21_599)
    assert schedule.due(21_600)
    schedule.published(10_000)
    assert schedule.next_due(10_000) == 10_600
    assert not schedule.due(10_599)

    idle = EditPullSchedule(clock=lambda: 0.0)
    idle.start(0)
    pulls = 0
    for now in range(0, 86_401, 60):
        if idle.due(now):
            pulls += 1
            idle.pulled(now, has_edits=False)
    assert pulls <= 8
    assert idle.pulls_today == 1  # the final poll landed at the UTC day edge
    assert not idle.due(86_401)
    assert idle.next_due(86_401) == 172_800
    assert idle.due(172_800)


def test_next_due_clears_expired_unsupported_window_without_backlog_burst():
    schedule = EditPullSchedule(clock=lambda: 0.0)
    schedule.start(0)
    schedule.pulled(0, has_edits=False)
    schedule.unsupported(10)
    assert schedule.next_due(86_409) == 86_410
    assert schedule.unsupported_until == 86_410
    assert schedule.next_due(86_410) == 86_410
    assert schedule.unsupported_until is None
    assert schedule.anchor == 86_410
    schedule.pulled(86_410, has_edits=False)
    assert schedule.next_due(86_410) == 87_010


def test_pending_edits_obey_daily_cap_and_retry_after():
    schedule = EditPullSchedule(clock=lambda: 0.0)
    schedule.start(100)
    schedule.pending = True
    schedule.pulls_today = 8
    schedule.immediate = True
    assert not schedule.due(100)
    assert schedule.next_due(100) == 86_400

    schedule.pulls_today = 1
    schedule.retry_pull(100, 120)
    assert not schedule.due(100)
    assert schedule.next_due(100) == 220
    assert not schedule.due(219)
    assert schedule.due(220)


@pytest.mark.parametrize("failure_mode", ["daily-cap", "expired-404"])
def test_scheduler_requeue_bounds_sync_once_calls_under_frozen_clock(
    tmp_path, failure_mode,
):
    path, user_id = _fixture_db(tmp_path, count=0)
    now = 86_400 * 10 + 100
    db.save_cloud_sync_state(user_id, {"enabled": True}, path=str(path))
    sync = DesktopCloudSync(
        str(path), CloudCredentialStore(MemorySecrets()), clock=lambda: now,
    )
    schedule = sync._edit_schedule(user_id)
    schedule.start(now)
    if failure_mode == "daily-cap":
        schedule.pulls_today = 8
        schedule.pending = True
        schedule.immediate = True
    else:
        schedule.anchor = now - 90_000
        schedule.slot = 1
        schedule.immediate = False
        schedule.unsupported_until = now - 1

    calls = []
    requeue_observations = []
    first_call = threading.Event()
    original_next_due = schedule.next_due

    def observe_next_due(current=None):
        result = original_next_due(current)
        if failure_mode == "expired-404":
            requeue_observations.append((
                result, schedule.unsupported_until, schedule.anchor,
                schedule.immediate,
            ))
        return result

    schedule.next_due = observe_next_due

    def sync_cycle(_uid):
        if failure_mode == "expired-404":
            if not calls:
                # Model a 404 backoff that expired while the worker was idle.
                # The scheduler's requeue path must clear it via next_due;
                # calling due() here would hide that regression.
                schedule.unsupported_until = now - 1
            else:
                # The post-backoff retry also receives a 404 and starts a new
                # bounded window instead of spinning in this test cycle.
                schedule.pulled(now, has_edits=False)
                schedule.unsupported(now)
        calls.append(now)
        first_call.set()
        return []

    sync.sync_once = sync_cycle
    with sync._scheduler_lock:
        sync._scheduled[user_id] = now
    sync._stop_event.clear()
    worker = threading.Thread(target=sync._run_scheduler, daemon=True)
    sync._worker = worker
    worker.start()
    expected_calls = 1 if failure_mode == "daily-cap" else 2
    try:
        assert first_call.wait(5)
        with sync._scheduler_lock:
            settled = sync._scheduler_lock.wait_for(
                lambda: (
                    len(calls) > expected_calls
                    or sync._scheduled.get(user_id, now) > now
                ),
                timeout=5.0,
            )
            scheduled_due = sync._scheduled.get(user_id)
        assert settled, (
            f"scheduler did not settle (calls={len(calls)}, "
            f"scheduled={scheduled_due})"
        )
        # Keep a short settle window after requeue to confirm the worker stays
        # parked and does not spin extra sync_once calls under the frozen clock.
        time.sleep(0.05)
        assert len(calls) == expected_calls
        if failure_mode == "expired-404":
            assert requeue_observations[0] == (now, None, now, True)
        with sync._scheduler_lock:
            assert sync._scheduled[user_id] > now
    finally:
        sync.stop()


def test_idle_sync_does_not_construct_client(tmp_path, monkeypatch):
    path, user_id = _fixture_db(tmp_path, count=0)
    now = 1_000.0
    sync = DesktopCloudSync(
        str(path), CloudCredentialStore(MemorySecrets()), clock=lambda: now,
    )
    db.save_cloud_sync_state(
        user_id,
        {
            "enabled": True,
            "read_endpoint": "https://read.example",
            "sync_endpoint": "https://sync.example",
        },
        path=str(path),
    )
    schedule = sync._edit_schedule(user_id)
    schedule.start(now)
    schedule.pulled(now, has_edits=False)
    monkeypatch.setattr(sync, "_snapshot_gate_unchanged", lambda _uid: True)
    monkeypatch.setattr(
        sync, "_client", lambda _uid: pytest.fail("idle sync read credentials"),
    )

    assert sync.sync_once(user_id) == []


def test_same_count_activity_edit_invalidates_snapshot_gate(tmp_path):
    path, user_id = _fixture_db(tmp_path, count=1)
    store = CloudCredentialStore(MemorySecrets())
    store.save_writer(_credentials(), user_id=user_id)
    calls = []

    def transport(_url, _headers, body):
        if _url.endswith("/api/v1/edits/pull"):
            return 200, b'{"edits":[]}'
        calls.append(json.loads(body))
        return 200, b'{"revision":1}'

    sync = DesktopCloudSync(
        str(path), store, transport=transport, include_derived=False,
    )
    db.save_cloud_sync_state(
        user_id,
        {
            "read_endpoint": "https://cloud.example",
            "sync_endpoint": "https://sync.example",
            "enabled": True,
        },
        path=str(path),
    )
    try:
        assert sync.sync_once(user_id)[0].ok
        conn = sqlite3.connect(path)
        try:
            conn.execute(
                "UPDATE activities SET avg_power = 210 "
                "WHERE user_id = ? AND id = 1",
                (user_id,),
            )
            conn.commit()
        finally:
            conn.close()

        assert sync.sync_once(user_id)[0].ok
        assert len(calls) == 2
        assert calls[1]["objects"][0]["data"]["avg_power"] == 210
    finally:
        sync.stop()


def test_source_write_racing_success_baseline_is_published_next_cycle(
    tmp_path, monkeypatch,
):
    path, user_id = _fixture_db(tmp_path, count=1)
    store = CloudCredentialStore(MemorySecrets())
    store.save_writer(_credentials(), user_id=user_id)
    calls = []

    def transport(_url, _headers, body):
        if _url.endswith("/api/v1/edits/pull"):
            return 200, b'{"edits":[]}'
        calls.append(json.loads(body))
        return 200, b'{"revision":1}'

    sync = DesktopCloudSync(
        str(path), store, transport=transport, include_derived=False,
    )
    db.save_cloud_sync_state(
        user_id,
        {
            "read_endpoint": "https://cloud.example",
            "sync_endpoint": "https://sync.example",
            "enabled": True,
        },
        path=str(path),
    )

    original_record_success = sync._record_success
    raced = False

    def race_before_success_capture(uid, *args):
        nonlocal raced
        if not raced:
            raced = True
            db.insert_activity(
                user_id,
                {
                    "dedup_hash": "desktop-cloud-2",
                    "filename": "ride-2.fit",
                    "start_time": "2026-08-02T10:00:00",
                    "duration_s": 60,
                    "distance_m": 1000.0,
                    "avg_power": 220.0,
                    "avg_hr": 145.0,
                },
                path=str(path),
            )
        original_record_success(uid, *args)

    monkeypatch.setattr(sync, "_record_success", race_before_success_capture)
    try:
        assert sync.sync_once(user_id)[0].ok
        assert raced

        assert sync.sync_once(user_id)[0].ok
        assert len(calls) == 2
        assert [obj["id"] for obj in calls[1]["objects"]] == ["activity-2"]
    finally:
        sync.stop()


def test_gate_connection_drop_invalidates_all_rider_baselines(tmp_path, monkeypatch):
    sync, first_user_id, second_user_id = _two_rider_sync(tmp_path)
    try:
        assert set(sync._snapshot_gate_baseline) == {first_user_id, second_user_id}

        def connection_dropped(*_args):
            raise sqlite3.OperationalError("connection dropped")

        monkeypatch.setattr(
            "wattracker.cloud.desktop_sync.snapshot_change_token",
            connection_dropped,
        )

        assert sync._snapshot_gate_token(first_user_id) is None
        assert sync._snapshot_gate_baseline == {}
    finally:
        sync.stop()


def test_record_success_transaction_failure_invalidates_all_rider_baselines(tmp_path):
    sync, first_user_id, second_user_id = _two_rider_sync(tmp_path)

    class FailingTransactionConnection:
        def __init__(self, connection):
            self.connection = connection

        def execute(self, statement, *args):
            if statement == "BEGIN IMMEDIATE":
                raise sqlite3.OperationalError("database is locked")
            return self.connection.execute(statement, *args)

        def rollback(self):
            return self.connection.rollback()

        def close(self):
            return self.connection.close()

    try:
        assert set(sync._snapshot_gate_baseline) == {first_user_id, second_user_id}
        sync._snapshot_gate_connection = FailingTransactionConnection(
            sync._snapshot_gate_connection,
        )

        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            sync._record_success(first_user_id, None)
        assert sync._snapshot_gate_baseline == {}
    finally:
        sync.stop()


def test_derived_snapshot_gate_expires_when_calendar_day_changes(
    tmp_path, monkeypatch,
):
    path, user_id = _fixture_db(tmp_path, count=0)
    plan_id = db.create_plan(
        user_id, "Gate plan", "2026-09-13", 1, path=str(path),
    )
    db.add_plan_workout(
        plan_id, user_id, "2026-09-13", "Tempo", "tempo", 3600, 50,
        "{}", path=str(path),
    )
    current = [dt.datetime(2026, 9, 13, 23, 59, tzinfo=dt.timezone.utc)]

    def clock():
        return current[0].timestamp()

    monkeypatch.setattr(
        "wattracker.cloud.snapshot.utc_now",
        lambda: current[0].replace(tzinfo=None),
    )
    store = CloudCredentialStore(MemorySecrets())
    store.save_writer(_credentials(), user_id=user_id)
    calls = []

    def transport(_url, _headers, body):
        if _url.endswith("/api/v1/edits/pull"):
            return 200, b'{"edits":[]}'
        calls.append(json.loads(body))
        return 200, b'{"revision":1}'

    sync = DesktopCloudSync(str(path), store, transport=transport, clock=clock)
    db.save_cloud_sync_state(
        user_id,
        {
            "read_endpoint": "https://cloud.example",
            "sync_endpoint": "https://sync.example",
            "enabled": True,
        },
        path=str(path),
    )
    try:
        assert sync.sync_once(user_id)[0].ok
        first_day = next(
            obj for batch in calls for obj in batch["objects"]
            if obj["id"] == "calendar-day-2026-09-13"
        )
        assert first_day["data"]["workouts"][0]["missed"] is False

        current[0] += dt.timedelta(minutes=2)
        assert sync.sync_once(user_id)[0].ok
        second_day = next(
            obj for obj in calls[-1]["objects"]
            if obj["id"] == "calendar-day-2026-09-13"
        )
        assert second_day["data"]["workouts"][0]["missed"] is True
    finally:
        sync.stop()


def test_scheduler_requeues_when_state_read_fails(tmp_path, monkeypatch):
    path, user_id = _fixture_db(tmp_path, count=0)
    now = 1_000.0
    sync = DesktopCloudSync(
        str(path), CloudCredentialStore(MemorySecrets()),
        clock=lambda: now,
        periodic_interval_seconds=60,
    )
    db.save_cloud_sync_state(user_id, {"enabled": True}, path=str(path))
    original = db.get_cloud_sync_state
    calls = 0
    attempted = threading.Event()

    def flaky_state(uid, path=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise sqlite3.OperationalError("state temporarily unavailable")
        return original(uid, path=path)

    monkeypatch.setattr(db, "get_cloud_sync_state", flaky_state)
    sync.sync_once = lambda _uid: attempted.set() or []
    sync.start()
    try:
        assert attempted.wait(2)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with sync._scheduler_lock:
                if user_id in sync._scheduled:
                    break
            time.sleep(0.01)
        with sync._scheduler_lock:
            assert user_id in sync._scheduled
            assert sync._scheduled[user_id] == now + 60
        assert calls == 1
        assert sync._worker is not None and sync._worker.is_alive()
    finally:
        sync.stop()


def test_idle_scheduler_wait_is_untimed(tmp_path):
    path, _user_id = _fixture_db(tmp_path, count=0)
    entered = threading.Event()

    class RecordingCondition(threading.Condition):
        def __init__(self):
            super().__init__()
            self.timeouts = []

        def wait(self, timeout=None):
            self.timeouts.append(timeout)
            if timeout is None:
                entered.set()
            return super().wait(timeout)

    sync = DesktopCloudSync(
        str(path), CloudCredentialStore(MemorySecrets()),
    )
    sync._scheduler_lock = RecordingCondition()
    sync.start()
    try:
        assert entered.wait(2)
        assert None in sync._scheduler_lock.timeouts
    finally:
        sync.stop()


def test_scheduler_start_preserves_persisted_retry_deadline(tmp_path):
    path, user_id = _fixture_db(tmp_path, count=0)
    now = 1_000.0
    retry_at = now + 300
    db.save_cloud_sync_state(
        user_id,
        {
            "enabled": True,
            "read_endpoint": "https://read.example",
            "sync_endpoint": "https://sync.example",
            "next_retry_at": retry_at,
        },
        path=str(path),
    )
    attempted = threading.Event()
    sync = DesktopCloudSync(
        str(path), CloudCredentialStore(MemorySecrets()), clock=lambda: now,
    )
    sync.sync_once = lambda _uid: attempted.set() or []
    sync.start()
    try:
        with sync._scheduler_lock:
            assert sync._scheduled[user_id] == retry_at
        assert not attempted.wait(0.05)
    finally:
        sync.stop()


def test_scheduler_persists_backoff_after_unexpected_sync_exception(
    tmp_path, caplog,
):
    path, user_id = _fixture_db(tmp_path, count=0)
    sync = DesktopCloudSync(
        str(path), CloudCredentialStore(MemorySecrets()),
        retry_base_seconds=60,
    )
    db.save_cloud_sync_state(
        user_id, {"enabled": True}, path=str(path),
    )
    attempted = threading.Event()
    caplog.set_level(logging.DEBUG, logger="wattracker.cloud.desktop_sync")

    def fail(_user_id):
        attempted.set()
        raise RuntimeError("sensitive detail must not be persisted")

    sync.sync_once = fail
    sync.start()
    try:
        assert attempted.wait(2)
        deadline = time.monotonic() + 2
        while sync.status(user_id).retry != 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        status = sync.status(user_id)
        assert status.retry == 1
        assert status.next_retry_at is not None
        assert status.last_error == "Cloud sync encountered an unexpected error."
        assert "sensitive detail" not in status.last_error
        assert "RuntimeError" in caplog.text
        assert "sensitive detail" not in caplog.text
    finally:
        sync.stop()


def test_device_administration_stays_reachable_from_a_cold_start_with_sync_off(tmp_path):
    """The stolen-phone case: sync off, cache cold, revoke still reachable.

    ``list_devices`` and ``revoke_device`` are the two deliberate exceptions to
    the kill switch, and they only work as a pair: ``_devices_cache`` is in
    memory only, so a restart with sync off leaves nothing to revoke unless the
    listing can go out. Minting a pairing code is not recovery and stays
    gated - asserted here against the transport, not only the return value.
    """
    path, user_id = _fixture_db(tmp_path, count=1)
    credentials = _credentials()
    captured = []

    def transport(url, headers, body, method):
        captured.append((method, url, headers, body))
        if url.endswith("/api/v1/devices"):
            return 200, json.dumps({"devices": [
                {"credential_id": "b" * 64, "label": "Phone", "subscription_key": "leak"},
            ]}).encode()
        if url.endswith("/revoke"):
            return 200, b'{"revoked":true}'
        raise AssertionError(f"unexpected cloud URL while disabled: {url}")

    store = CloudCredentialStore(MemorySecrets())
    store.save_writer(credentials, user_id=user_id)
    # A freshly constructed instance is the post-restart state: the device
    # cache is empty and nothing but a live listing can refill it.
    sync = DesktopCloudSync(str(path), store, transport=transport)
    db.save_cloud_sync_state(
        user_id,
        {
            "read_endpoint": "https://cloud.example",
            "sync_endpoint": "https://sync.example",
            "enabled": False,
        },
        path=str(path),
    )
    assert not sync.status(user_id).enabled
    assert sync.status(user_id).devices == []

    assert sync.list_devices(user_id) == [
        {"credential_id": "b" * 64, "label": "Phone"},
    ]
    assert len(captured) == 1
    assert sync.status(user_id).devices == [
        {"credential_id": "b" * 64, "label": "Phone"},
    ]

    assert sync.revoke_device(user_id, "b" * 64)
    assert len(captured) == 2
    assert [(method, url) for method, url, _headers, _body in captured] == [
        ("GET", "https://cloud.example/api/v1/devices"),
        ("POST", "https://cloud.example/api/v1/devices/" + "b" * 64 + "/revoke"),
    ]
    assert sync.status(user_id).devices[0]["revoked"] is True
    for method, url, headers, body in captured:
        path_part = url.split("cloud.example", 1)[1]
        canonical = canonical_request(
            method, path_part, credentials.namespace, int(headers["X-Writer-Timestamp"]),
            headers["X-Writer-Nonce"], digest_body(body),
            headers["X-Writer-Idempotency-Key"], headers["X-Writer-Revision"],
        )
        assert sign_request(credentials.signing_key, canonical) == headers["X-Writer-Signature"]

    # Everything the kill switch exists to stop is still stopped.
    captured.clear()
    assert sync.mint_pairing_code(user_id) is None
    assert sync.sync_once(user_id) == []
    assert captured == []


def test_disabled_scheduler_round_publishes_nothing(tmp_path):
    """A wake-up while disabled must not put a byte on the wire."""
    path, user_id = _fixture_db(tmp_path, count=1)
    captured = []

    def transport(url, _headers, _body, _method=None):
        captured.append(url)
        raise AssertionError(f"outbound request while disabled: {url}")

    store = CloudCredentialStore(MemorySecrets())
    store.save_writer(_credentials(), user_id=user_id)
    sync = DesktopCloudSync(str(path), store, transport=transport)
    db.save_cloud_sync_state(
        user_id,
        {
            "read_endpoint": "https://cloud.example",
            "sync_endpoint": "https://sync.example",
            "enabled": False,
        },
        path=str(path),
    )
    sync.start()
    try:
        assert sync.request_sync(user_id)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with sync._scheduler_lock:
                drained = not sync._scheduled
            if drained:
                break
            time.sleep(0.01)
        assert drained
    finally:
        sync.stop()
    assert captured == []
    status = sync.status(user_id)
    assert not status.enabled
    assert status.retry == 0
    assert status.last_error is None
    assert status.last_success is None


@pytest.mark.parametrize("annotate", [True, False])
def test_device_capabilities_update_cache_while_publication_disabled(tmp_path, annotate):
    path, user_id = _fixture_db(tmp_path, count=0)
    credentials = _credentials()
    captured = []
    capabilities = ["annotate", "read"] if annotate else ["read"]
    def transport(url, headers, body, method):
        captured.append((url, headers, body, method))
        return 200, json.dumps({"credential_id": "b" * 64, "capabilities": capabilities}).encode()
    store = CloudCredentialStore(MemorySecrets())
    store.save_writer(credentials, user_id=user_id)
    sync = DesktopCloudSync(str(path), store, transport=transport)
    db.save_cloud_sync_state(user_id, {"read_endpoint": "https://cloud.example", "enabled": False}, path=str(path))
    sync._devices_cache[user_id] = [{"credential_id": "b" * 64, "capabilities": ["read"]}]
    assert sync.set_device_capabilities(user_id, "b" * 64, annotate)
    assert sync.status(user_id).devices[0]["capabilities"] == capabilities
    assert len(captured) == 1
    assert captured[0][0] == "https://cloud.example/api/v1/devices/" + "b" * 64 + "/capabilities"
    assert json.loads(captured[0][2]) == {"annotate": annotate}


def test_device_capability_failure_does_not_change_cached_grant(tmp_path):
    path, user_id = _fixture_db(tmp_path, count=0)
    credentials = _credentials()
    store = CloudCredentialStore(MemorySecrets())
    store.save_writer(credentials, user_id=user_id)
    sync = DesktopCloudSync(str(path), store, transport=lambda *args: (404, b'{}'))
    db.save_cloud_sync_state(user_id, {"read_endpoint": "https://cloud.example", "enabled": False}, path=str(path))
    sync._devices_cache[user_id] = [{"credential_id": "b" * 64, "capabilities": ["read", "annotate"]}]
    assert not sync.set_device_capabilities(user_id, "b" * 64, False)
    assert sync.status(user_id).devices[0]["capabilities"] == ["read", "annotate"]


def _wait_until(condition, timeout=20):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def _quit_state_sync(tmp_path, transport, *, enabled=True):
    path, user_id = _fixture_db(tmp_path, count=1)
    sync = _configured_edit_sync(path, user_id, transport, clock=time.time)
    if not enabled:
        db.save_cloud_sync_state(user_id, {"enabled": False}, path=str(path))
    return path, user_id, sync


def _accept(url, _headers, _body):
    return 200, b'{"edits": []}' if url.endswith("/edits/pull") else b"{}"


def test_quit_state_covers_pending_running_and_idle(tmp_path, caplog):
    entered, release = threading.Event(), threading.Event()

    def transport(url, headers, body):
        if url.endswith("/sync/batches"):
            entered.set()
            assert release.wait(20)
        return _accept(url, headers, body)

    path, user_id, sync = _quit_state_sync(tmp_path, transport)
    assert not sync.sync_unfinished()
    sync.start()
    try:
        assert entered.wait(20)
        assert sync.sync_unfinished()

        # A ride saved while a cycle is already uploading is queued behind it,
        # and the end of that cycle must not be mistaken for the ride's sync.
        sync.request_sync(user_id)
        with sync._scheduler_lock:
            assert sync._requested == {user_id} and sync._running == user_id
        sync._finish_cycle(user_id, failed=False)
        assert sync.sync_unfinished()

        release.set()
        _wait_until(lambda: not sync.sync_unfinished())
        assert not sync.sync_failed({user_id})
        # Only the ordinary periodic timer is left, and it does not count.
        with sync._scheduler_lock:
            assert sync._scheduled[user_id] > time.time()
    finally:
        release.set()
        with caplog.at_level(logging.WARNING):
            sync.stop()
    assert "unfinished" not in caplog.text


def test_import_hook_sync_counts_as_unfinished_until_published(tmp_path):
    from wattracker.ingest import importer

    published = []

    def transport(url, headers, body):
        if url.endswith("/sync/batches"):
            published.extend(item["id"] for item in json.loads(body)["objects"])
        return _accept(url, headers, body)

    path, user_id, sync = _quit_state_sync(tmp_path, transport)
    sync.start()
    try:
        _wait_until(lambda: published and not sync.sync_unfinished())
        activity_id = _add_stream_activity(path, user_id)
        importer.set_activity_import_hook(sync.request_sync)
        importer._notify_activity_import(user_id)
        _wait_until(lambda: not sync.sync_unfinished())
        assert f"activity-{activity_id}" in published
    finally:
        importer.set_activity_import_hook(None)
        sync.stop()


def test_quit_state_ignores_requests_while_sync_is_disabled(tmp_path):
    path, user_id, sync = _quit_state_sync(tmp_path, _accept, enabled=False)
    calls = []
    # Hold the worker inside the cycle: disabled must win even then.
    release = threading.Event()
    sync.sync_once = lambda uid: (calls.append(uid), release.wait(20))
    sync.start()
    try:
        sync.request_sync(user_id)
        assert not sync.sync_unfinished()
        _wait_until(lambda: calls)
        assert not sync.sync_unfinished()
        release.set()
        _wait_until(lambda: sync._running is None)
        assert not sync.sync_failed({user_id})
    finally:
        release.set()
        sync.stop()


def test_offline_quit_state_stops_counting_after_the_first_failure(tmp_path):
    def offline(_url, _headers, _body):
        raise OSError("offline")

    path, user_id, sync = _quit_state_sync(tmp_path, offline)
    sync.start()
    try:
        _wait_until(lambda: sync.sync_failed({user_id}))
        assert not sync.sync_unfinished()
        # An automatic retry in progress is not worth holding the window for.
        with sync._scheduler_lock:
            sync._running = user_id
        assert not sync.sync_unfinished()
        with sync._scheduler_lock:
            sync._running = None

        # A new ride is, for one attempt.
        blocked = threading.Event()
        original = sync.sync_once
        sync.sync_once = lambda uid: (blocked.wait(20), original(uid))
        sync.request_sync(user_id)
        assert sync.sync_unfinished() and not sync.sync_failed({user_id})
        blocked.set()
        _wait_until(lambda: sync.sync_failed({user_id}))
        assert not sync.sync_unfinished()
        sync.set_enabled(user_id, False)
        assert not sync.sync_failed({user_id})
    finally:
        sync.stop()


def test_quit_state_keeps_riders_failures_apart(tmp_path):
    path, first, sync = _quit_state_sync(tmp_path, _accept)
    second = db.create_user("second-rider", "not-a-password", path=str(path))
    sync.credential_store.save_writer(_credentials(), user_id=second)
    db.save_cloud_sync_state(
        second,
        {
            "read_endpoint": "https://cloud.example",
            "sync_endpoint": "https://sync.example",
            "enabled": True,
        },
        path=str(path),
    )
    _add_stream_activity(path, second, number=2)
    offline, current = {second}, []
    original = sync.sync_once
    sync.sync_once = lambda uid: (current.append(uid), original(uid))

    def transport(url, headers, body):
        if current[-1] in offline:
            raise OSError("offline")
        return _accept(url, headers, body)

    sync.transport = transport
    sync.start()
    try:
        _wait_until(lambda: sync.sync_failed({second}))
        sync.request_sync(first)
        assert sync.sync_unfinished() == {first}
        _wait_until(lambda: not sync.sync_unfinished())
        assert not sync.sync_failed({first})
        assert sync.sync_failed({first, second})

        # An earlier success must not hide this rider's own later failure.
        offline.add(first)
        _add_stream_activity(path, first)
        sync.request_sync(first)
        _wait_until(lambda: not sync.sync_unfinished())
        assert sync.sync_failed({first})
    finally:
        sync.stop()


def test_failed_edit_pull_after_publishing_is_not_reported_as_unsent(tmp_path):
    def transport(url, headers, body):
        if url.endswith("/edits/pull"):
            raise OSError("offline")
        return _accept(url, headers, body)

    path, user_id, sync = _quit_state_sync(tmp_path, transport)
    sync.start()
    try:
        _wait_until(lambda: user_id in sync._failed)
        assert db.get_cloud_sync_state(user_id, path=str(path))["next_retry_at"]
        assert not sync.sync_unfinished()
        assert not sync.sync_failed({user_id})
    finally:
        sync.stop()


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("header, attempt, delay", [
    (None, 1, 5), ("300", 1, 300), ("2", 1, 5), ("60", 6, 160),
    ("86400", 1, 3_600), ("soon", 1, 5),
])
def test_a_refused_publish_waits_as_long_as_the_server_asks(
    tmp_path, status, header, attempt, delay,
):
    def transport(url, headers, body):
        if url.endswith("/sync/batches"):
            return status, b"{}", {} if header is None else {"Retry-After": header}
        return _accept(url, headers, body)

    path, user_id = _fixture_db(tmp_path, count=1)
    sync = _configured_edit_sync(path, user_id, transport, clock=lambda: 1_000.0)
    db.save_cloud_sync_state(
        user_id, {"retry_count": attempt - 1}, path=str(path),
    )
    try:
        assert sync.sync_once(user_id)[0].status_code == status
        state = db.get_cloud_sync_state(user_id, path=str(path))
        assert state["next_retry_at"] == 1_000.0 + delay
    finally:
        sync.stop()


def test_a_503_on_the_edit_pull_defers_the_next_pull_only(tmp_path):
    pulls, answers, now = [], [(503, b"{}", {"Retry-After": "300"})], [1_000.0]

    def transport(url, headers, body):
        if url.endswith("/edits/pull"):
            pulls.append(now[0])
            if answers:
                return answers.pop()
        return _accept(url, headers, body)

    path, user_id = _fixture_db(tmp_path, count=1)
    sync = _configured_edit_sync(path, user_id, transport, clock=lambda: now[0])
    try:
        assert sync.sync_once(user_id)[0].ok
        assert sync._edit_schedule(user_id).next_due(now[0]) == 1_300.0
        # Publishing is not held back, and the cycle settles instead of being
        # due again at once for the rest of those five minutes.
        now[0] = db.get_cloud_sync_state(user_id, path=str(path))["next_retry_at"]
        assert now[0] == 1_005.0
        sync.sync_once(user_id)
        state = db.get_cloud_sync_state(user_id, path=str(path))
        assert state["next_retry_at"] is None
        # The publish above had already put the next pull at ten minutes.
        now[0] = 1_300.0
        sync.sync_once(user_id)
        now[0] = sync._edit_schedule(user_id).next_due(now[0])
        sync.sync_once(user_id)
        assert pulls == [1_000.0, 1_600.0]
    finally:
        sync.stop()


@pytest.mark.parametrize("status, header, delay", [
    (503, "300", 300), (503, "3600", 3_600), (503, "86400", 3_600),
    (429, "86400", 86_400), (429, "999999", 86_400),
])
@pytest.mark.parametrize("refused", ["/edits/pull", "/edits/ack"])
def test_only_a_429_can_defer_the_edit_pull_past_an_hour(
    tmp_path, refused, status, header, delay,
):
    edit = {
        "edit_id": "e" * 32, "activity_id": 1, "rpe": 6,
        "base_rpe": None, "created_at": 1_000.0,
    }

    def transport(url, headers, body):
        if url.endswith(refused):
            return status, b"{}", {"Retry-After": header}
        if url.endswith("/edits/pull"):
            return 200, json.dumps({"edits": [edit]}).encode()
        return 200, b"{}"

    path, user_id = _fixture_db(tmp_path, count=1)
    sync = _configured_edit_sync(path, user_id, transport, clock=lambda: 1_000.0)
    try:
        assert sync.sync_once(user_id)[0].ok
        assert sync._edit_schedule(user_id).retry_until == 1_000.0 + delay
    finally:
        sync.stop()


def test_quitting_does_not_wait_out_a_503(tmp_path):
    """A new ride still gets its own attempt at once, whatever the header said."""
    attempts = []

    def transport(url, headers, body):
        if url.endswith("/sync/batches"):
            attempts.append(url)
            return 503, b"{}", {"Retry-After": "300"}
        return _accept(url, headers, body)

    path, user_id, sync = _quit_state_sync(tmp_path, transport)
    sync.start()
    try:
        _wait_until(lambda: sync.sync_failed({user_id}))
        assert not sync.sync_unfinished()
        _wait_until(lambda: user_id in sync._scheduled)
        assert sync._scheduled[user_id] > time.time() + 200
        assert len(attempts) == 1

        sync.request_sync(user_id)
        _wait_until(lambda: len(attempts) == 2 and sync.sync_failed({user_id}))
        assert not sync.sync_unfinished()
    finally:
        sync.stop()


def test_stop_with_an_unfinished_sync_is_bounded_and_logged(tmp_path, caplog):
    entered, release = threading.Event(), threading.Event()

    def transport(url, headers, body):
        entered.set()
        release.wait(20)
        return _accept(url, headers, body)

    path, user_id, sync = _quit_state_sync(tmp_path, transport)
    sync.start()
    worker = sync._worker
    try:
        assert entered.wait(20)
        started = time.monotonic()
        with caplog.at_level(logging.WARNING):
            sync.stop()
        assert time.monotonic() - started < 10
        assert "cloud sync unfinished" in caplog.text
    finally:
        release.set()
        worker.join(20)


def test_desktop_backend_reports_the_running_servers_sync(monkeypatch):
    import sys
    import types

    from wattracker.desktop_backend import DesktopBackend

    sync = types.SimpleNamespace(
        sync_unfinished=lambda: frozenset({3}), sync_failed=lambda users: 3 in users,
    )
    server = types.SimpleNamespace(app=types.SimpleNamespace(
        state=types.SimpleNamespace(cloud_sync=sync)
    ))
    # The suite inspects the real server module at teardown, so scope this.
    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, "wattracker.server", server)
        backend = DesktopBackend()
        assert not backend.sync_unfinished()  # still starting
        backend.ready.set()
        assert backend.sync_unfinished() == {3}
        assert backend.sync_failed({3}) and not backend.sync_failed({4})
        del server.app.state.cloud_sync
        assert not backend.sync_unfinished()
        server.app.state.cloud_sync = sync
        backend.stopped.set()
        assert not backend.sync_unfinished()
