"""A storage fault answers 503 on every route, never 404, 401 or 500 (#568).

The routes run over the real ``AzureTableSecurityStateBackend``; only the table
client underneath it is a double, and it raises azure-core's own exceptions.
"""
import json
import logging
import subprocess
import sys
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("azure.data.tables")
pytest.importorskip("cryptography")

from azure.core.exceptions import (
    HttpResponseError,
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
    ServiceRequestError,
    ServiceResponseError,
)
from azure.data.tables import TableErrorCode

from wattracker.cloud.api import CloudConfig, CloudState, create_cloud_app
from wattracker.cloud.edits import EDIT_QUEUE_KIND, edit_queue_key
from wattracker.cloud.limits import (
    DurableKillSwitch,
    KillSwitchUnavailable,
    PUBLIC_UNAVAILABLE_DETAIL,
    PUBLIC_UNAVAILABLE_RETRY_AFTER,
)
from wattracker.cloud.models import CloudObject, SyncBatch
from wattracker.cloud.security import (
    AzureTableSecurityStateBackend,
    CredentialRegistry,
    MemorySecurityStateBackend,
    READER_CONTEXT_TTL_SECONDS,
    SecurityStateUnavailable,
    generate_signing_keypair,
)

from test_cloud_device_revocation import (
    _Clock, _device, _device_signer, _envelope, _list_headers, _reader_headers,
    _refresh, _revoke_headers, _revoke_path, _rider,
)

SECRET = b"cloud-test-server-secret-32-bytes-long"
OPERATOR = {"X-Operator-Token": "operator-token"}
GUARD = "pairing-scope-guard"


def _sdk_error(cls, status):
    return cls(response=SimpleNamespace(
        status_code=status, reason="", headers={}, request=None,
        content_type=None, text=lambda *a, **k: "",
    ))


def _missing_table():
    error = _sdk_error(ResourceNotFoundError, 404)
    error.error_code = TableErrorCode.TABLE_NOT_FOUND
    return error


class _Table:
    """Etag-guarded rows raising SDK errors, with one injectable fault."""

    def __init__(self):
        self.rows = {}
        self.version = 0
        self.fault = None
        self.hits = 0
        self.drop_etag = False
        self.before_update = None

    def fail(self, op, kind, error, *, after=False):
        """Fail every ``op`` on rows of ``kind``; ``after`` commits it first."""
        self.fault = (op, kind, error, after)
        self.hits = 0
        self.then = None

    def resend(self, op, kind, then=None):
        """Commit the next ``op`` once, then answer the SDK's second copy.

        The SDK repeats a POST or PATCH after a 5xx, and the repeat conflicts
        with the row the first copy wrote.  ``then`` runs between the two.
        """
        self.fail(op, kind, _sdk_error(*(
            (ResourceExistsError, 409) if op == "create"
            else (ResourceModifiedError, 412)
        )), after=True)
        self.then = then or (lambda: None)

    def _raise_if(self, op, row_key, *, after=False):
        if self.fault is None:
            return
        fault_op, kind, error, fault_after = self.fault
        if (op, row_key.split(":")[0], after) == (fault_op, kind, fault_after):
            self.hits += 1
            if self.then is not None:
                self.fault = None
                self.then()
            raise error

    def _put(self, entity):
        # Updates and upserts merge: a column the writer omits is kept.
        self.version += 1
        key = entity["RowKey"]
        self.rows[key] = {
            **self.rows.get(key, {}), **entity, "etag": str(self.version)
        }

    def create_entity(self, entity):
        key = entity["RowKey"]
        self._raise_if("create", key)
        if key in self.rows:
            raise _sdk_error(ResourceExistsError, 409)
        self._put(entity)
        self._raise_if("create", key, after=True)

    def upsert_entity(self, entity):
        self._raise_if("upsert", entity["RowKey"])
        self._put(entity)
        self._raise_if("upsert", entity["RowKey"], after=True)

    def get_entity(self, *, partition_key, row_key):
        self._raise_if("get", row_key)
        if row_key not in self.rows:
            raise _sdk_error(ResourceNotFoundError, 404)
        row = dict(self.rows[row_key])
        if self.drop_etag:
            del row["etag"]
        return row

    def update_entity(self, entity, *, mode, etag, match_condition):
        key = entity["RowKey"]
        if self.before_update is not None:
            first, self.before_update = self.before_update, None
            first()
        self._raise_if("update", key)
        if key not in self.rows:
            raise _sdk_error(ResourceNotFoundError, 404)
        if self.rows[key]["etag"] != etag:
            raise _sdk_error(ResourceModifiedError, 412)
        self._put(entity)
        self._raise_if("update", key, after=True)

    def delete_entity(self, *, partition_key, row_key):
        self._raise_if("delete", row_key)
        self.rows.pop(row_key, None)

    def query_entities(self, *, query_filter, results_per_page=None):
        # Lazy, like the SDK's ItemPaged: the fault surfaces on iteration.
        low, high = query_filter.split("'")[3::2]
        self._raise_if("query", low)
        for key in sorted(self.rows):
            if low <= key < high:
                yield dict(self.rows[key])

    def count(self, kind):
        return sum(key.startswith(f"{kind}:") for key in self.rows)


class _DurableMemory(MemorySecurityStateBackend):
    durable = True


class _Cloud:
    """One rider, one phone, and a counter of fresh nonces."""

    def __init__(self):
        self.table = _Table()
        self.backend = AzureTableSecurityStateBackend(self.table)
        self.clock = _Clock(1_000.0)
        self.config = CloudConfig(
            server_secret=SECRET, operator_token="operator-token",
            require_gateway_proof=False, require_verified_subject=False,
            allow_account_wipe=True, clock=self.clock,
        )
        # The kill switch has its own table in production too.
        self.state = CloudState.create(
            self.config, security_backend=self.backend,
            kill_backend=_DurableMemory(),
        )
        self.client = TestClient(create_cloud_app(self.config, state=self.state))
        self.writer = _rider(self)
        self.phone, self.phone_key = _device(self, self.writer)
        self._nonces = iter(range(1_000))

    def nonce(self):
        return f"nonce-{next(self._nonces)}"

    def refresh(self, nonce=None):
        return _refresh(
            self.client, self.phone, self.phone_key, nonce=nonce or self.nonce(),
            timestamp=int(self.clock()),
        )

    def signed(self, method, path, idem, body=b"", *, phone=False, revision=0):
        credential = self.phone if phone else self.writer
        return self.client.request(method, path, content=body, headers=_envelope(
            credential, method, path, nonce=self.nonce(), idem=idem, body=body,
            revision=revision,
            signer=_device_signer(self.phone_key) if phone else None,
        ))

    def context(self):
        return self.client.get("/api/v1/context", headers=_reader_headers(self.token))

    def sync(self):
        body = json.dumps({"batch_id": "b1", "revision": 2, "objects": [
            {"id": "activity-2", "kind": "activity", "revision": 2,
             "data": {}},
        ]}).encode()
        return self.signed("POST", "/api/v1/sync/batches", "b1", body, revision=2)

    def devices(self):
        return self.client.get(
            "/api/v1/devices", headers=_list_headers(self.writer, nonce=self.nonce())
        )

    def revoke(self):
        target = self.phone.credential_id
        return self.client.post(_revoke_path(target), headers=_revoke_headers(
            self.writer, target, nonce=self.nonce()
        ))

    def annotate(self):
        return self.signed(
            "POST", f"/api/v1/devices/{self.phone.credential_id}/capabilities",
            "device-capabilities", b'{"annotate":true}',
        )

    def edit(self):
        edit_id = "a" * 32
        body = json.dumps({
            "edit_id": edit_id, "activity_id": 1, "rpe": 5, "base_rpe": 4,
        }).encode()
        return self.signed("POST", "/api/v1/edits", edit_id, body, phone=True)

    def mint(self):
        return self.signed(
            "POST", "/api/v1/devices/pairing-codes", "device-pairing-code"
        )

    def pair(self):
        return self.client.post("/api/v1/devices/pair", json={
            "code": self.code, "public_key": generate_signing_keypair()[1].hex(),
        })

    def invite(self):
        return self.client.post("/api/v1/enrollment/start", headers=OPERATOR)

    def enroll(self):
        return self.client.post("/api/v1/enrollment/complete", json={
            "invitation": self.invitation,
            "public_key": generate_signing_keypair()[1].hex(),
        })

    def admin_list(self):
        return self.client.get("/api/v1/admin/installations", headers=OPERATOR)

    def admin_revoke(self):
        return self.client.delete(
            f"/api/v1/admin/installations/{self.writer.credential_id}",
            headers=OPERATOR,
        )

    def wipe(self):
        return self.signed("POST", "/api/v1/account/wipe", "account-wipe")


@pytest.fixture()
def cloud():
    deployment = _Cloud()
    with deployment.client:
        deployment.token = deployment.refresh().json()["reader_context"]
        deployment.code = deployment.mint().json()["pairing_code"]
        deployment.invitation = deployment.invite().json()["invitation"]
        deployment.state.store.apply(
            deployment.writer.namespace, "scope",
            SyncBatch("seed", 1, (CloudObject("activity-1", "activity", 1, {}),)),
        )
        yield deployment


def _assert_unavailable(response):
    """The one neutral, retryable shape, whoever asked and whatever failed."""
    assert response.status_code == 503, response.text
    assert response.json() == {"detail": PUBLIC_UNAVAILABLE_DETAIL}
    assert response.headers["retry-after"] == str(PUBLIC_UNAVAILABLE_RETRY_AFTER)
    assert response.headers["cache-control"] == "no-store"


# Every public method of the backend, reached through a route that uses it.
FAULTS = [
    # create
    ("invite", "create", "invitation"),
    ("enroll", "create", "writer"),
    ("enroll", "create", "context"),
    ("refresh", "create", "context"),
    ("refresh", "create", "context-index"),
    ("pair", "create", "device"),
    ("mint", "create", "device-pairing"),
    # read
    ("refresh", "get", "device"),
    ("context", "get", "context"),
    ("sync", "get", "writer"),
    ("enroll", "get", "invitation"),
    ("pair", "get", "device-pairing"),
    ("admin_revoke", "get", "writer"),
    ("devices", "get", "device-seen"),
    # write
    ("revoke", "update", "device"),
    ("admin_revoke", "update", "writer"),
    # update
    ("refresh", "get", GUARD),
    ("refresh", "update", GUARD),
    ("pair", "update", GUARD),
    ("annotate", "update", "device"),
    # consume
    ("enroll", "update", "invitation"),
    ("pair", "update", "device-pairing"),
    # claim_replay
    ("refresh", "create", "nonce"),
    ("sync", "create", "nonce"),
    ("devices", "create", "nonce"),
    ("wipe", "create", "nonce"),
    # iter_records
    ("devices", "query", "device"),
    ("admin_list", "query", "writer"),
    ("pair", "query", "writer"),
]


@pytest.mark.parametrize("call", sorted({call for call, _op, _kind in FAULTS}))
def test_every_faulted_call_succeeds_while_storage_is_healthy(cloud, call):
    """Otherwise a fault test could pass on a request that never worked."""
    response = getattr(cloud, call)()
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("error", [
    ServiceRequestError("no route to storage"),
    ServiceResponseError("connection reset"),
    _sdk_error(HttpResponseError, 503),
    _sdk_error(HttpResponseError, 403),
    _missing_table(),
], ids=["request", "response", "http-503", "http-403", "no-table"])
@pytest.mark.parametrize("call, op, kind", FAULTS)
def test_a_storage_fault_is_503_with_retry_after(cloud, call, op, kind, error):
    cloud.table.fail(op, kind, error)
    response = getattr(cloud, call)()
    assert cloud.table.hits, "the fault was never reached"
    _assert_unavailable(response)


def test_a_quota_fault_keeps_its_own_503(cloud):
    cloud.table.fail("update", "quota-counter", ServiceRequestError("down"))
    response = cloud.refresh()
    assert response.status_code == 503
    assert response.headers["retry-after"] == "30"


def test_an_unprovable_wipe_is_retryable_and_deletes_nothing(cloud):
    before = set(cloud.table.rows)
    cloud.table.fail("delete", "wipe-probe", ServiceRequestError("down"))
    response = cloud.wipe()
    assert cloud.table.hits
    assert response.status_code == 503
    assert response.json() == {"detail": "cloud wipe unavailable"}
    assert response.headers["retry-after"] == str(PUBLIC_UNAVAILABLE_RETRY_AFTER)
    assert before <= set(cloud.table.rows)


def test_a_wipe_that_failed_part_way_does_not_invite_a_retry(cloud):
    """The writer row goes first, so a repeat could only answer 404."""
    cloud.table.fail("delete", "device", ServiceRequestError("down"))
    response = cloud.wipe()
    assert cloud.table.count("writer") == 0
    assert response.status_code == 503
    assert "retry-after" not in response.headers


def test_a_failed_last_seen_write_still_refreshes(cloud):
    cloud.table.fail("upsert", "device-seen", ServiceRequestError("down"))
    assert cloud.refresh().status_code == 200
    assert cloud.table.hits


def test_a_missing_table_is_not_a_missing_device(cloud):
    cloud.table.fail("get", "device", _missing_table())
    _assert_unavailable(cloud.refresh())
    _assert_unavailable(cloud.refresh())
    cloud.table.fault = None
    assert cloud.refresh().status_code == 200


def test_a_foreign_guard_refuses_a_refresh_with_503_until_it_expires(cloud):
    key = CredentialRegistry._pairing_scope_guard_key(cloud.writer.namespace, "scope")
    cloud.backend.write(GUARD, key, {"owner": "f" * 64, "expires_at": 1_060.0})
    _assert_unavailable(cloud.refresh())
    _assert_unavailable(cloud.refresh())
    cloud.clock.value = 1_061.0
    assert cloud.refresh().status_code == 200


def test_revoked_and_unknown_devices_still_get_the_same_404(cloud):
    assert cloud.revoke().status_code == 200
    revoked = cloud.refresh()
    assert revoked.status_code == 404
    assert "retry-after" not in revoked.headers
    for key in [key for key in cloud.table.rows if key.startswith("device:")]:
        del cloud.table.rows[key]
    unknown = cloud.refresh()
    assert (unknown.status_code, unknown.content) == (404, revoked.content)


def test_a_device_revoked_after_authentication_gets_404(cloud, monkeypatch):
    """The scope guard re-reads the device, which is what closes the race."""
    credentials = cloud.state.credentials
    issue = credentials.issue_reader_context_for_scope

    def revoked_first(*args, **kwargs):
        credentials.revoke_device(cloud.phone.credential_id)
        return issue(*args, **kwargs)

    monkeypatch.setattr(credentials, "issue_reader_context_for_scope", revoked_first)
    contexts = cloud.table.count("context")
    assert cloud.refresh().status_code == 404
    assert cloud.table.count("context") == contexts


def test_an_anonymous_caller_learns_nothing_from_the_503(cloud):
    """Known and unknown credentials answer alike while storage is down."""
    cloud.table.fail("get", "device", ServiceRequestError("down"))
    known = cloud.refresh()
    stranger = cloud.client.post(
        "/api/v1/context/refresh", headers={"X-Device-Credential": "e" * 64}
    )
    _assert_unavailable(stranger)
    assert (known.content, known.headers) == (stranger.content, stranger.headers)


def test_the_cause_is_logged_by_type_only(cloud, caplog):
    cloud.table.fail("get", "device", ServiceRequestError("secret-account.example"))
    with caplog.at_level(logging.WARNING, logger="wattracker.cloud.api"):
        cloud.refresh()
    assert "ServiceRequestError" in caplog.text
    assert "secret-account" not in caplog.text
    assert cloud.phone.credential_id not in caplog.text


def test_a_full_context_cache_is_retryable_until_contexts_expire(cloud):
    cloud.state.credentials._context_capacity = 1
    _assert_unavailable(cloud.refresh())
    cloud.clock.value += READER_CONTEXT_TTL_SECONDS + 1
    assert cloud.refresh().status_code == 200


def test_a_failed_activity_lookup_logs_its_cause(cloud, monkeypatch, caplog):
    assert cloud.annotate().status_code == 200

    def down(*_args):
        raise ServiceRequestError("secret-account.example")

    monkeypatch.setattr(cloud.state.store, "get", down)
    with caplog.at_level(logging.WARNING, logger="wattracker.cloud.api"):
        _assert_unavailable(cloud.edit())
    assert "ServiceRequestError" in caplog.text
    assert "secret-account" not in caplog.text


# ---------------------------------------------------------------------------
# A write whose outcome was unknown: committed, then the response was lost
# ---------------------------------------------------------------------------

LOST = ServiceResponseError("connection reset")


def test_retrying_an_edit_after_a_lost_response_queues_it_once(cloud):
    assert cloud.annotate().status_code == 200
    cloud.table.fail("create", EDIT_QUEUE_KIND, LOST, after=True)
    _assert_unavailable(cloud.edit())
    cloud.table.fault = None
    assert cloud.edit().json()["status"] == "pending"
    queue = cloud.backend.read(
        EDIT_QUEUE_KIND, edit_queue_key(cloud.writer.namespace, "scope")
    )
    assert [item["edit_id"] for item in queue["pending"]] == ["a" * 32]
    assert queue["settled"] == []


def test_retrying_a_revocation_after_a_lost_response_stays_revoked(cloud):
    cloud.table.fail("update", "device", LOST, after=True)
    _assert_unavailable(cloud.revoke())
    cloud.table.fault = None
    assert cloud.revoke().status_code == 200
    assert cloud.refresh().status_code == 404


@pytest.mark.parametrize("call, spent, made", [
    ("pair", "device-pairing", "device"), ("enroll", "invitation", "writer"),
])
def test_a_one_time_token_is_never_spent_twice(cloud, call, spent, made):
    """The safe side of unknown: the token may be lost, never reused."""
    before = cloud.table.count(made)
    cloud.table.fail("update", spent, LOST, after=True)
    _assert_unavailable(getattr(cloud, call)())
    cloud.table.fault = None
    assert getattr(cloud, call)().status_code == 404
    assert cloud.table.count(made) == before


# ---------------------------------------------------------------------------
# A write that committed, was sent again by the SDK, and met itself
# ---------------------------------------------------------------------------

KEY = "a" * 64


@pytest.fixture()
def raw():
    table = _Table()
    return AzureTableSecurityStateBackend(table), table


def _plain_row(table, kind, value, *, consumed=False):
    """A row as the version without the ``Attempt`` column writes it."""
    table.upsert_entity({
        "PartitionKey": "p", "RowKey": f"{kind}:{KEY}",
        "Payload": json.dumps(value), "Consumed": consumed,
    })


@pytest.mark.parametrize("call, op, kind", [
    ("refresh", "create", "nonce"),
    ("refresh", "create", "context"),
    ("refresh", "create", "context-index"),
    ("refresh", "update", GUARD),
    ("mint", "create", "device-pairing"),
    ("invite", "create", "invitation"),
    ("pair", "update", "device-pairing"),
    ("pair", "create", "device"),
    ("enroll", "update", "invitation"),
    ("enroll", "create", "writer"),
    ("annotate", "update", "device"),
    ("revoke", "update", "device"),
    ("admin_revoke", "update", "writer"),
])
def test_a_resent_write_still_succeeds(cloud, call, op, kind):
    cloud.table.resend(op, kind)
    response = getattr(cloud, call)()
    assert cloud.table.hits == 1
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("call, kind", [
    ("refresh", "context"), ("refresh", "context-index"), ("pair", "device"),
    ("enroll", "writer"), ("invite", "invitation"),
])
def test_a_taken_random_id_is_retryable(cloud, monkeypatch, call, kind):
    create = cloud.backend.create
    monkeypatch.setattr(
        cloud.backend, "create",
        lambda row_kind, *args: row_kind != kind and create(row_kind, *args),
    )
    _assert_unavailable(getattr(cloud, call)())


@pytest.mark.parametrize("call, spent, made", [
    ("pair", "device-pairing", "device"), ("enroll", "invitation", "writer"),
])
def test_a_resent_spend_buys_exactly_one_credential(cloud, call, spent, made):
    before = cloud.table.count(made)
    cloud.table.resend("update", spent)
    assert getattr(cloud, call)().status_code == 200
    assert getattr(cloud, call)().status_code == 404
    assert cloud.table.count(made) == before + 1


@pytest.mark.parametrize("call, op, kind", [
    ("refresh", "create", "nonce"),
    ("pair", "update", "device-pairing"),
    ("enroll", "update", "invitation"),
    ("enroll", "create", "writer"),
])
def test_an_unreadable_conflict_is_unavailable(cloud, call, op, kind):
    """Neither our own write nor somebody else's: nobody can tell yet."""
    table = cloud.table
    table.resend(op, kind, then=lambda: table.fail(
        "get", kind, ServiceRequestError("down")
    ))
    _assert_unavailable(getattr(cloud, call)())
    assert table.hits


def test_a_resent_replay_claim_is_accepted_once(cloud):
    cloud.table.resend("create", "nonce")
    assert cloud.refresh(nonce="sent-once").status_code == 200
    assert cloud.refresh(nonce="sent-once").status_code == 404


def _claim(backend, now=1_000.0):
    return backend.claim_replay("nonce", KEY, expires_at=now + 600, now=now)


@pytest.mark.parametrize("old_row", [True, False])
def test_an_expired_claim_is_replaced_once(raw, old_row):
    backend, table = raw
    if old_row:
        _plain_row(table, "nonce", {"expires_at": 1_000.0})
    else:
        assert _claim(backend, now=400.0)
    table.resend("update", "nonce")
    assert _claim(backend) is True
    assert table.hits == 1
    assert _claim(backend) is False


@pytest.mark.parametrize("old_version", [True, False])
def test_only_one_claimant_replaces_an_expired_claim(raw, old_version):
    backend, table = raw
    assert _claim(backend, now=400.0)
    won = []
    table.before_update = lambda: won.append(
        _plain_row(table, "nonce", {"expires_at": 1_600.0}) is None
        if old_version else _claim(backend)
    )
    assert _claim(backend) is False
    assert won == [True]


def test_an_unreadable_replacement_conflict_is_unavailable(raw):
    backend, table = raw
    _plain_row(table, "nonce", {"expires_at": 1_000.0})
    table.resend("update", "nonce", then=lambda: table.fail(
        "get", "nonce", ServiceRequestError("down")
    ))
    with pytest.raises(SecurityStateUnavailable):
        _claim(backend)


def test_a_live_claim_from_the_old_version_is_still_a_replay(raw):
    backend, table = raw
    _plain_row(table, "nonce", {"expires_at": 1_600.0})
    assert _claim(backend) is False


@pytest.mark.parametrize("old_version", [True, False])
def test_a_token_somebody_else_spent_stays_spent(raw, old_version):
    backend, table = raw
    value = {"expires_at": 2_000.0}
    assert backend.create("invitation", KEY, value)
    won = []
    table.before_update = lambda: won.append(
        _plain_row(table, "invitation", value, consumed=True) is None
        if old_version
        else backend.consume("invitation", KEY, now=1_000.0) == value
    )
    assert backend.consume("invitation", KEY, now=1_000.0) is None
    assert won == [True]


@pytest.mark.parametrize("old_row", [True, False])
def test_an_existing_row_is_not_taken_for_a_new_one(raw, old_row):
    backend, table = raw
    if old_row:
        _plain_row(table, "writer", {"n": 1})
    else:
        assert backend.create("writer", KEY, {"n": 1})
    assert backend.create("writer", KEY, {"n": 1}) is False


def _charge(backend, amount, ceiling=10):
    return backend.charge_counter(
        "quota-counter", KEY, day="2027-01-01", amount=amount, ceiling=ceiling,
        expires_at=2_000.0, now=1_000.0,
    )


@pytest.mark.parametrize("charged_before", [False, True])
def test_a_resent_charge_counts_once(raw, charged_before):
    """Counted twice, it would also refuse the charge that just fitted."""
    backend, table = raw
    if charged_before:
        assert _charge(backend, 4) == 4
    table.resend("update" if charged_before else "create", "quota-counter")
    amount = 6 if charged_before else 10
    assert _charge(backend, amount) == 10
    assert table.hits == 1
    assert backend.read("quota-counter", KEY)["value"] == 10
    assert _charge(backend, 1) is None


def test_a_charge_that_lost_the_race_is_added_to_the_winner(raw):
    backend, table = raw
    assert _charge(backend, 1) == 1
    table.before_update = lambda: _charge(backend, 2)
    assert _charge(backend, 4) == 7


@pytest.mark.parametrize("existing", [False, True])
def test_a_resent_update_is_applied_once(raw, existing):
    backend, table = raw

    def add_one(value):
        return {"n": (value or {"n": 0})["n"] + 1}

    if existing:
        _plain_row(table, "edit-queue", {"n": 1})
    table.resend("update" if existing else "create", "edit-queue")
    expected = {"n": 2 if existing else 1}
    assert backend.update("edit-queue", KEY, add_one) == expected
    assert backend.read("edit-queue", KEY) == expected
    table.before_update = lambda: backend.update("edit-queue", KEY, add_one)
    assert backend.update("edit-queue", KEY, add_one)["n"] == expected["n"] + 2


def test_a_revocation_between_a_grant_and_its_resend_wins(cloud):
    credentials, phone = cloud.state.credentials, cloud.phone.credential_id
    cloud.table.resend("update", "device", then=lambda: credentials.revoke_device(phone))
    assert cloud.annotate().status_code == 404
    assert cloud.table.hits == 1
    assert credentials.resolve_device(phone) is None
    assert cloud.refresh().status_code == 404


# ---------------------------------------------------------------------------
# The backend on its own
# ---------------------------------------------------------------------------


def test_every_backend_method_chains_the_sdk_error():
    table = _Table()
    backend = AzureTableSecurityStateBackend(table)
    key = "a" * 64
    down = ServiceRequestError("down")
    calls = {
        "create": lambda: backend.create("context", key, {}),
        "upsert": lambda: backend.write("context", key, {}),
        "delete": lambda: backend.delete("context", key),
        "query": lambda: backend.iter_records("context", limit=5),
        "get": lambda: backend.read("context", key),
    }
    more = [
        ("get", "context", lambda: backend.update("context", key, lambda _: {})),
        ("get", "context", lambda: backend.consume("context", key, now=0)),
        ("create", "context", lambda: backend.claim_replay(
            "context", key, expires_at=1, now=0)),
        ("create", "context", lambda: backend.charge_counter(
            "context", key, day="2027-01-01", amount=1, ceiling=2,
            expires_at=1, now=0)),
        ("upsert", "health", lambda: backend.verify_access(writable=True)),
    ]
    for op, kind, call in [(op, "context", call) for op, call in calls.items()] + more:
        table.fail(op, kind, down)
        with pytest.raises(SecurityStateUnavailable) as caught:
            call()
        assert caught.value.__cause__ is down
    table.fail("delete", "wipe-probe", down)
    assert backend.can_delete() is False

    def refuse(**_kwargs):
        raise down

    table.query_entities = refuse
    with pytest.raises(SecurityStateUnavailable) as caught:
        backend.verify_access(writable=False)
    assert caught.value.__cause__ is down


def test_a_missing_table_never_reads_as_an_absent_row(raw):
    backend, table = raw
    table.fail("get", "kill-switch", _missing_table())
    # An absent kill-switch row means "enabled", so this must not read as one.
    with pytest.raises(KillSwitchUnavailable):
        DurableKillSwitch(backend).state()

    def refuse(**_kwargs):
        raise _missing_table()

    table.query_entities = refuse
    with pytest.raises(RuntimeError, match="security state table is missing"):
        backend.verify_access(writable=False)


def test_a_row_without_an_etag_is_unavailable_not_overwritten(cloud):
    cloud.table.drop_etag = True
    rows = {k: v for k, v in cloud.table.rows.items() if k.startswith("device:")}
    _assert_unavailable(cloud.annotate())
    assert rows == {k: v for k, v in cloud.table.rows.items() if k.startswith("device:")}


def test_malformed_input_and_rows_are_not_relabelled_as_an_outage():
    table = _Table()
    backend = AzureTableSecurityStateBackend(table)
    with pytest.raises(ValueError):
        backend.read("context", "not-a-key")
    table.rows["context:" + "a" * 64] = {"Payload": "not json", "etag": "1"}
    with pytest.raises(ValueError):
        backend.read("context", "a" * 64)


def test_azure_core_stays_optional(monkeypatch):
    """No import at module load, and an unrelated error passes through as is."""
    subprocess.run([sys.executable, "-c", (
        "import sys, wattracker.cloud.security, wattracker.cloud.client;"
        "sys.exit(any(m.split('.')[0] == 'azure' for m in sys.modules))"
    )], check=True, timeout=60)
    monkeypatch.setitem(sys.modules, "azure.core.exceptions", None)
    table = _Table()
    boom = OSError("boom")
    table.fail("get", "context", boom)
    with pytest.raises(OSError) as caught:
        AzureTableSecurityStateBackend(table).read("context", "a" * 64)
    assert caught.value is boom
