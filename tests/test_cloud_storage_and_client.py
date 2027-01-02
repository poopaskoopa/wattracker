import json
import sqlite3
import sys
import zlib
from types import ModuleType
from urllib.error import URLError

import pytest
from fastapi.testclient import TestClient

from wattracker.cloud.api import CloudConfig, CloudState, create_cloud_app
from wattracker.cloud.client import (
    CloudEditsNotSupported,
    CloudEnrollmentError,
    CloudSyncClient,
    SyncCredentials,
    SyncResult,
    SYNC_ENDPOINT_NOT_CONFIGURED,
    UPLOAD_TIMEOUT_MESSAGE,
    https_transport,
)
from wattracker.cloud.models import (
    MAX_PAYLOAD_ARRAY_ITEMS,
    CloudObject,
    ModelError,
    SyncBatch,
)
from wattracker.cloud.security import (
    AzureTableSecurityStateBackend,
    canonical_request,
    digest_body,
    generate_signing_keypair,
    new_installation_id,
    sign_request,
)
from wattracker.cloud.storage import (
    TABLE_CLIENT_BOUNDS,
    AzureTenantStore,
    MemoryTenantStore,
    StorageConflict,
    StaleRevision,
)
from wattracker.cloud.snapshot import snapshot_digest, snapshot_objects


def _batch(batch_id="b1", revision=1, object_id="a1", deleted=False):
    return SyncBatch(
        batch_id=batch_id,
        revision=revision,
        objects=(CloudObject(
            object_id=object_id,
            kind="activity",
            revision=revision,
            data={"watts": 250},
            deleted=deleted,
        ),),
    )


class _StorageError(Exception):
    def __init__(self, status_code):
        super().__init__(str(status_code))
        self.status_code = status_code


class _FakeBlob:
    def __init__(self, container, name):
        self.container = container
        self.name = name

    def upload_blob(self, payload, *, overwrite=False):
        if not overwrite and self.name in self.container.blobs:
            raise _StorageError(409)
        self.container.blobs[self.name] = bytes(payload)

    def download_blob(self, **_kwargs):
        payload = self.container.blobs[self.name]
        return type("Download", (), {"readall": lambda _self: payload})()


class _FakeContainer:
    def __init__(self):
        self.blobs = {}

    def get_blob_client(self, name):
        return _FakeBlob(self, name)


class _FakeBlobService:
    def __init__(self):
        self.container = _FakeContainer()

    def get_container_client(self, _name):
        return self.container


class _FakeTable:
    def __init__(self):
        self.entities = {}

    def get_entity(self, *, partition_key, row_key):
        try:
            return self.entities[(partition_key, row_key)]
        except KeyError as exc:
            raise _StorageError(404) from exc

    def create_entity(self, entity):
        key = (entity["PartitionKey"], entity["RowKey"])
        if key in self.entities:
            raise _StorageError(409)
        self.entities[key] = dict(entity)

    def upsert_entity(self, entity):
        self.entities[(entity["PartitionKey"], entity["RowKey"])] = dict(entity)

    def query_entities(self, *, query_filter):
        if "PartitionKey eq '" in query_filter:
            partition = query_filter.split("PartitionKey eq '", 1)[1].split("'", 1)[0]
            return [
                dict(entity)
                for (stored_partition, _), entity in self.entities.items()
                if stored_partition == partition
            ]
        lower = query_filter.split("PartitionKey ge '", 1)[1].split("'", 1)[0]
        upper = query_filter.split("PartitionKey lt '", 1)[1].split("'", 1)[0]
        return [
            dict(entity)
            for (stored_partition, _), entity in self.entities.items()
            if lower <= stored_partition < upper
        ]


class _FakeTableService:
    def __init__(self):
        self.table = _FakeTable()

    def get_table_client(self, _name):
        return self.table


def test_tenant_store_isolates_colliding_local_scopes_and_retains_tombstones():
    store = MemoryTenantStore()
    namespace_a = "a" * 64
    namespace_b = "b" * 64
    store.apply(namespace_a, "same-scope", _batch())
    store.apply(namespace_b, "same-scope", _batch())
    assert store.get(namespace_a, "same-scope", "a1").data["watts"] == 250
    assert store.get(namespace_b, "same-scope", "a1").data["watts"] == 250
    store.apply(namespace_a, "same-scope", _batch("b2", 2, deleted=True))
    assert store.get(namespace_a, "same-scope", "a1") is None
    assert store.get(namespace_a, "same-scope", "a1", include_deleted=True).deleted
    assert store.get(namespace_b, "same-scope", "a1") is not None


def test_azure_store_uses_verified_coordinates_and_recovers_idempotently():
    store = AzureTenantStore(_FakeBlobService(), _FakeTableService())
    namespace = "a" * 64
    store.apply(namespace, "scope", _batch())
    replay = store.apply(namespace, "scope", _batch())
    assert replay.replay
    assert store.get(namespace, "scope", "a1").data["watts"] == 250
    store.apply(namespace, "scope", _batch("b2", 2, deleted=True))
    assert store.get(namespace, "scope", "a1") is None
    assert store.get(namespace, "scope", "a1", include_deleted=True).deleted
    assert store.usage_for_namespace(namespace) > 0
    with pytest.raises(ValueError):
        store.get(namespace, "../other", "a1")


class _AzureRefusal(Exception):
    """A real-shaped Azure error: an HTTP status plus a misleading message.

    Azure quotes the operation and the resource it refused in its error
    bodies, so a 403 ``AuthorizationPermissionMismatch`` really does carry the
    words "not found", and a refused conditional write really does carry
    "conflict"/"already exists".  Those bodies are exactly why classification
    must read the structured status and never the text.
    """

    def __init__(self, status_code, message):
        super().__init__(message)
        self.status_code = status_code


def _forbidden_reading_as_absent():
    return _AzureRefusal(
        403,
        "This request is not authorized to perform this operation using this "
        "permission. ErrorCode:AuthorizationPermissionMismatch. The specified "
        "resource was not found.",
    )


def _forbidden_reading_as_conflict():
    return _AzureRefusal(
        403,
        "This request is not authorized to perform this operation. "
        "ErrorCode:AuthorizationPermissionMismatch. Conflict: the specified "
        "container already exists.",
    )


class _RefusingBlob(_FakeBlob):
    def __init__(self, container, name, on_create):
        super().__init__(container, name)
        self._on_create = on_create

    def upload_blob(self, payload, *, overwrite=False):
        if not overwrite:
            raise self._on_create()
        return super().upload_blob(payload, overwrite=overwrite)


class _RefusingContainer(_FakeContainer):
    def __init__(self, *, on_create_container=None, on_lock_create=None):
        super().__init__()
        self._on_create_container = on_create_container
        self._on_lock_create = on_lock_create
        self.create_container_calls = 0

    def create_container(self):
        self.create_container_calls += 1
        if self._on_create_container is not None:
            raise self._on_create_container()

    def get_blob_client(self, name):
        if name.endswith("/__lock") and self._on_lock_create is not None:
            return _RefusingBlob(self, name, self._on_lock_create)
        return super().get_blob_client(name)


class _RefusingTable(_FakeTable):
    def __init__(self, *, on_get=None, on_create_entity=None, on_create_table=None):
        super().__init__()
        self._on_get = on_get
        self._on_create_entity = on_create_entity
        self._on_create_table = on_create_table
        self.create_table_calls = 0

    def create_table(self):
        self.create_table_calls += 1
        if self._on_create_table is not None:
            raise self._on_create_table()

    def get_entity(self, *, partition_key, row_key):
        if self._on_get is not None:
            raise self._on_get()
        return super().get_entity(partition_key=partition_key, row_key=row_key)

    def create_entity(self, entity):
        if self._on_create_entity is not None:
            raise self._on_create_entity()
        return super().create_entity(entity)


def _azure_services(*, container=None, table=None):
    blob_service = _FakeBlobService()
    table_service = _FakeTableService()
    if container is not None:
        blob_service.container = container
    if table is not None:
        table_service.table = table
    return blob_service, table_service


def test_azure_store_propagates_a_403_that_merely_reads_like_a_missing_object():
    """An authorization failure must never be reported to a caller as absence.

    The classifier used to substring-match "not found" in ``str(exc)``, so a
    403 quoting the resource it refused was swallowed and every read reported
    the rider's scope as empty -- masking a misconfigured role assignment
    instead of surfacing it, which is the whole point of the least-privilege
    roles in ``infra/azure``.
    """
    namespace = "a" * 64
    blob_service, table_service = _azure_services(
        table=_RefusingTable(on_get=_forbidden_reading_as_absent)
    )
    store = AzureTenantStore(blob_service, table_service)

    with pytest.raises(_AzureRefusal):
        store.get(namespace, "scope", "a1")
    with pytest.raises(_AzureRefusal):
        store.revision(namespace, "scope")
    with pytest.raises(_AzureRefusal):
        store.list_objects_with_revision(namespace, "scope", limit=10)
    # The write path is worse than the read path: a refused read of the
    # idempotency marker used to look like "no such batch", so the batch was
    # applied again rather than refused.
    with pytest.raises(_AzureRefusal):
        store.apply(namespace, "scope", _batch())


def test_azure_store_propagates_a_403_that_merely_reads_like_a_conflict():
    """A refusal must never be mistaken for a benign "already exists".

    Each of these call sites creates a resource if it is absent and continues
    on a collision.  Substring-matching "already exists" meant a 403 was
    treated as the collision, so the caller carried straight on to the
    create-or-overwrite it had just been denied.
    """
    namespace = "a" * 64

    blob_service, table_service = _azure_services(
        container=_RefusingContainer(
            on_create_container=_forbidden_reading_as_conflict
        )
    )
    with pytest.raises(_AzureRefusal):
        AzureTenantStore(blob_service, table_service, ensure_resources=True)

    blob_service, table_service = _azure_services(
        container=_RefusingContainer(),
        table=_RefusingTable(on_create_table=_forbidden_reading_as_conflict),
    )
    with pytest.raises(_AzureRefusal):
        AzureTenantStore(blob_service, table_service, ensure_resources=True)

    blob_service, table_service = _azure_services(
        table=_RefusingTable(on_create_entity=_forbidden_reading_as_conflict)
    )
    store = AzureTenantStore(blob_service, table_service)
    with pytest.raises(_AzureRefusal):
        store.apply(namespace, "scope", _batch())

    # The scope lock's create-if-absent blob: a refusal here used to be read
    # as "the lock blob is already there", and the write proceeded unlocked.
    blob_service, table_service = _azure_services(
        container=_RefusingContainer(on_lock_create=_forbidden_reading_as_conflict)
    )
    store = AzureTenantStore(blob_service, table_service)
    with pytest.raises(_AzureRefusal):
        store.apply(namespace, "scope", _batch())


def test_azure_store_still_reads_a_real_404_409_or_412_as_before():
    namespace = "a" * 64
    blob_service, table_service = _azure_services(
        table=_RefusingTable(on_get=lambda: _AzureRefusal(404, "ResourceNotFound"))
    )
    store = AzureTenantStore(blob_service, table_service)
    assert store.get(namespace, "scope", "a1") is None
    assert store.revision(namespace, "scope") == 0

    container = _RefusingContainer(
        on_create_container=lambda: _AzureRefusal(409, "ContainerAlreadyExists")
    )
    table = _RefusingTable(
        on_create_table=lambda: _AzureRefusal(409, "TableAlreadyExists")
    )
    blob_service, table_service = _azure_services(container=container, table=table)
    AzureTenantStore(blob_service, table_service, ensure_resources=True)
    assert container.create_container_calls == 1
    assert table.create_table_calls == 1

    # 412 is the ``If-None-Match: *`` precondition ``upload_blob(overwrite=
    # False)`` sends: the scope lock blob already exists, so the write runs.
    blob_service, table_service = _azure_services(
        container=_RefusingContainer(
            on_lock_create=lambda: _AzureRefusal(412, "ConditionNotMet")
        )
    )
    store = AzureTenantStore(blob_service, table_service)
    assert store.apply(namespace, "scope", _batch()).accepted == 1
    assert store.get(namespace, "scope", "a1").data["watts"] == 250


@pytest.mark.parametrize("status, conflict, absent", [
    (404, False, True),
    (409, True, False),
    (412, True, False),
    (401, False, False),
    (403, False, False),
    (429, False, False),
    (500, False, False),
    (503, False, False),
])
def test_azure_error_classification_follows_the_status_not_the_message(
    status, conflict, absent
):
    """One deliberately misleading message; only the status may decide."""
    exc = _AzureRefusal(
        status, "Conflict: the specified resource already exists and was not found"
    )
    assert AzureTenantStore._is_conflict(exc) is conflict
    assert AzureTenantStore._not_found(exc) is absent


def test_an_azure_error_with_no_status_is_never_classified():
    """A transport failure carries no status and must not read as absence.

    ``ServiceRequestError`` (DNS, TLS, a reset connection) has no
    ``status_code`` at all.  Reporting one as "no such object" would show the
    rider an empty scope during a network outage.
    """
    for exc in (
        Exception("the specified blob was not found"),
        Exception("Conflict: the entity already exists"),
        ConnectionResetError("connection reset by peer: resource not found"),
        _AzureRefusal(None, "not found"),
        _AzureRefusal("404", "not found"),
        _AzureRefusal(True, "already exists"),
    ):
        assert AzureTenantStore._is_conflict(exc) is False
        assert AzureTenantStore._not_found(exc) is False


def _install_azure_core_exception_fakes(monkeypatch):
    """Install a stand-in ``azure.core.exceptions``.

    The Azure SDK is an optional install here, so the type-based branch is
    proved against classes shaped like the real ones rather than skipped
    wherever ``azure.*`` is absent.
    """
    azure = ModuleType("azure")
    azure.__path__ = []
    core = ModuleType("azure.core")
    core.__path__ = []
    exceptions = ModuleType("azure.core.exceptions")

    class HttpResponseError(Exception):
        pass

    class ResourceNotFoundError(HttpResponseError):
        pass

    class ResourceExistsError(HttpResponseError):
        pass

    class ResourceModifiedError(HttpResponseError):
        pass

    class ClientAuthenticationError(HttpResponseError):
        pass

    exceptions.HttpResponseError = HttpResponseError
    exceptions.ResourceNotFoundError = ResourceNotFoundError
    exceptions.ResourceExistsError = ResourceExistsError
    exceptions.ResourceModifiedError = ResourceModifiedError
    exceptions.ClientAuthenticationError = ClientAuthenticationError
    core.exceptions = exceptions
    azure.core = core
    for name, module in {
        "azure": azure,
        "azure.core": core,
        "azure.core.exceptions": exceptions,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    return exceptions


def test_azure_sdk_exception_types_classify_without_a_status_code(monkeypatch):
    exceptions = _install_azure_core_exception_fakes(monkeypatch)

    absent = exceptions.ResourceNotFoundError("the entity does not exist")
    assert AzureTenantStore._not_found(absent) is True
    assert AzureTenantStore._is_conflict(absent) is False

    duplicate = exceptions.ResourceExistsError("the entity already exists")
    assert AzureTenantStore._is_conflict(duplicate) is True
    assert AzureTenantStore._not_found(duplicate) is False

    assert AzureTenantStore._is_conflict(
        exceptions.ResourceModifiedError("the condition was not met")
    ) is True

    # 401/403 map to ``ClientAuthenticationError``; the SDK never types a
    # refusal as absence, and neither may this store.
    refused = exceptions.ClientAuthenticationError(
        "AuthorizationPermissionMismatch: the specified resource was not found"
    )
    assert AzureTenantStore._not_found(refused) is False
    assert AzureTenantStore._is_conflict(refused) is False


def test_azure_error_classification_holds_with_no_azure_sdk_installed(monkeypatch):
    """The module stays importable and correct without the optional SDK.

    ``sys.modules[name] = None`` is how the import system records "this module
    is definitively absent", so this holds whether or not the optional Azure
    packages happen to be installed in the environment running the suite.
    """
    for name in ("azure", "azure.core", "azure.core.exceptions"):
        monkeypatch.setitem(sys.modules, name, None)

    assert AzureTenantStore._not_found(_AzureRefusal(404, "")) is True
    assert AzureTenantStore._is_conflict(_AzureRefusal(409, "")) is True
    assert AzureTenantStore._is_conflict(_AzureRefusal(412, "")) is True
    assert AzureTenantStore._not_found(_AzureRefusal(403, "not found")) is False
    assert AzureTenantStore._is_conflict(_AzureRefusal(403, "already exists")) is False


def _install_azure_credential_fakes(monkeypatch, created):
    azure = ModuleType("azure")
    azure.__path__ = []
    data = ModuleType("azure.data")
    data.__path__ = []
    tables = ModuleType("azure.data.tables")
    identity = ModuleType("azure.identity")
    storage = ModuleType("azure.storage")
    storage.__path__ = []
    blob = ModuleType("azure.storage.blob")

    class ManagedIdentityCredential:
        def __init__(self, **kwargs):
            created.append(("managed", kwargs))

    class DefaultAzureCredential:
        def __init__(self, **kwargs):
            created.append(("default", kwargs))

    class TableServiceClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def get_table_client(self, _name):
            return _FakeTable()

    class BlobServiceClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def get_container_client(self, _name):
            return _FakeContainer()

    tables.TableServiceClient = TableServiceClient
    identity.ManagedIdentityCredential = ManagedIdentityCredential
    identity.DefaultAzureCredential = DefaultAzureCredential
    blob.BlobServiceClient = BlobServiceClient
    for name, module in {
        "azure": azure,
        "azure.data": data,
        "azure.data.tables": tables,
        "azure.identity": identity,
        "azure.storage": storage,
        "azure.storage.blob": blob,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)


def test_azure_factories_select_explicit_or_default_identity(monkeypatch):
    created = []
    _install_azure_credential_fakes(monkeypatch, created)

    AzureTableSecurityStateBackend.from_managed_identity(
        "storageacct", client_id="aca-identity"
    )
    AzureTenantStore.from_managed_identity(
        "storageacct", client_id="aca-identity"
    )
    assert created == [
        ("managed", {"client_id": "aca-identity"}),
        ("managed", {"client_id": "aca-identity"}),
    ]

    created.clear()
    AzureTableSecurityStateBackend.from_managed_identity("storageacct")
    AzureTenantStore.from_managed_identity("storageacct")
    assert created == [
        ("managed", {}),
        ("default", {"exclude_interactive_browser_credential": True}),
    ]


@pytest.mark.parametrize("store_factory", [
    MemoryTenantStore,
    lambda: AzureTenantStore(_FakeBlobService(), _FakeTableService()),
])
def test_tenant_stores_page_revision_deltas_after_a_stable_object_cursor(store_factory):
    store = store_factory()
    namespace = "a" * 64
    store.apply(
        namespace,
        "scope",
        SyncBatch(
            batch_id="delta-before",
            revision=1,
            objects=(
                CloudObject("a", "profile", 1, {"ftp": 240}),
                CloudObject("b", "profile", 1, {"ftp": 250}),
            ),
        ),
    )
    store.apply(
        namespace,
        "scope",
        SyncBatch(
            batch_id="delta-after",
            revision=2,
            objects=(
                CloudObject("b", "profile", 2, {}, deleted=True),
                CloudObject("c", "profile", 2, {"ftp": 260}),
            ),
        ),
    )

    first = store.list_objects(
        namespace,
        "scope",
        kinds={"profile"},
        limit=1,
        include_deleted=True,
        min_revision=1,
        after="a",
    )
    second = store.list_objects(
        namespace,
        "scope",
        kinds={"profile"},
        limit=1,
        include_deleted=True,
        min_revision=1,
        after=first[-1].object_id,
    )
    assert [(item.object_id, item.deleted) for item in first] == [("b", True)]
    assert [(item.object_id, item.deleted) for item in second] == [("c", False)]


def test_store_idempotency_and_revision_conflicts_are_atomic():
    store = MemoryTenantStore()
    namespace = "a" * 64
    first = _batch()
    assert store.apply(namespace, "scope", first).accepted == 1
    assert store.apply(namespace, "scope", first).replay
    with pytest.raises(StorageConflict):
        store.apply(namespace, "scope", _batch("b1", 1, object_id="other"))
    with pytest.raises(StaleRevision):
        store.apply(namespace, "scope", _batch("b2", 1))
    assert [item.object_id for item in store.list_objects(namespace, "scope")] == ["a1"]


def test_sync_client_uses_bound_namespace_and_keeps_network_optional():
    batch = _batch()
    captured = {}

    def transport(url, headers, body):
        captured.update(url=url, headers=headers, body=body)
        return 200, b'{"revision":1,"replayed":false}'

    credentials = SyncCredentials(
        "c" * 64, "subscription", b"signing-key", namespace="a" * 64
    )
    client = CloudSyncClient(
        "https://cloud.example", credentials, transport=transport,
        sync_endpoint="https://sync.example",
        mtls_headers={"X-APIM-Client-Certificate-Verified": "true"},
        clock=lambda: 100,
    )
    result = client.push(batch, namespace="wrong" * 10)
    assert result == SyncResult(True, 200, "ok", 1, False)
    assert captured["url"] == "https://sync.example/api/v1/sync/batches"
    assert captured["headers"]["X-Writer-Credential"] == "c" * 64

    offline = CloudSyncClient("https://cloud.example", credentials)
    assert offline.push(batch).detail == SYNC_ENDPOINT_NOT_CONFIGURED


def test_sync_client_validates_pulled_edits_and_accepts_a_stale_ack():
    calls = []
    edit = {
        "edit_id": "a" * 32,
        "activity_id": 17,
        "rpe": 7,
        "base_rpe": None,
        "created_at": 123.5,
    }

    def transport(url, headers, body, method):
        calls.append((url, headers, body, method))
        if url.endswith("/api/v1/edits/pull"):
            response = {"edits": [edit, {**edit, "rpe": True}, {**edit, "extra": 1}]}
        else:
            response = {"acked": 0}
        return 200, json.dumps(response).encode()

    client = CloudSyncClient(
        "https://cloud.example",
        SyncCredentials("c" * 64, "subscription", b"signing-key", "a" * 64),
        transport=transport,
        clock=lambda: 100,
    )

    pulled = client.pull_edits()
    assert [(item.edit_id, item.activity_id, item.rpe, item.base_rpe, item.created_at)
            for item in pulled] == [("a" * 32, 17, 7, None, 123.5)]
    assert "extra" not in vars(pulled[0])
    assert client.ack_edits([pulled[0].ack("applied")])
    assert calls[0][0] == "https://cloud.example/api/v1/edits/pull"
    assert calls[0][3] == "POST"
    assert calls[1][0] == "https://cloud.example/api/v1/edits/ack"
    assert json.loads(calls[1][2]) == {
        "results": [{"edit_id": "a" * 32, "status": "applied"}]
    }


def test_sync_client_reports_pre_s2_edit_pull_as_unsupported():
    client = CloudSyncClient(
        "https://cloud.example",
        SyncCredentials("c" * 64, "subscription", b"signing-key", "a" * 64),
        transport=lambda *_args: (404, b"{}"),
        clock=lambda: 100,
    )

    with pytest.raises(CloudEditsNotSupported):
        client.pull_edits()


@pytest.mark.parametrize("retry_after", ["9" * 7, "9" * 5_000])
def test_sync_client_ignores_oversized_retry_after_without_integer_conversion(
    retry_after,
):
    client = CloudSyncClient(
        "https://cloud.example",
        SyncCredentials("c" * 64, "subscription", b"signing-key", "a" * 64),
        transport=lambda *_args: (
            429, b'{"detail":"quota"}', {"Retry-After": retry_after},
        ),
        clock=lambda: 100,
    )

    with pytest.raises(CloudEnrollmentError):
        client.pull_edits()
    assert client.last_retry_after_seconds is None


def test_sync_client_classifies_a_wrapped_upload_timeout_without_details():
    def transport(_url, _headers, _body):
        raise URLError(TimeoutError("private endpoint and payload details"))

    client = CloudSyncClient(
        "https://cloud.example",
        SyncCredentials("c" * 64, "subscription", b"signing-key", "a" * 64),
        sync_endpoint="https://sync.example",
        transport=transport,
    )

    result = client.push(_batch())

    assert result == SyncResult(False, None, UPLOAD_TIMEOUT_MESSAGE)
    assert "private endpoint" not in result.detail


def test_https_transport_keeps_reads_snappy_but_allows_uploads_to_finish(
    monkeypatch,
):
    calls = []

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _limit):
            return b"{}"

    class Opener:
        def open(self, request, *, timeout):
            calls.append((request.get_method(), timeout))
            return Response()

    opener = Opener()
    monkeypatch.setattr(
        "wattracker.cloud.client.build_opener", lambda *_args, **_kwargs: opener,
    )
    transport = https_transport()
    transport("https://cloud.example/api/v1/devices", {}, b"", "GET")
    transport("https://cloud.example/api/v1/sync/batches", {}, b"{}", "POST")

    assert calls == [("GET", 30.0), ("POST", 90.0)]


def _configure_container_runtime(
    monkeypatch, plane, *, allow_account_wipe=None,
    sync_endpoint="https://sync.example",
):
    from wattracker.cloud import runtime
    from wattracker.cloud.security import MemorySecurityStateBackend

    sentinel = object()
    security_backend = MemorySecurityStateBackend()
    security_backend.durable = True
    control_backend = MemorySecurityStateBackend()
    control_backend.durable = True
    access_checks = []
    security_backend.verify_access = lambda *, writable: access_checks.append(writable)
    control_backend.verify_access = lambda *, writable: access_checks.append(writable)
    table_names = []
    monkeypatch.setenv(
        "WATTRACKER_CLOUD_SERVER_SECRET",
        "YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE=",
    )
    monkeypatch.setenv(
        "WATTRACKER_CLOUD_OPERATOR_TOKEN",
        "operator-token-0123456789abcdef0123456789",
    )
    monkeypatch.setenv("WATTRACKER_CLOUD_PLANE", plane)
    if sync_endpoint is None:
        monkeypatch.delenv("WATTRACKER_CLOUD_SYNC_ENDPOINT", raising=False)
    else:
        monkeypatch.setenv("WATTRACKER_CLOUD_SYNC_ENDPOINT", sync_endpoint)
    if allow_account_wipe is None:
        monkeypatch.delenv("WATTRACKER_CLOUD_ALLOW_ACCOUNT_WIPE", raising=False)
    else:
        monkeypatch.setenv("WATTRACKER_CLOUD_ALLOW_ACCOUNT_WIPE", allow_account_wipe)
    monkeypatch.setenv("WATTRACKER_STORAGE_ACCOUNT_NAME", "storageacct")
    monkeypatch.setenv("AZURE_CLIENT_ID", "user-assigned-client-id")
    monkeypatch.setattr(
        runtime.AzureTenantStore,
        "from_managed_identity",
        staticmethod(lambda name, *, client_id: sentinel),
    )
    monkeypatch.setattr(
        runtime.AzureTableSecurityStateBackend,
        "from_managed_identity",
        staticmethod(
            lambda name, *, table_name="CloudAuth", client_id, client_options=None: (
                table_names.append(
                    (table_name, client_options) if client_options else table_name
                )
                or (control_backend if table_name == "CloudControl" else security_backend)
            )
        ),
    )
    return (
        runtime.create_runtime_app(),
        sentinel,
        security_backend,
        control_backend,
        table_names,
        access_checks,
    )


def test_container_runtime_sync_plane_injects_azure_store_and_replay_backend(monkeypatch):
    app, sentinel, security_backend, control_backend, table_names, access_checks = _configure_container_runtime(
        monkeypatch, "sync"
    )
    assert app.state.cloud.store is sentinel
    assert app.state.cloud.credentials._backend is security_backend
    assert app.state.cloud.enrollments._backend is security_backend
    assert app.state.cloud.nonces._backend is security_backend
    assert app.state.cloud.quotas.kill_switch._backend is control_backend
    # The second CloudAuth client is the one used under the scope lease.
    assert table_names == [
        "CloudAuth", "CloudControl", ("CloudAuth", TABLE_CLIENT_BOUNDS), "CloudReplay",
    ]
    assert app.state.cloud.recheck_credentials._backend is security_backend
    assert access_checks == [False, False, True]
    assert app.state.cloud.config.gateway_proof_value == ""
    assert app.state.cloud.config.plane == "sync"
    assert app.state.cloud.config.gateway_proof_header == "X-Gateway-Request-Proof"
    assert app.state.cloud.config.require_gateway_proof is False
    assert app.state.cloud.config.require_verified_subject is False


def test_container_runtime_read_plane_does_not_open_replay_table(monkeypatch):
    app, sentinel, security_backend, control_backend, table_names, access_checks = _configure_container_runtime(
        monkeypatch, "read"
    )
    assert app.state.cloud.store is sentinel
    assert app.state.cloud.credentials._backend is security_backend
    assert app.state.cloud.enrollments._backend is security_backend
    # The read plane still never opens CloudReplay -- its managed identity has
    # no role there.  It does now claim replay nonces, because
    # POST /api/v1/context/refresh is a signed route, and a process-local
    # guard would re-open a captured refresh across a scale-to-zero restart.
    # Those claims go to the CloudAuth table the read identity already writes.
    assert app.state.cloud.nonces._backend is security_backend
    assert app.state.cloud.quotas.kill_switch._backend is control_backend
    assert table_names == ["CloudAuth", "CloudControl"]
    assert access_checks == [True, False]
    assert app.state.cloud.config.plane == "read"


def test_container_runtime_read_plane_requires_a_sync_endpoint(monkeypatch):
    with pytest.raises(RuntimeError, match="WATTRACKER_CLOUD_SYNC_ENDPOINT"):
        _configure_container_runtime(monkeypatch, "read", sync_endpoint=None)


def test_container_runtime_rejects_a_non_https_sync_endpoint(monkeypatch):
    with pytest.raises(RuntimeError, match="absolute HTTPS URL"):
        _configure_container_runtime(
            monkeypatch, "read", sync_endpoint="http://sync.example"
        )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("", False), ("0", False), ("false", False), ("1", True)],
)
def test_container_runtime_parses_account_wipe_flag_via_factory(
    monkeypatch, raw, expected
):
    app, _sentinel, _security_backend, _control_backend, _table_names, _access_checks = (
        _configure_container_runtime(
            monkeypatch, "read", allow_account_wipe=raw
        )
    )
    assert app.state.cloud.config.allow_account_wipe is expected


def test_batch_schema_rejects_paths_urls_commands_and_duplicates():
    with pytest.raises(ModelError):
        CloudObject("a", "activity", 1, {"path": "/tmp/file"})
    with pytest.raises(ModelError):
        SyncBatch.from_wire({
            "batch_id": "b",
            "revision": 1,
            "objects": [
                {"id": "a", "kind": "activity", "revision": 1, "data": {}},
                {"id": "a", "kind": "activity", "revision": 1, "data": {}},
            ],
        })


def test_payload_array_bound_allows_realistic_streams_but_stays_bounded():
    CloudObject("a", "activity", 1, {"samples": [0] * MAX_PAYLOAD_ARRAY_ITEMS})
    with pytest.raises(ModelError):
        CloudObject("a", "activity", 1, {"samples": [0] * (MAX_PAYLOAD_ARRAY_ITEMS + 1)})


def test_readonly_snapshot_bounds_stream_decompression(tmp_path):
    path = tmp_path / "local.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE activities (id INTEGER, user_id INTEGER, start_time TEXT, "
        "duration_s INTEGER, distance_m REAL, avg_power REAL, avg_hr REAL, "
        "np REAL, if_ REAL, tss REAL, rpe INTEGER, duplicate_of INTEGER, streams BLOB)"
    )
    conn.execute(
        "CREATE TABLE power_sample_corrections (activity_id INTEGER, user_id INTEGER, "
        "start_index INTEGER, end_index INTEGER, undone_at TEXT)"
    )
    conn.execute(
        "INSERT INTO activities VALUES (1, 7, '2026-01-01', 1, 0, 1, 1, 1, 1, 1, 1, NULL, ?)",
        (zlib.compress(json.dumps({"power": [1] * 900_000}).encode()),),
    )
    conn.commit()
    conn.close()
    objects = snapshot_objects(path, 7, include_streams=True)
    assert objects[0].data.get("streams") is None


def test_snapshot_publishes_effective_power_and_digest_changes(tmp_path):
    path = tmp_path / "local.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE activities (id INTEGER, user_id INTEGER, start_time TEXT, "
        "duration_s INTEGER, distance_m REAL, avg_power REAL, avg_hr REAL, "
        "np REAL, if_ REAL, tss REAL, rpe INTEGER, duplicate_of INTEGER, streams BLOB)"
    )
    conn.execute(
        "CREATE TABLE power_sample_corrections (activity_id INTEGER, user_id INTEGER, "
        "start_index INTEGER, end_index INTEGER, undone_at TEXT)"
    )
    power = [100] * 4473
    power[4471:4473] = [2000, 2000]
    conn.execute(
        "INSERT INTO activities VALUES (749, 7, '2026-01-01', 4473, 0, 100, 1, "
        "100, 1, 1, 5, NULL, ?)",
        (zlib.compress(json.dumps({"power": power}).encode()),),
    )
    conn.execute(
        "INSERT INTO power_sample_corrections VALUES (749, 7, 4471, 4472, NULL)"
    )
    conn.commit()
    conn.close()

    objects = snapshot_objects(path, 7, include_streams=True)
    effective = objects[0].data["streams"]["power"]
    assert effective[4471:4473] == [None, None]
    assert 2000 not in effective

    before = snapshot_digest(objects)
    conn = sqlite3.connect(path)
    conn.execute(
        "UPDATE power_sample_corrections SET undone_at = '2026-01-02' "
        "WHERE activity_id = 749"
    )
    conn.commit()
    conn.close()
    after = snapshot_digest(snapshot_objects(path, 7, include_streams=True))
    assert before != after


def test_snapshot_excludes_hidden_duplicate_activities(tmp_path):
    path = tmp_path / "local.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE activities (id INTEGER, user_id INTEGER, start_time TEXT, "
        "duration_s INTEGER, distance_m REAL, avg_power REAL, avg_hr REAL, "
        "np REAL, if_ REAL, tss REAL, rpe INTEGER, duplicate_of INTEGER, streams BLOB)"
    )
    values = (1, 7, "2026-01-01", 1, 0, 1, 1, 1, 1, 1, 1, None, None)
    conn.executemany(
        "INSERT INTO activities VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (values, (*values[:1], 7, *values[2:11], 1, None)),
    )
    conn.commit()
    conn.close()
    assert [obj.object_id for obj in snapshot_objects(path, 7)] == ["activity-1"]


def test_snapshot_accepts_legacy_schema_without_duplicate_column(tmp_path):
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE activities (id INTEGER, user_id INTEGER, start_time TEXT, "
        "duration_s INTEGER, distance_m REAL, avg_power REAL, avg_hr REAL, "
        "np REAL, if_ REAL, tss REAL, rpe INTEGER, streams BLOB)"
    )
    conn.execute(
        "INSERT INTO activities VALUES (1, 7, '2026-01-01', 1, 0, 1, 1, 1, 1, 1, 1, ?)",
        (zlib.compress(json.dumps({"power": [2000]}).encode()),),
    )
    conn.execute(
        "INSERT INTO activities VALUES (2, 7, '2026-01-01', 1, 0, 1, 1, 1, 1, 1, 1, ?)",
        (zlib.compress(json.dumps([2000]).encode()),),
    )
    conn.commit()
    conn.close()
    objects = snapshot_objects(path, 7, include_streams=True)
    assert objects[0].data["streams"] == {"power": [2000]}
    assert objects[1].data["streams"] == [2000]


def test_snapshot_treats_incomplete_corrections_as_absent_and_omits_bad_json(tmp_path):
    path = tmp_path / "incomplete.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE activities (id INTEGER, user_id INTEGER, start_time TEXT, "
        "duration_s INTEGER, distance_m REAL, avg_power REAL, avg_hr REAL, "
        "np REAL, if_ REAL, tss REAL, rpe INTEGER, streams BLOB)"
    )
    conn.execute(
        "CREATE TABLE power_sample_corrections (activity_id INTEGER, user_id INTEGER, "
        "start_index INTEGER, end_index INTEGER)"
    )
    conn.executemany(
        "INSERT INTO activities VALUES (?, 7, '2026-01-01', 1, 0, 1, 1, 1, 1, 1, 1, ?)",
        (
            (1, zlib.compress(json.dumps({"power": [2000]}).encode())),
            (2, zlib.compress(b"not json")),
        ),
    )
    conn.commit()
    conn.close()
    objects = snapshot_objects(path, 7, include_streams=True)
    assert objects[0].data["streams"] == {"power": [2000]}
    assert "streams" not in objects[1].data


def test_snapshot_omits_nonfinite_json_streams(tmp_path):
    path = tmp_path / "nonfinite.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE activities (id INTEGER, user_id INTEGER, start_time TEXT, "
        "duration_s INTEGER, distance_m REAL, avg_power REAL, avg_hr REAL, "
        "np REAL, if_ REAL, tss REAL, rpe INTEGER, streams BLOB)"
    )
    conn.execute(
        "INSERT INTO activities VALUES (1, 7, '2026-01-01', 1, 0, 1, 1, 1, 1, 1, 1, ?)",
        (zlib.compress(b'{"power":[NaN, Infinity, -Infinity]}'),),
    )
    conn.commit()
    conn.close()
    assert "streams" not in snapshot_objects(path, 7, include_streams=True)[0].data


def test_snapshot_omits_valid_oversized_stream_but_keeps_activity(tmp_path):
    path = tmp_path / "oversized.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE activities (id INTEGER, user_id INTEGER, start_time TEXT, "
        "duration_s INTEGER, distance_m REAL, avg_power REAL, avg_hr REAL, "
        "np REAL, if_ REAL, tss REAL, rpe INTEGER, streams BLOB)"
    )
    conn.execute(
        "INSERT INTO activities VALUES (1, 7, '2026-01-01', 1, 0, 1, 1, 1, 1, 1, 1, ?)",
        (zlib.compress(json.dumps({"power": [100] * 16_385}).encode()),),
    )
    conn.commit()
    conn.close()
    objects = snapshot_objects(path, 7, include_streams=True)
    assert objects[0].data["avg_power"] == 1
    assert "streams" not in objects[0].data


# ---------------------------------------------------------------------------
# Two riders, two devices each, one colliding local scope name (#152)
# ---------------------------------------------------------------------------

_ISOLATION_SECRET = b"cloud-test-server-secret-32-bytes-long"


def _pairing_mint_headers(writer, nonce):
    canonical = canonical_request(
        "POST", "/api/v1/devices/pairing-codes", writer.namespace, 1_000, nonce,
        digest_body(b""), "device-pairing-code", "0",
    )
    return {
        "Ocp-Apim-Subscription-Key": writer.subscription_key.decode(),
        "X-Writer-Credential": writer.credential_id,
        "X-Writer-Timestamp": "1000",
        "X-Writer-Nonce": nonce,
        "X-Writer-Idempotency-Key": "device-pairing-code",
        "X-Writer-Revision": "0",
        "X-Writer-Signature": sign_request(writer.signing_key, canonical),
    }


def _pair_a_device(client, writer, nonce):
    """Mint a code as the desktop, redeem it as a phone, return the response.

    No subject header is sent anywhere in this flow: the namespace binding has
    to come from the code alone.
    """
    minted = client.post(
        "/api/v1/devices/pairing-codes",
        headers=_pairing_mint_headers(writer, nonce),
    )
    assert minted.status_code == 200, minted.text
    _private, public_key = generate_signing_keypair()
    paired = client.post("/api/v1/devices/pair", json={
        "code": minted.json()["pairing_code"], "public_key": public_key.hex()})
    assert paired.status_code == 200, paired.text
    return paired.json()


def test_paired_devices_are_isolated_across_installations_sharing_a_scope_name():
    """Two riders, the same local scope name, two devices each.

    This is the colliding-scope invariant above carried all the way to the
    read plane.  ``MemoryTenantStore`` already proves that ``"same-scope"``
    under two namespaces is two partitions; what #152 has to prove is that
    pairing cannot collapse them -- both of one rider's devices land in that
    rider's namespace, and neither can read across.

    Run with no identity provider and no subject header anywhere, which is the
    configuration that survives the gateway being removed.  The point is that
    the namespace binding comes from the pairing code and from nothing else:
    there is no subject here to carry it, and no header for a device to
    influence it with.
    """
    pytest.importorskip("cryptography")
    store = MemoryTenantStore()
    config = CloudConfig(
        server_secret=_ISOLATION_SECRET,
        operator_token="operator-token",
        require_gateway_proof=False,
        require_verified_subject=False,
        clock=lambda: 1_000,
    )
    state = CloudState.create(config, store=store)
    client = TestClient(create_cloud_app(config, state=state))

    riders = {}
    for name, seed, object_id in (("a", b"a", "ride-a"), ("b", b"b", "ride-b")):
        writer = state.credentials.register_writer(
            new_installation_id(), "same-scope", seed * 32, seed[::-1] * 32
        )
        store.apply(writer.namespace, "same-scope", _batch(object_id=object_id))
        devices = [
            _pair_a_device(client, writer, f"{name}-{index}")
            for index in ("phone", "tablet")
        ]
        riders[name] = (writer, object_id, devices)

    writer_a, object_a, devices_a = riders["a"]
    writer_b, object_b, devices_b = riders["b"]
    assert writer_a.namespace != writer_b.namespace
    assert writer_a.local_user_scope == writer_b.local_user_scope == "same-scope"

    # Both of a rider's devices share that rider's namespace, and no device
    # was ever issued the other rider's.
    for writer, _object_id, devices in riders.values():
        assert {issued["signing_namespace"] for issued in devices} == {
            writer.namespace
        }
        for issued in devices:
            credential = state.credentials.resolve_device(issued["device_credential"])
            assert credential.namespace == writer.namespace
            assert credential.local_user_scope == "same-scope"
            # Nothing attests a subject, so no device carries one to be
            # checked against a header nobody vouches for.
            assert credential.subject is None
    credential_ids = {
        issued["device_credential"] for issued in devices_a + devices_b
    }
    assert len(credential_ids) == 4

    # Each device sees exactly its own rider's object and nothing else.
    audience = (
        [(device, object_a, object_b) for device in devices_a]
        + [(device, object_b, object_a) for device in devices_b]
    )
    assert len(audience) == 4
    for issued, mine, theirs in audience:
        # The bearer context and nothing else.  No subject header is sent, so
        # the scope these reads resolve to can only have come from the code.
        headers = {"Authorization": "Bearer " + issued["reader_context"]}
        listed = client.get("/api/v1/context/activities", headers=headers)
        assert listed.status_code == 200, listed.text
        assert [item["id"] for item in listed.json()["items"]] == [mine]

        # A cross-namespace read is a miss, never a refusal: 403 would confirm
        # the object exists somewhere.
        own = client.get(f"/api/v1/context/activities/{mine}", headers=headers)
        crossed = client.get(f"/api/v1/context/activities/{theirs}", headers=headers)
        assert own.status_code == 200
        assert crossed.status_code == 404
        assert crossed.json() == {"detail": "not found"}


class _CountingBlob(_FakeBlob):
    def download_blob(self, **kwargs):
        self.container.downloads.append(self.name)
        return super().download_blob(**kwargs)


class _CountingContainer(_FakeContainer):
    """A container that records every blob download, the way the cost
    regression on the mobile read path was actually measured."""

    def __init__(self):
        super().__init__()
        self.downloads = []

    def get_blob_client(self, name):
        return _CountingBlob(self, name)


class _CountingBlobService:
    def __init__(self):
        self.container = _CountingContainer()

    def get_container_client(self, _name):
        return self.container


def _azure_scope_with_objects(count, *, kind="load_point", revision=1):
    blobs = _CountingBlobService()
    tables = _FakeTableService()
    store = AzureTenantStore(blobs, tables)
    namespace = "d" * 64
    scope = "azure-scope"
    if count == 0:
        return store, blobs.container, namespace, scope
    store.apply(namespace, scope, SyncBatch(
        batch_id="seed",
        revision=revision,
        objects=tuple(
            CloudObject(f"o{index:03d}", kind, revision, {"tss": index})
            for index in range(count)
        ),
    ))
    blobs.container.downloads.clear()
    return store, blobs.container, namespace, scope


def test_azure_list_objects_downloads_at_most_one_blob_per_returned_item():
    store, container, namespace, scope = _azure_scope_with_objects(300)

    page = store.list_objects(namespace, scope, kinds={"load_point"}, limit=1)
    assert [value.object_id for value in page] == ["o000"]
    # Before the fix this downloaded every object in the scope to return one.
    assert len(container.downloads) == 1

    container.downloads.clear()
    page = store.list_objects(namespace, scope, kinds={"load_point"}, limit=10)
    assert [value.object_id for value in page] == [f"o{i:03d}" for i in range(10)]
    assert len(container.downloads) == 10

    # A caught-up delta poll matches nothing, so it must download nothing:
    # the ``min_revision`` filter comes off the table entity's ``Revision``,
    # which ``_put_object`` writes beside the blob.
    container.downloads.clear()
    assert store.list_objects(
        namespace, scope, kinds={"load_point"}, limit=100, min_revision=1
    ) == []
    assert container.downloads == []

    # Cursor position is also an entity-level filter.
    container.downloads.clear()
    page = store.list_objects(
        namespace, scope, kinds={"load_point"}, limit=2, after="o100"
    )
    assert [value.object_id for value in page] == ["o101", "o102"]
    assert len(container.downloads) == 2

    # A kind that matches nothing costs nothing.
    container.downloads.clear()
    assert store.list_objects(namespace, scope, kinds={"activity"}, limit=100) == []
    assert container.downloads == []


def test_azure_list_objects_pages_in_object_id_order_from_an_unordered_table():
    """The early exit must not depend on the order the table yields rows.

    ``_FakeTable`` returns a partition in insertion order, and nothing in
    ``AzureTenantStore`` enforces RowKey ordering, so the page boundary is
    established by sorting candidates -- not by trusting the stream.
    """
    store, container, namespace, scope = _azure_scope_with_objects(0)
    store.apply(namespace, scope, SyncBatch(
        batch_id="unordered",
        revision=2,
        objects=tuple(
            CloudObject(object_id, "load_point", 2, {})
            for object_id in ("z", "m", "a", "q", "b")
        ),
    ))
    container.downloads.clear()
    page = store.list_objects(namespace, scope, kinds={"load_point"}, limit=2)
    assert [value.object_id for value in page] == ["a", "b"]
    assert len(container.downloads) == 2
    revision, page = store.list_objects_with_revision(
        namespace, scope, kinds={"load_point"}, limit=3, after="b"
    )
    assert revision == 2
    assert [value.object_id for value in page] == ["m", "q", "z"]


def test_azure_mobile_read_never_takes_the_writer_scope_lease():
    """A read must not be able to block, or be blocked by, a write.

    ``_scope_lock`` is an exclusive 60-second blob lease.  On the read path it
    charged every poll an extra blob PUT, turned a second concurrent read into
    a bare 500 (``BlobLeaseClient.acquire`` fails fast on a leased blob), and
    let a read-only phone credential stall desktop writes for the lease
    duration if the reading process died mid-read.
    """
    import threading
    from contextlib import contextmanager

    store, _container, namespace, scope = _azure_scope_with_objects(5)
    held = threading.Lock()
    taken = []
    real_scope_lock = store._scope_lock

    @contextmanager
    def _exclusive(partition):
        # Model the real client: acquiring an already-held lease fails fast
        # rather than waiting.
        if not held.acquire(blocking=False):
            raise RuntimeError("lease conflict")
        taken.append(partition)
        try:
            with real_scope_lock(partition) as lease:
                yield lease
        finally:
            held.release()

    store._scope_lock = _exclusive

    # Two overlapping reads, and a read taken while a write holds the lease.
    with _exclusive(store._partition(namespace, scope)):
        taken.clear()
        revision, items = store.list_objects_with_revision(
            namespace, scope, kinds={"load_point"}, limit=3
        )
    assert [value.object_id for value in items] == ["o000", "o001", "o002"]
    assert revision == 1
    assert taken == [], "the read path took the writer's exclusive lease"

    # The writer still holds it.
    store.apply(namespace, scope, SyncBatch(
        batch_id="after-read",
        revision=2,
        objects=(CloudObject("o000", "load_point", 2, {"tss": 99}),),
    ))
    assert taken == [store._partition(namespace, scope)]


def test_azure_list_objects_with_revision_reads_the_checkpoint_before_the_page():
    """The floor guarantee: a write racing the listing must not be checkpointed.

    Reading the revision first means a concurrent write lands with a revision
    greater than the one returned, so the client's checkpoint stays behind it
    and the change is simply re-delivered.  The reverse order would let the
    checkpoint advance past a change the page did not carry.
    """
    store, _container, namespace, scope = _azure_scope_with_objects(3)
    order = []
    real_revision = store.revision
    real_list = store.list_objects

    def _revision(*args, **kwargs):
        order.append("revision")
        return real_revision(*args, **kwargs)

    def _list(*args, **kwargs):
        order.append("list")
        # A write lands mid-listing.
        store.apply(namespace, scope, SyncBatch(
            batch_id="racing",
            revision=9,
            objects=(CloudObject("o000", "load_point", 9, {"tss": 1}),),
        ))
        return real_list(*args, **kwargs)

    store.revision = _revision
    store.list_objects = _list
    revision, _items = store.list_objects_with_revision(
        namespace, scope, kinds={"load_point"}, limit=10
    )
    assert order == ["revision", "list"]
    # The checkpoint is the pre-write floor, so o000@9 is offered next poll.
    assert revision == 1
    store.revision = real_revision
    store.list_objects = real_list
    assert [value.object_id for value in store.list_objects(
        namespace, scope, kinds={"load_point"}, limit=10, min_revision=revision
    )] == ["o000"]
