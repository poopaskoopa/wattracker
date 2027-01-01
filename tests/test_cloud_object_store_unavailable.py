"""An object store outage is a retryable 503 on every route (#627).

Never a 404, an empty list or a success, and a batch whose outcome was unknown
can be sent again.  The routes run over the real ``AzureTenantStore``; the
double under it is ``test_cloud_scope_lease``'s.
"""
import logging
import subprocess
import sys

import pytest

pytest.importorskip("azure.storage.blob")
pytest.importorskip("cryptography")

from azure.core.exceptions import (
    AzureError,
    HttpResponseError,
    ResourceExistsError,
    ResourceNotFoundError,
    ServiceRequestError,
    ServiceResponseError,
)
from azure.identity import CredentialUnavailableError

from wattracker.cloud.storage import (
    PURGE_LEASE_DEADLINE_SECONDS,
    SCOPE_LEASE_SECONDS,
    TenantStoreUnavailable,
)

from test_cloud_device_revocation import _reader_headers
from test_cloud_scope_lease import (
    LOCK,
    Deployment,
    _assert_wiped,
    _raise,
    _service_error,
    _whole,
    assert_unavailable,
)
from test_cloud_storage_unavailable import _sdk_error


class _Cloud(Deployment):
    def read(self, path):
        return self.client.get(
            f"/api/v1/context{path}", headers=_reader_headers(self.token)
        )

    def context(self):
        return self.read("")

    def activities(self):
        return self.read("/activities")

    def delta(self):
        return self.read("/activities?since=0")

    def dashboard(self):
        return self.read("/dashboard")

    def profile(self):
        return self.read("/profile")

    def detail(self):
        return self.read("/activities/activity-1")

    def status(self):
        return self.signed("GET", "/api/v1/sync/status", "status")

    def sync(self):
        return self.push("b2", revision=2)


@pytest.fixture()
def cloud():
    deployment = _Cloud()
    with deployment.client:
        deployment.token = deployment.refresh().json()["reader_context"]
        assert deployment.annotate().status_code == 200
        assert deployment.push("b1", revision=1).status_code == 200
        yield deployment


# Every storage call of every store method, by the route that makes it.
READS = [
    ("context", "get", "scope"),
    ("activities", "get", "scope"),
    ("activities", "query", ""),
    ("activities", "get", "object:"),
    ("activities", "download", "object:"),
    ("delta", "query", ""),
    ("dashboard", "query", ""),
    ("profile", "query", ""),
    ("detail", "get", "object:"),
    ("detail", "download", "object:"),
    ("edit", "get", "object:"),
    ("edit", "download", "object:"),
    ("status", "get", "scope"),
    ("sync", "query", "scope"),
    ("sync", "query", "namespace"),
    ("sync", "acquire", LOCK),
    ("sync", "get", "batch:"),
    ("sync", "get", "scope"),
    ("sync", "get", "object:"),
]
WRITES = [
    ("sync", "upload", LOCK),
    ("sync", "create", "batch:"),
    ("sync", "upload", "object:activity-2"),
    ("sync", "upsert", "object:activity-2"),
    ("sync", "upsert", "scope"),
    ("sync", "upsert", "batch:"),
]
LOST = ServiceResponseError("connection reset")


def _missing_store(op):
    code = (
        "ContainerNotFound" if op in ("download", "upload", "acquire")
        else "TableNotFound"
    )
    return _service_error(ResourceNotFoundError, 404, code)


@pytest.mark.parametrize("call", sorted({call for call, _op, _name in READS}))
def test_every_faulted_call_succeeds_while_storage_is_healthy(cloud, call):
    assert getattr(cloud, call)().status_code in (200, 202)


@pytest.mark.parametrize("error", [
    ServiceRequestError("no route to storage"), LOST,
    _sdk_error(HttpResponseError, 503), _sdk_error(HttpResponseError, 403), None,
], ids=["request", "response", "http-503", "http-403", "store-missing"])
@pytest.mark.parametrize("call, op, name", READS + WRITES)
def test_a_storage_outage_is_503_with_retry_after(cloud, call, op, name, error):
    cloud.azure.on(op, name, _raise(error or _missing_store(op)))
    response = getattr(cloud, call)()
    assert cloud.azure.hooks == [], "the fault was never reached"
    assert_unavailable(response)
    # And once it is over, the same request simply works.
    assert getattr(cloud, call)().status_code in (200, 202)


@pytest.mark.parametrize("call, op, name", WRITES)
def test_a_batch_whose_outcome_was_unknown_can_be_sent_again(cloud, call, op, name):
    """The write committed and only its answer was lost."""
    cloud.azure.on(op, name, _raise(LOST), after=True)
    assert_unavailable(cloud.sync())
    assert cloud.azure.hooks == []
    response = cloud.sync()
    assert response.status_code == 200, response.text
    assert response.json() == {
        "accepted": 3, "revision": 2,
        "replayed": (op, name) == ("upsert", "batch:"),
    }
    assert cloud.stored() == _whole(2)
    assert cloud.scope_row() == (2, "b2")
    assert len(cloud.azure.rows) == 3 + 2 + 1
    assert cloud.sync().json()["replayed"] is True
    assert cloud.push("b3", revision=3).status_code == 200
    assert cloud.stored() == _whole(3)


# ---------------------------------------------------------------------------
# The batch row the SDK sent twice
# ---------------------------------------------------------------------------


def _resent(cloud, then=lambda: None):
    """The first copy commits, and the SDK's second copy conflicts with it."""
    def act():
        then()
        raise _service_error(ResourceExistsError, 409, "EntityAlreadyExists")

    cloud.azure.on("create", "batch:b2", act, after=True)


def test_a_resent_batch_row_is_recognised_as_our_own(cloud):
    _resent(cloud)
    assert cloud.sync().json() == {"accepted": 3, "revision": 2, "replayed": False}


def test_a_batch_row_nobody_can_read_back_is_not_called_a_conflict(cloud):
    row = ":".join(cloud.scope), "batch:b2"
    _resent(cloud, then=lambda: cloud.azure.rows.pop(row))
    assert_unavailable(cloud.sync())
    _resent(cloud, then=lambda: cloud.azure.on("get", "batch:b2", _raise(LOST)))
    assert_unavailable(cloud.sync())


def test_somebody_elses_batch_row_is_still_a_conflict(cloud):
    row = ":".join(cloud.scope), "batch:b2"
    _resent(cloud, then=lambda: cloud.azure.rows[row].update(Digest="other"))
    response = cloud.sync()
    assert (response.status_code, response.json()) == (
        409, {"detail": "idempotency conflict"}
    )


# ---------------------------------------------------------------------------
# What is not an outage
# ---------------------------------------------------------------------------


def test_missing_objects_and_refused_batches_answer_as_before(cloud):
    missing = cloud.read("/activities/activity-9")
    assert (missing.status_code, missing.json()) == (404, {"detail": "not found"})
    assert "retry-after" not in missing.headers
    empty = cloud.profile()
    assert (empty.status_code, empty.json()["items"]) == (200, [])
    stale = cloud.push("b0", revision=1)
    assert (stale.status_code, stale.json()) == (409, {"detail": "stale revision"})


def test_a_missing_blob_is_not_reported_as_an_outage(cloud):
    """A 503 would pause a whole phone over one ride; #570 decides the rest."""
    for name in [name for name in cloud.azure.blobs if "activity-1" in name]:
        del cloud.azure.blobs[name]
    with pytest.raises(ResourceNotFoundError):
        cloud.store.list_objects(*cloud.scope)


def test_a_lock_blob_purged_just_before_the_lease_is_retryable(cloud):
    cloud.azure.on("acquire", LOCK, _raise(
        _service_error(ResourceNotFoundError, 404, "BlobNotFound")
    ))
    assert_unavailable(cloud.sync(), retry_after=SCOPE_LEASE_SECONDS)


# ---------------------------------------------------------------------------
# The wipe
# ---------------------------------------------------------------------------


def _outage_after_the_probe(cloud, seconds):
    """Every row deletion fails from the purge's first one on."""
    azure = cloud.azure
    until = []

    def down():
        if not until:
            until.append(azure.now + seconds)
        if azure.now < until[0]:
            azure.on("delete-row", "object:", down)
            raise ServiceRequestError("down")

    azure.on("delete-row", "object:", down)


def test_a_wipe_outlives_a_short_outage(cloud):
    _outage_after_the_probe(cloud, PURGE_LEASE_DEADLINE_SECONDS - 5)
    _assert_wiped(cloud, cloud.wipe())


def test_a_purge_that_gets_on_is_given_its_time_again(cloud):
    """The limit is on time without a deletion, not on the whole purge."""
    assert cloud.push("b2", revision=2, count=60).status_code == 200
    azure = cloud.azure
    azure.latency = 1.0
    failed_at = []
    for name in ("object:activity-4", "object:activity-55"):
        azure.on("delete-row", name, lambda: (
            failed_at.append(azure.now), _raise(ServiceRequestError("down"))()
        ))
    assert cloud.store.purge_scope(*cloud.scope).objects == 60
    assert failed_at[1] - failed_at[0] > PURGE_LEASE_DEADLINE_SECONDS


def test_a_wipe_in_a_long_outage_is_not_a_success(cloud, caplog):
    _outage_after_the_probe(cloud, 10 * PURGE_LEASE_DEADLINE_SECONDS)
    with caplog.at_level(logging.ERROR, logger="wattracker.cloud.api"):
        response = cloud.wipe()
    assert response.status_code == 503
    assert "retry-after" not in response.headers
    assert "wipe stopped part-way: ServiceRequestError" in caplog.text


@pytest.mark.parametrize("op", ["delete", "list", "query"])
def test_a_missing_container_or_table_is_not_an_empty_scope(cloud, op):
    code = "TableNotFound" if op == "query" else "ContainerNotFound"
    missing = _service_error(ResourceNotFoundError, 404, code)

    def gone():
        cloud.azure.on(op, "object:" if op == "delete" else "", gone)
        raise missing

    gone_hook = "object:" if op == "delete" else ""
    cloud.azure.on(op, gone_hook, gone)
    with pytest.raises(TenantStoreUnavailable) as caught:
        cloud.store.purge_scope(*cloud.scope)
    assert caught.value.__cause__ is missing


# ---------------------------------------------------------------------------
# The log, and the optional SDK
# ---------------------------------------------------------------------------


def test_the_cause_is_logged_by_type_only(cloud, caplog):
    # The Tables SDK chains a failed sign-in *from* its own AttributeError.
    error = CredentialUnavailableError("secret-account.example")
    error.__cause__ = AttributeError("headers")
    for call in ("context", "edit"):
        cloud.azure.on("get", "", _raise(error))
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="wattracker.cloud.api"):
            assert_unavailable(getattr(cloud, call)())
        assert ": CredentialUnavailableError status=None" in caplog.text
        assert "secret-account" not in caplog.text
        assert cloud.scope[0] not in caplog.text


def test_only_azure_errors_are_outages(cloud, monkeypatch):
    boom = OSError("boom")
    cloud.azure.on("get", "scope", _raise(boom))
    with pytest.raises(OSError) as caught:
        cloud.store.revision(*cloud.scope)
    assert caught.value is boom
    # Without azure-core there is nothing to recognise, and nothing to import.
    monkeypatch.setitem(sys.modules, "azure.core", None)
    cloud.azure.on("get", "scope", _raise(AzureError("x")))
    with pytest.raises(AzureError):
        cloud.store.revision(*cloud.scope)
    subprocess.run([sys.executable, "-c", (
        "import sys, wattracker.cloud.storage, wattracker.cloud.desktop_sync;"
        "sys.exit(any(m.split('.')[0] == 'azure' for m in sys.modules))"
    )], check=True, timeout=60)
