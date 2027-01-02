"""A credential is looked up again at the write, not only when a request starts.

Two replicas share one credential table and one object store.  A request on one
is paused after it authenticated, while the other removes or changes the
credential.
"""
import copy
import json
import threading
from dataclasses import replace

import pytest

pytest.importorskip("azure.storage.blob")
pytest.importorskip("cryptography")

from azure.core.exceptions import ServiceRequestError
from fastapi.testclient import TestClient

from wattracker.cloud.api import CloudState, create_cloud_app
from wattracker.cloud.edits import EDIT_QUEUE_KIND, edit_queue_key
from wattracker.cloud.security import (
    AzureTableSecurityStateBackend,
    CredentialRegistry,
    _writer_value,
)
from wattracker.cloud.storage import (
    SCOPE_LEASE_SECONDS,
    STORAGE_CALL_SECONDS,
    MemoryTenantStore,
)

from test_cloud_device_revocation import _device, _rider
from test_cloud_scope_lease import (
    LOCK, Deployment, _batch, _raise, _whole, assert_unavailable,
)
from test_cloud_storage_unavailable import SECRET, _DurableMemory


@pytest.fixture()
def cloud():
    deployment = Deployment()
    # Same storage, but its own registries, caches and locks.
    state = CloudState.create(
        deployment.config, security_backend=deployment.backend,
        kill_backend=_DurableMemory(), store=deployment.store,
    )
    other = copy.copy(deployment)
    other.state = state
    other.client = TestClient(create_cloud_app(deployment.config, state=state))
    deployment.other = other
    with deployment.client, other.client:
        yield deployment


def _partition(cloud):
    return ":".join(cloud.scope)


def _rows(cloud):
    return [key for key in cloud.azure.rows if key[0] == _partition(cloud)]


def _blobs(cloud):
    """What is stored for the scope, other than its empty lock blob."""
    prefix = f"{_partition(cloud)}/"
    return [
        name for name, payload in cloud.azure.blobs.items()
        if name.startswith(prefix) and (name != prefix + LOCK or payload)
    ]


def _assert_refused(cloud, response):
    """Exactly what a writer gets that was already gone when it asked."""
    known = cloud.push("later", revision=99)
    assert response.status_code == 401, response.text
    assert (response.status_code, response.content) == (
        known.status_code, known.content
    )
    assert dict(response.headers) == dict(known.headers)


class _Paused:
    """A batch on its own thread, stopped at one point until ``finish``."""

    def __init__(self, cloud, where, **batch):
        self.reached, self.resume = threading.Event(), threading.Event()
        self.response = None
        if where == "authenticated":
            accept = cloud.state.nonces.accept

            def accepted(*args, **kwargs):
                cloud.state.nonces.accept = accept
                outcome = accept(*args, **kwargs)
                self.wait()
                return outcome

            cloud.state.nonces.accept = accepted
        else:
            cloud.azure.on("upload", LOCK, self.wait)

        def push():
            self.response = cloud.push(**batch)

        self.thread = threading.Thread(target=push, daemon=True)
        self.thread.start()
        assert self.reached.wait(30)

    def wait(self):
        self.reached.set()
        assert self.resume.wait(30)

    def finish(self):
        self.resume.set()
        self.thread.join(30)
        assert not self.thread.is_alive()
        return self.response


# ---------------------------------------------------------------------------
# A batch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("where", ["authenticated", "before the lease"])
@pytest.mark.parametrize("until", ["lease released", "wipe answered"])
def test_a_batch_checks_its_writer_again(cloud, where, until):
    stranger = copy.copy(cloud)
    stranger.writer = _rider(cloud, seed=b"b")
    stranger.scope = (stranger.writer.namespace, "scope")
    assert cloud.push().status_code == 200
    batch = _Paused(cloud, where, batch_id="late", revision=2, count=5)

    if until == "lease released":
        # The purge is done and has let go of the lease; the lock blob is next.
        cloud.azure.on("delete", LOCK, batch.finish)
        assert cloud.other.wipe().status_code == 200
        assert batch.response is not None
    else:
        assert cloud.other.wipe().status_code == 200
        batch.finish()

    assert _rows(cloud) == []
    assert _blobs(cloud) == []
    _assert_refused(cloud, batch.response)
    assert cloud.azure.lease is None

    # Another rider is not held up, and neither is this one after enrolling.
    assert stranger.push().status_code == 200
    assert stranger.stored() == _whole(1)
    cloud.writer = cloud.state.credentials.register_credential(
        replace(cloud.writer, credential_id="c" * 64)
    )
    response = cloud.push()
    assert response.json() == {"accepted": 3, "revision": 1, "replayed": False}
    assert cloud.stored() == _whole(1)


def test_a_batch_refused_early_touches_no_storage(cloud):
    batch = _Paused(cloud, "authenticated")
    counters = cloud.table.count("quota-counter")
    assert cloud.other.wipe().status_code == 200
    calls = len(cloud.azure.calls)
    _assert_refused(cloud, batch.finish())
    assert len(cloud.azure.calls) == calls
    assert cloud.azure.blobs == {}
    assert cloud.table.count("quota-counter") == counters


def _change(cloud, **fields):
    key = CredentialRegistry._credential_digest(cloud.writer.credential_id).hex()
    cloud.backend.write("writer", key, {**_writer_value(cloud.writer), **fields})


@pytest.mark.parametrize("fields", [
    {"revoked": True, "active": False},
    {"active": False},
    {"capabilities": ["read"]},
    {"local_user_scope": "elsewhere"},
    {"namespace": "d" * 64},
], ids=lambda fields: next(iter(fields)))
@pytest.mark.parametrize("where", ["authenticated", "before the lease"])
def test_a_writer_changed_during_the_request_is_refused(cloud, where, fields):
    batch = _Paused(cloud, where)
    _change(cloud, **fields)
    response = batch.finish()
    assert response.status_code == 401
    assert response.json() == {"detail": "writer authorization required"}
    assert _rows(cloud) == [] and _blobs(cloud) == []
    assert cloud.azure.lease is None


def test_a_committed_batch_is_not_replayed_to_a_revoked_writer(cloud):
    assert cloud.push().status_code == 200
    batch = _Paused(cloud, "before the lease")
    _change(cloud, revoked=True, active=False)
    _assert_refused(cloud, batch.finish())


@pytest.mark.parametrize("where", ["authenticated", "before the lease"])
def test_a_failed_lookup_is_retryable_and_writes_nothing(cloud, where):
    batch = _Paused(cloud, where)
    cloud.table.fail("get", "writer", ServiceRequestError("down"))
    assert_unavailable(batch.finish())
    assert cloud.table.hits == 1
    assert _rows(cloud) == [] and _blobs(cloud) == []
    assert cloud.azure.lease is None
    cloud.table.fault = None
    assert cloud.push().status_code == 200


def test_an_unexpected_lookup_error_is_retryable_too(cloud, monkeypatch):
    batch = _Paused(cloud, "before the lease")
    monkeypatch.setattr(
        cloud.state.credentials, "resolve_writer",
        lambda *_args: _raise(ValueError("unreadable"))(),
    )
    assert_unavailable(batch.finish())
    assert _rows(cloud) == [] and _blobs(cloud) == []


class _SlowLookups(AzureTableSecurityStateBackend):
    """The credential table, with ``act`` run during a lookup under the lease."""

    def __init__(self, cloud, act):
        super().__init__(cloud.table)
        self.azure, self.act, self.left = cloud.azure, act, []

    def read(self, kind, key):
        value = super().read(kind, key)
        if self.azure.leased():
            self.left.append(self.azure.lease["until"] - self.azure.now)
            self.act()
        return value


def _slow_lookups(cloud, act):
    lookups = _SlowLookups(cloud, act)
    cloud.state.recheck_credentials = CredentialRegistry(SECRET, backend=lookups)
    return lookups


def test_the_lease_is_renewed_around_a_slow_lookup(cloud):
    azure = cloud.azure
    lookups = _slow_lookups(cloud, lambda: azure.sleep(STORAGE_CALL_SECONDS))
    azure.on("acquire", LOCK, lambda: azure.sleep(20), after=True)
    assert cloud.push().status_code == 200
    assert len(lookups.left) == 1
    assert lookups.left[0] >= STORAGE_CALL_SECONDS
    assert azure.count("renew") == 2
    for op, name, started, lease in azure.writes:
        assert started + STORAGE_CALL_SECONDS <= lease["until"], (op, name)


def test_a_lookup_that_outlasted_the_lease_starts_no_write(cloud):
    azure = cloud.azure

    def overtaken():
        azure.now += SCOPE_LEASE_SECONDS + 1
        azure.grant("another writer")

    _slow_lookups(cloud, overtaken)
    assert_unavailable(cloud.push(), retry_after=SCOPE_LEASE_SECONDS)
    assert azure.writes == []


def test_a_batch_costs_two_more_lookups(cloud, monkeypatch):
    get, kinds = cloud.table.get_entity, []
    monkeypatch.setattr(cloud.table, "get_entity", lambda **key: (
        kinds.append(key["row_key"].split(":")[0]), get(**key)
    )[1])
    assert cloud.push(count=50).status_code == 200
    assert kinds.count("writer") == 3
    assert cloud.azure.count("renew") == 0


def test_the_memory_store_asks_before_it_writes():
    store = MemoryTenantStore()
    with pytest.raises(PermissionError):
        store.apply("n", "s", _batch("b1", 1), recheck=_raise(PermissionError()))
    assert store.list_objects("n", "s") == []
    assert store.revision("n", "s") == 0


# ---------------------------------------------------------------------------
# Edits and credentials
# ---------------------------------------------------------------------------


def _meanwhile(cloud, monkeypatch, op, kind, act):
    """Run ``act`` once, just before this replica's next ``op`` on ``kind``."""
    backend = copy.copy(cloud.backend)
    original, pending = getattr(backend, op), [act]

    def call(row_kind, *args, **kwargs):
        if row_kind == kind and pending:
            pending.pop()()
        return original(row_kind, *args, **kwargs)

    setattr(backend, op, call)
    for registry in (cloud.state.credentials, cloud.state.pairings):
        monkeypatch.setattr(registry, "_backend", backend)
    return pending


def _wiped(cloud):
    def act():
        assert cloud.other.wipe().status_code == 200
    return act


def _queue(cloud):
    return cloud.backend.read(
        EDIT_QUEUE_KIND, edit_queue_key(cloud.writer.namespace, "scope")
    )


@pytest.fixture()
def rides(cloud):
    assert cloud.push().status_code == 200
    assert cloud.annotate().status_code == 200
    return cloud


REFUSED = {"detail": "writer authorization required"}


def test_an_edit_checks_its_device_again(rides, monkeypatch):
    pending = _meanwhile(rides, monkeypatch, "update", EDIT_QUEUE_KIND, _wiped(rides))
    response = rides.edit()
    assert not pending
    assert (response.status_code, response.json()) == (401, REFUSED)
    assert rides.table.count(EDIT_QUEUE_KIND) == 0
    known = rides.edit()
    assert (known.status_code, known.content) == (401, response.content)


def test_a_queue_removed_during_an_update_is_not_written_back(rides):
    """Between the read and the conditional write of one compare-and-set."""
    assert rides.edit().status_code == 202
    update = rides.table.update_entity

    def update_entity(entity, **kwargs):
        if entity["RowKey"].startswith(EDIT_QUEUE_KIND):
            rides.table.update_entity = update
            _wiped(rides)()
        return update(entity, **kwargs)

    rides.table.update_entity = update_entity
    assert_unavailable(rides.edit())
    assert rides.table.count(EDIT_QUEUE_KIND) == 0
    assert rides.edit().status_code == 401


def test_a_revoked_devices_edit_is_refused_and_the_queue_is_kept(rides, monkeypatch):
    first = copy.copy(rides)
    first.phone, first.phone_key = _device(rides, rides.writer)
    assert first.annotate().status_code == 200
    assert first.edit().status_code == 202

    _meanwhile(
        rides, monkeypatch, "update", EDIT_QUEUE_KIND,
        lambda: rides.other.state.credentials.revoke_device(rides.phone.credential_id),
    )
    edit_id = "b" * 32
    response = rides.signed("POST", "/api/v1/edits", edit_id, json.dumps({
        "edit_id": edit_id, "activity_id": 2, "rpe": 5, "base_rpe": 4,
    }).encode(), phone=True)
    assert (response.status_code, response.json()) == (401, REFUSED)
    pulled = rides.signed("POST", "/api/v1/edits/pull", "edit-pull")
    assert [edit["edit_id"] for edit in pulled.json()["edits"]] == ["a" * 32]


def test_an_unreadable_device_is_not_a_removed_one(rides, monkeypatch):
    def damage():
        key = CredentialRegistry._credential_digest(rides.phone.credential_id).hex()
        rides.backend.write("device", key, {"namespace": 1})

    _meanwhile(rides, monkeypatch, "update", EDIT_QUEUE_KIND, damage)
    assert rides.edit().status_code == 401
    assert _queue(rides) is not None


def test_an_edit_whose_second_lookup_failed_can_be_sent_again(rides, monkeypatch):
    _meanwhile(
        rides, monkeypatch, "update", EDIT_QUEUE_KIND,
        lambda: rides.table.fail("get", "device", ServiceRequestError("down")),
    )
    assert_unavailable(rides.edit())
    rides.table.fault = None
    assert rides.edit().json()["status"] == "pending"
    assert [item["edit_id"] for item in _queue(rides)["pending"]] == ["a" * 32]


@pytest.mark.parametrize("path, idem, body, answer", [
    ("pull", "edit-pull", b"", {"edits": []}),
    ("ack", "edit-ack", json.dumps({
        "results": [{"edit_id": "a" * 32, "status": "applied"}],
    }).encode(), {"acked": 0}),
])
def test_only_a_submit_creates_a_queue(rides, monkeypatch, path, idem, body, answer):
    assert rides.edit().status_code == 202
    _meanwhile(rides, monkeypatch, "update", EDIT_QUEUE_KIND, _wiped(rides))
    response = rides.signed("POST", f"/api/v1/edits/{path}", idem, body)
    assert (response.status_code, response.json()) == (200, answer)
    assert rides.table.count(EDIT_QUEUE_KIND) == 0


def test_a_second_pull_update_does_not_create_a_queue_either(rides, monkeypatch):
    assert rides.edit().status_code == 202
    resolve, calls = rides.state.credentials.resolve_device, []

    def resolve_device(credential_id):
        calls.append(credential_id)
        if len(calls) == 2:
            _wiped(rides)()
        return resolve(credential_id)

    monkeypatch.setattr(rides.state.credentials, "resolve_device", resolve_device)
    response = rides.signed("POST", "/api/v1/edits/pull", "edit-pull")
    assert (response.status_code, response.json()) == (200, {"edits": []})
    assert rides.table.count(EDIT_QUEUE_KIND) == 0


def test_dropping_a_revoked_devices_edits_does_not_create_a_queue(rides, monkeypatch):
    assert rides.edit().status_code == 202
    _meanwhile(rides, monkeypatch, "update", EDIT_QUEUE_KIND, _wiped(rides))
    assert rides.revoke().status_code == 200
    assert rides.table.count(EDIT_QUEUE_KIND) == 0


@pytest.mark.parametrize("call, kind", [
    ("revoke", "device"), ("admin_revoke", "device"), ("admin_revoke", "writer"),
])
def test_a_revocation_never_creates_a_credential_row(cloud, monkeypatch, call, kind):
    pending = _meanwhile(cloud, monkeypatch, "update", kind, _wiped(cloud))
    response = getattr(cloud, call)()
    assert not pending
    assert response.status_code == 404
    assert cloud.table.count("writer") == cloud.table.count("device") == 0


@pytest.mark.parametrize("call", ["revoke_writer", "revoke_device", "set_writer_subject"])
def test_a_rewrite_of_a_removed_row_reports_failure(cloud, monkeypatch, call):
    registry = cloud.state.credentials
    kind = "device" if call == "revoke_device" else "writer"
    _meanwhile(cloud, monkeypatch, "update", kind, _wiped(cloud))
    target = (cloud.phone if kind == "device" else cloud.writer).credential_id
    extra = ("subject",) if call == "set_writer_subject" else ()
    assert getattr(registry, call)(target, *extra) is False
    assert cloud.table.count("writer") == cloud.table.count("device") == 0


def test_pairing_checks_the_writer_again(cloud, monkeypatch):
    cloud.code = cloud.mint().json()["pairing_code"]
    pending = _meanwhile(cloud, monkeypatch, "create", "device", _wiped(cloud))
    response = cloud.pair()
    assert not pending
    assert response.status_code == 404
    assert cloud.table.count("device") == 0
    assert len(cloud.state.credentials._devices) == 1, "only the first phone"
