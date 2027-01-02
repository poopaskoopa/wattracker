"""The scope lease is renewed during the work, and a lost one stops it (#569).

Requests go through the real routes and the real ``AzureTenantStore``.  Under
it is a storage double with the service's own lease rules, on a fake clock that
every storage call moves forward.
"""
import json
import logging
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("azure.storage.blob")
pytest.importorskip("cryptography")

from azure.core.exceptions import (
    HttpResponseError,
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
    ServiceRequestError,
    ServiceResponseError,
)

from wattracker.cloud.limits import (
    PUBLIC_UNAVAILABLE_DETAIL,
    PUBLIC_UNAVAILABLE_RETRY_AFTER,
)
from wattracker.cloud.models import CloudObject, SyncBatch
from wattracker.cloud.security import (
    AzureTableSecurityStateBackend,
    SecurityStateUnavailable,
)
from wattracker.cloud.storage import (
    PURGE_LEASE_DEADLINE_SECONDS,
    SCOPE_LEASE_SECONDS,
    STORAGE_CALL_SECONDS,
    TABLE_CLIENT_BOUNDS,
    AzureTenantStore,
    ScopeLeaseUnavailable,
    _ScopeLease,
)

from test_cloud_storage_unavailable import _Cloud, _sdk_error

LOCK = "__lock"


def _service_error(cls, status, code):
    error = _sdk_error(cls, status)
    error.error_code = code
    return error


class _Azure:
    """One blob container, one table and the leases, as the service keeps them.

    ``on(op, name, act)`` runs ``act`` the next time that call is made, before
    it takes effect; ``act`` may raise, or move the clock to make it slow.
    """

    def __init__(self, latency=0.0):
        self.now = 0.0
        self.latency = latency
        self.blobs = {}
        self.rows = {}
        self.lease = None
        self.calls = []
        self.writes = []
        self.hooks = []
        self.on_sleep = lambda: None

    # -- time and faults ----------------------------------------------------

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        assert seconds > 0
        self.now += seconds
        self.on_sleep()

    def on(self, op, name, act, *, after=False):
        self.hooks.append((op, name, act, after))

    def call(self, op, name, effect, *, write=False):
        """Run one storage call; ``name`` is a row key or the blob's own part."""
        self.calls.append((op, name))
        if write and name != LOCK:
            self.writes.append((op, name, self.now, self.lease and dict(self.lease)))
        self._fire(op, name, after=False)
        try:
            return effect()
        finally:
            self.now += self.latency
            self._fire(op, name, after=True)

    def _fire(self, op, name, *, after):
        for hook in list(self.hooks):
            if hook[0] == op and name.startswith(hook[1]) and hook[3] is after:
                self.hooks.remove(hook)
                hook[2]()

    def count(self, op):
        return sum(call[0] == op for call in self.calls)

    # -- leases -------------------------------------------------------------

    def leased(self):
        return self.lease is not None and self.now < self.lease["until"]

    def grant(self, owner):
        self.lease = {
            "id": owner, "until": self.now + SCOPE_LEASE_SECONDS, "broken": False,
        }

    def refuse(self, code):
        raise _service_error(ResourceExistsError, 409, code)


class _Lease:
    """What ``BlobLeaseClient`` does, by the Lease Blob state table."""

    def __init__(self, azure):
        self.azure = azure
        self.id = f"lease-{id(self)}"

    def acquire(self, *, lease_duration):
        assert lease_duration == SCOPE_LEASE_SECONDS

        def effect():
            held = self.azure.lease
            if self.azure.leased():
                if held["broken"]:
                    self.azure.refuse("LeaseIsBreakingAndCannotBeAcquired")
                if held["id"] != self.id:
                    self.azure.refuse("LeaseAlreadyPresent")
            self.azure.grant(self.id)

        self.azure.call("acquire", LOCK, effect)

    def renew(self):
        def effect():
            # An expired lease can be renewed, unless somebody else has had it.
            held = self.azure.lease
            if held is None or held["id"] != self.id:
                self.azure.refuse("LeaseIdMismatchWithLeaseOperation")
            if held["broken"]:
                self.azure.refuse("LeaseIsBrokenAndCannotBeRenewed")
            self.azure.grant(self.id)

        self.azure.call("renew", LOCK, effect)

    def release(self):
        def effect():
            held = self.azure.lease
            if held is None or held["id"] != self.id:
                self.azure.refuse("LeaseIdMismatchWithLeaseOperation")
            self.azure.lease = None

        self.azure.call("release", LOCK, effect)

    def break_lease(self):
        def effect():
            if self.azure.leased():
                self.azure.lease["broken"] = True

        self.azure.call("break", LOCK, effect)


class _Blob:
    def __init__(self, azure, name):
        self.azure, self.name, self.part = azure, name, name.split("/", 1)[1]

    def upload_blob(self, payload, *, overwrite):
        def effect():
            if not overwrite and self.name in self.azure.blobs:
                self.azure.refuse("BlobAlreadyExists")
            self.azure.blobs[self.name] = bytes(payload)

        self.azure.call("upload", self.part, effect, write=True)

    def download_blob(self, **_kwargs):
        def effect():
            if self.name not in self.azure.blobs:
                raise _service_error(ResourceNotFoundError, 404, "BlobNotFound")
            return self.azure.blobs[self.name]

        payload = self.azure.call("download", self.part, effect)
        return SimpleNamespace(readall=lambda: payload)

    def delete_blob(self):
        def effect():
            if self.part == LOCK and self.azure.leased():
                raise _service_error(ResourceModifiedError, 412, "LeaseIdMissing")
            if self.azure.blobs.pop(self.name, None) is None:
                raise _service_error(ResourceNotFoundError, 404, "BlobNotFound")

        self.azure.call("delete", self.part, effect, write=True)


class _Container:
    def __init__(self, azure):
        self.azure = azure

    def get_blob_client(self, name):
        return _Blob(self.azure, name)

    def list_blobs(self, *, name_starts_with):
        names = self.azure.call("list", "", lambda: sorted(self.azure.blobs))
        return [
            SimpleNamespace(name=name)
            for name in names if name.startswith(name_starts_with)
        ]


class _Rows:
    def __init__(self, azure):
        self.azure = azure

    def get_entity(self, *, partition_key, row_key):
        def effect():
            if (partition_key, row_key) not in self.azure.rows:
                raise _service_error(ResourceNotFoundError, 404, "ResourceNotFound")
            return dict(self.azure.rows[partition_key, row_key])

        return self.azure.call("get", row_key, effect)

    def create_entity(self, entity):
        key = entity["PartitionKey"], entity["RowKey"]

        def effect():
            if key in self.azure.rows:
                self.azure.refuse("EntityAlreadyExists")
            self.azure.rows[key] = dict(entity)

        self.azure.call("create", key[1], effect, write=True)

    def upsert_entity(self, entity):
        key = entity["PartitionKey"], entity["RowKey"]
        self.azure.call(
            "upsert", key[1],
            lambda: self.azure.rows.__setitem__(key, dict(entity)), write=True,
        )

    def delete_entity(self, *, partition_key, row_key):
        # The Tables SDK swallows the 404 of a missing row.
        self.azure.call(
            "delete-row", row_key,
            lambda: self.azure.rows.pop((partition_key, row_key), None), write=True,
        )

    def query_entities(self, *, query_filter):
        # Lazy, like the SDK's ItemPaged: a fault surfaces on iteration.
        low, *high = query_filter.split("'")[1::2]
        rows = self.azure.call("query", "namespace" if high else "scope", lambda: [
            dict(row) for (partition, _key), row in self.azure.rows.items()
            if (low <= partition < high[0] if high else partition == low)
        ])
        yield from rows


def azure_store(azure):
    store = AzureTenantStore(
        SimpleNamespace(get_container_client=lambda _name: _Container(azure)),
        SimpleNamespace(get_table_client=lambda _name: _Rows(azure)),
        monotonic=azure.monotonic, sleep=azure.sleep,
    )
    store._new_lease = lambda _blob: _Lease(azure)
    return store


class Deployment(_Cloud):
    """The rider and the phone of #568's tests, over an Azure object store."""

    def __init__(self, latency=0.0):
        super().__init__()
        self.azure = _Azure(latency)
        self.store = self.state.store = azure_store(self.azure)
        self.scope = (self.writer.namespace, "scope")

    def push(self, batch_id="b1", revision=1, count=3):
        batch = _batch(batch_id, revision, count)
        body = json.dumps({
            "batch_id": batch_id, "revision": revision,
            "objects": [value.wire() for value in batch.objects],
        }).encode()
        return self.signed(
            "POST", "/api/v1/sync/batches", batch_id, body, revision=revision
        )

    def stored(self):
        """``{object id: revision}`` from the blobs, and only what a row names."""
        return {
            value.object_id: value.revision
            for value in self.store.list_objects(*self.scope, limit=101)
        }

    def scope_row(self):
        row = self.azure.rows.get((":".join(self.scope), "scope"))
        return row and (row["Revision"], row["BatchId"])


def _batch(batch_id, revision, count=3):
    return SyncBatch(batch_id, revision, tuple(
        CloudObject(f"activity-{number}", "activity", revision, {"by": batch_id})
        for number in range(1, count + 1)
    ))


def _whole(revision, count=3):
    return {f"activity-{number}": revision for number in range(1, count + 1)}


@pytest.fixture()
def cloud():
    deployment = Deployment()
    with deployment.client:
        yield deployment


def _raise(error):
    def act():
        raise error
    return act


def assert_unavailable(response, retry_after=PUBLIC_UNAVAILABLE_RETRY_AFTER):
    assert response.status_code == 503, response.text
    assert response.json() == {"detail": PUBLIC_UNAVAILABLE_DETAIL}
    assert response.headers["retry-after"] == str(retry_after)


def _assert_every_write_was_covered(azure):
    """Each one started with the whole time for a call left on the lease."""
    for op, name, started, lease in azure.writes:
        if "wipe-probe" in name:
            continue
        assert lease is not None, (op, name)
        assert started + STORAGE_CALL_SECONDS <= lease["until"], (op, name)


# ---------------------------------------------------------------------------
# Renewal
# ---------------------------------------------------------------------------


def test_a_batch_longer_than_its_lease_renews_it(cloud):
    cloud.azure.latency = 1.0
    response = cloud.push(count=60)
    assert response.status_code == 200, response.text
    assert cloud.azure.now > 2 * SCOPE_LEASE_SECONDS
    assert cloud.azure.count("renew") >= 2
    _assert_every_write_was_covered(cloud.azure)
    assert cloud.stored() == _whole(1, 60)
    assert cloud.azure.lease is None


def test_a_short_batch_does_not_pay_for_renewals(cloud):
    assert cloud.push().status_code == 200
    assert cloud.azure.count("renew") == 0


def test_a_second_writer_stays_out_past_the_first_sixty_seconds(cloud):
    azure = cloud.azure
    azure.latency = 1.0
    refused = []

    def second_writer():
        assert azure.now > SCOPE_LEASE_SECONDS
        with pytest.raises(ScopeLeaseUnavailable) as caught:
            cloud.store.apply(*cloud.scope, _batch("b2", 2))
        refused.append(caught.value.__cause__.error_code)

    azure.on("upsert", "object:activity-40", second_writer)
    assert cloud.push(count=50).status_code == 200
    assert refused == ["LeaseAlreadyPresent"]
    assert cloud.scope_row() == (1, "b1")
    assert cloud.stored() == _whole(1, 50)


def test_a_call_that_outran_the_lease_is_fine_if_nobody_took_it(cloud):
    azure = cloud.azure
    azure.on("upload", "object:activity-2", lambda: azure.sleep(70))
    assert cloud.push().status_code == 200
    assert azure.count("renew") == 1
    assert cloud.stored() == _whole(1)


# ---------------------------------------------------------------------------
# A lease that is held, or lost
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("broken", [False, True])
def test_a_held_lease_is_a_retryable_503(cloud, broken):
    azure = cloud.azure
    azure.grant("a writer that crashed")
    azure.lease["broken"] = broken
    assert_unavailable(cloud.push(), retry_after=SCOPE_LEASE_SECONDS)
    assert azure.writes == []
    # Nobody releases it, so waiting as long as the header says must be enough.
    azure.now += SCOPE_LEASE_SECONDS
    assert cloud.push().status_code == 200
    assert cloud.stored() == _whole(1)


def test_a_failed_renewal_stops_the_batch_and_the_resend_finishes_it(cloud, caplog):
    azure = cloud.azure
    azure.latency = 1.0
    azure.on("renew", LOCK, _raise(ServiceRequestError("secret-account.example")))
    with caplog.at_level(logging.WARNING, logger="wattracker.cloud"):
        assert_unavailable(cloud.push(count=50), retry_after=SCOPE_LEASE_SECONDS)
    assert "ServiceRequestError" in caplog.text
    assert "secret-account" not in caplog.text
    after = azure.calls[azure.calls.index(("renew", LOCK)) + 1:]
    assert after == [("release", LOCK)]
    assert 0 < len(cloud.stored()) < 50
    assert cloud.scope_row() is None
    first = len([call for call in azure.calls if call[0] == "upload"])

    response = cloud.push(count=50)
    assert response.status_code == 200
    assert response.json() == {"accepted": 50, "revision": 1, "replayed": False}
    assert cloud.stored() == _whole(1, 50)
    assert cloud.scope_row() == (1, "b1")
    # It resumed: only an upload whose row was missing is made twice.
    uploads = [call for call in azure.calls if call[0] == "upload"][first:]
    assert len(uploads) < 50


@pytest.mark.parametrize("op, row", [
    ("get", "batch:b1"),                 # next: the batch marker
    ("get", "object:activity-2"),        # next: a blob
    ("upload", "object:activity-2"),     # next: its row
    ("upsert", "object:activity-3"),     # next: the scope's revision
    ("upsert", "scope"),                 # next: the batch's commit mark
])
def test_a_writer_that_lost_its_lease_never_writes_again(cloud, op, row):
    """Another writer got in during a call that outlasted the lease."""
    azure = cloud.azure

    def overtaken():
        azure.now += SCOPE_LEASE_SECONDS + 1
        cloud.store.apply(*cloud.scope, _batch("b2", 2))

    azure.on(op, row, overtaken, after=True)
    assert_unavailable(cloud.push(), retry_after=SCOPE_LEASE_SECONDS)
    assert cloud.scope_row() == (2, "b2")
    assert cloud.stored() == _whole(2)
    assert azure.lease is None

    # The overtaken batch is refused as stale rather than undoing the newer one.
    assert cloud.push().status_code == 409
    assert cloud.stored() == _whole(2)


def test_a_renewal_that_took_too_long_does_not_start_a_write(cloud):
    azure = cloud.azure
    azure.on("get", "object:activity-2", lambda: azure.sleep(20))
    azure.on("renew", LOCK, lambda: azure.sleep(20))
    assert_unavailable(cloud.push(), retry_after=SCOPE_LEASE_SECONDS)
    assert azure.calls[-2:] == [("renew", LOCK), ("release", LOCK)]


# ---------------------------------------------------------------------------
# Letting go
# ---------------------------------------------------------------------------


def test_a_release_that_failed_after_the_commit_is_still_a_success(cloud, caplog):
    azure = cloud.azure
    azure.on("release", LOCK, _raise(ServiceResponseError("secret-account.example")))
    with caplog.at_level(logging.WARNING, logger="wattracker.cloud.storage"):
        response = cloud.push()
    assert response.status_code == 200
    assert response.json()["replayed"] is False
    assert "scope lease not released" in caplog.text
    assert "ServiceResponseError" in caplog.text
    assert "secret-account" not in caplog.text
    assert cloud.scope[0] not in caplog.text
    azure.now += SCOPE_LEASE_SECONDS
    assert cloud.push().json() == {"accepted": 3, "revision": 1, "replayed": True}


def test_a_failed_release_does_not_hide_why_the_batch_was_refused(cloud):
    assert cloud.push(revision=5).status_code == 200
    cloud.azure.on("release", LOCK, _raise(ServiceResponseError("lost")))
    response = cloud.push("old", revision=4)
    assert (response.status_code, response.json()) == (409, {"detail": "stale revision"})


# ---------------------------------------------------------------------------
# The purge, which the rider cannot ask for twice
# ---------------------------------------------------------------------------


def _assert_wiped(cloud, response):
    assert response.status_code == 200, response.text
    assert cloud.azure.blobs == {}
    assert cloud.azure.rows == {}
    assert cloud.table.count("writer") == 0


def test_a_long_wipe_renews_its_lease(cloud):
    assert cloud.push(count=50).status_code == 200
    partition = ":".join(cloud.scope)
    for number in range(40):
        key = partition, f"batch:{number}"
        cloud.azure.rows[key] = {"PartitionKey": partition, "RowKey": key[1]}
        # A blob whose row was never written.
        cloud.azure.blobs[f"{partition}/object:orphan-{number}.json"] = b"{}"
    cloud.azure.writes.clear()
    cloud.azure.latency = 1.0
    _assert_wiped(cloud, cloud.wipe())
    assert cloud.azure.count("renew") >= 2
    _assert_every_write_was_covered(cloud.azure)


def test_a_wipe_that_loses_its_lease_picks_up_where_it_was(cloud):
    assert cloud.push(count=50).status_code == 200
    cloud.azure.latency = 1.0
    cloud.azure.on("renew", LOCK, _raise(ServiceRequestError("down")))
    _assert_wiped(cloud, cloud.wipe())
    assert cloud.azure.hooks == [], "the lease was never lost"


def test_an_interrupted_purge_counts_everything_once(cloud):
    assert cloud.push(count=50).status_code == 200
    partition = ":".join(cloud.scope)
    cloud.azure.rows[partition, "object:bad id"] = {
        "PartitionKey": partition, "RowKey": "object:bad id",
    }
    cloud.azure.latency = 1.0
    cloud.azure.on("renew", LOCK, _raise(ServiceRequestError("down")))
    purge = cloud.store.purge_scope(*cloud.scope)
    assert cloud.azure.hooks == [], "the lease was never lost"
    assert (purge.objects, purge.blobs, purge.orphans) == (50, 50, 0)
    assert (purge.markers, purge.skipped) == (2, 1)


def test_a_sync_that_keeps_renewing_cannot_keep_a_wipe_out(cloud):
    """It stops at its next renewal, and only then does the purge begin."""
    assert cloud.push().status_code == 200
    azure = cloud.azure
    sync = _ScopeLease(_Lease(azure), azure.monotonic)
    stopped_at = []

    def start_sync():
        sync.acquire(stop_holder=False)
        azure.on_sleep = keep_writing

    def keep_writing():
        if stopped_at:
            return
        try:
            sync.hold()
        except ScopeLeaseUnavailable:
            stopped_at.append(azure.now)

    # After the wipe proved it can have the lease, and deleted the credentials.
    azure.on("release", LOCK, lambda: azure.on("upload", LOCK, start_sync))
    _assert_wiped(cloud, cloud.wipe())
    assert stopped_at
    began = next(w[2] for w in azure.writes if w[0] == "delete" and "object" in w[1])
    assert stopped_at[0] < began <= PURGE_LEASE_DEADLINE_SECONDS


def test_a_sync_that_slips_in_as_the_purge_ends_is_purged_too(cloud):
    assert cloud.push().status_code == 200
    azure = cloud.azure
    late = _Lease(azure)

    def slip_in():
        cloud.store.apply(*cloud.scope, _batch("late", 9))
        late.acquire(lease_duration=SCOPE_LEASE_SECONDS)

    azure.on("delete", LOCK, slip_in)
    purge = cloud.store.purge_scope(*cloud.scope)
    assert purge.objects == 6
    assert azure.blobs == {} and azure.rows == {}


def test_a_wipe_that_gives_up_is_logged_for_the_operator(cloud, caplog):
    """The credentials are gone by then, so nobody else can finish it."""
    assert cloud.push().status_code == 200
    azure = cloud.azure

    def hold_for_ever():
        azure.grant("somebody")
        azure.on_sleep = lambda: azure.grant("somebody")

    azure.on("release", LOCK, lambda: azure.on("upload", LOCK, hold_for_ever))
    with caplog.at_level(logging.ERROR, logger="wattracker.cloud.api"):
        response = cloud.wipe()
    assert response.status_code == 503
    assert response.json() == {"detail": "cloud wipe unavailable"}
    assert "retry-after" not in response.headers
    assert "wipe stopped part-way: ResourceExistsError status=409" in caplog.text
    assert cloud.scope[0] not in caplog.text
    assert azure.now == pytest.approx(PURGE_LEASE_DEADLINE_SECONDS)
    assert len(azure.blobs) == 4


# ---------------------------------------------------------------------------
# The timeouts and retries behind STORAGE_CALL_SECONDS, in the real SDKs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("failure", ["request", "response", "http-503", "told-to-wait"])
@pytest.mark.parametrize("call", ["upload", "renew", "delete", "upsert", "create", "recheck"])
def test_sdk_timeouts_and_retries_add_up_to_less_than_one_call_may_take(
    monkeypatch, call, failure,
):
    """The configured limits only: a slow token or a dripping reply adds to them."""
    import requests
    from azure.core.pipeline.transport import RequestsTransport
    from azure.core.pipeline.transport._requests_basic import (
        RequestsTransportResponse,
    )
    from azure.storage.blob import BlobLeaseClient

    clock = SimpleNamespace(now=1_800_000_000.0)
    ends = []

    def send(self, request, **kwargs):
        config = self.connection_config
        clock.now += kwargs.get("connection_timeout") or config.timeout
        clock.now += kwargs.get("read_timeout") or config.read_timeout
        ends.append(clock.now)
        if failure == "request":
            raise ServiceRequestError("down")
        if failure == "response":
            raise ServiceResponseError("down")
        response = requests.Response()
        response.status_code = 503
        response._content = b""
        if failure == "told-to-wait":
            response.headers["Retry-After"] = "100"
        return RequestsTransportResponse(request, response)

    monkeypatch.setattr(RequestsTransport, "open", lambda self: None)
    monkeypatch.setattr(RequestsTransport, "send", send)
    monkeypatch.setattr(
        "azure.identity.ManagedIdentityCredential",
        lambda *, client_id: SimpleNamespace(
            get_token=lambda *scopes, **kwargs: SimpleNamespace(
                token="token", expires_on=int(clock.now) + 86_400,
            ),
        ),
    )
    store = AzureTenantStore.from_managed_identity("account", client_id="identity")
    monkeypatch.setattr(time, "time", lambda: clock.now)
    monkeypatch.setattr(
        time, "sleep", lambda seconds: setattr(clock, "now", clock.now + seconds)
    )
    credentials = AzureTableSecurityStateBackend.from_managed_identity(
        "account", client_id="identity", client_options=TABLE_CLIENT_BOUNDS
    )
    blob = store._container.get_blob_client("name")
    row = {"PartitionKey": "p", "RowKey": "r"}
    started = clock.now
    with pytest.raises((
        ServiceRequestError, ServiceResponseError, HttpResponseError,
        SecurityStateUnavailable,
    )):
        {
            "upload": lambda: blob.upload_blob(b"x", overwrite=True),
            "renew": lambda: BlobLeaseClient(blob).renew(),
            "delete": blob.delete_blob,
            "upsert": lambda: store._table.upsert_entity(row),
            "create": lambda: store._table.create_entity(row),
            "recheck": lambda: credentials.read("writer", "a" * 64),
        }[call]()
    assert ends and ends[-1] - started <= STORAGE_CALL_SECONDS
