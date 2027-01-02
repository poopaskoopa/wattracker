"""Opt-in local sync client.

The client is deliberately transport-injected.  A normal Wattracker process
can keep using its local SQLite database without importing this module or
opening a socket.  When enabled, callers provide a private key obtained from
the OS secure store and a read-only snapshot path; the client never persists
that key or exposes storage credentials. Snapshot publication acknowledgements
are kept in the local database so failed pushes can resume safely.
"""
from __future__ import annotations

import json
import inspect
import logging
import math
import re
import secrets
import socket
import ssl
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional
from urllib.parse import urlsplit
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from .models import SyncBatch
from .security import canonical_request, digest_body, sign_request, sign_request_ed25519
from .snapshot import (
    clear_snapshot_publication,
    commit_snapshot_batch,
    snapshot_batch,
    snapshot_counts,
    SnapshotError,
)

SYNC_PATH = "/api/v1/sync/batches"
ENROLLMENT_PATH = "/api/v1/enrollment/complete"
PAIRING_CODE_PATH = "/api/v1/devices/pairing-codes"
DEVICES_PATH = "/api/v1/devices"
WIPE_PATH = "/api/v1/account/wipe"
EDIT_PULL_PATH = "/api/v1/edits/pull"
EDIT_ACK_PATH = "/api/v1/edits/ack"
PAIRING_IDEMPOTENCY_KEY = "device-pairing-code"
DEVICE_LIST_IDEMPOTENCY_KEY = "device-list"
DEVICE_REVOKE_IDEMPOTENCY_KEY = "device-revoke"
DEVICE_CAPABILITIES_IDEMPOTENCY_KEY = "device-capabilities"
WIPE_IDEMPOTENCY_KEY = "account-wipe"
EDIT_PULL_IDEMPOTENCY_KEY = "edit-pull"
EDIT_ACK_IDEMPOTENCY_KEY = "edit-ack"
OFFLINE_MESSAGE = "Cloud sync offline — local data and features are unaffected."
SYNC_ENDPOINT_NOT_CONFIGURED = "Cloud sync endpoint is not configured."
UPLOAD_TIMEOUT_MESSAGE = "Cloud upload timed out; will retry."
DEFAULT_HTTP_TIMEOUT = 30.0
DEFAULT_POST_TIMEOUT = 90.0
MAX_RESPONSE_BYTES = 1 * 1024 * 1024
# Cloudflare refuses urllib's default "Python-urllib/3.x" (error 1010).
USER_AGENT = "wattracker-desktop"
_TRANSPORT_ERROR_KEY = "_transport_error"
_TRANSPORT_TIMEOUT = "timeout"
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,256}$")
_CREDENTIAL_ID_RE = re.compile(r"^[0-9a-f]{64}$")
_NAMESPACE_RE = re.compile(r"^[0-9a-f]{64}$")
_PUBLIC_KEY_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_EDIT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_EDIT_FIELDS = frozenset({"edit_id", "activity_id", "rpe", "base_rpe", "created_at"})
_EDIT_ACK_STATUSES = frozenset({"applied", "conflict", "rejected"})

_log = logging.getLogger(__name__)


class CloudEnrollmentError(ValueError):
    """Enrollment failed before a credential could be stored."""


class CloudEditsNotSupported(CloudEnrollmentError):
    """The configured cloud deployment does not expose the edit endpoint yet."""


@dataclass(frozen=True)
class PulledEdit:
    """Validated, allowlisted edit fields returned by the cloud."""

    edit_id: str
    activity_id: int
    rpe: int
    base_rpe: Optional[int]
    created_at: float

    def ack(self, status: str) -> dict[str, str]:
        return {"edit_id": self.edit_id, "status": status}


class _NoRedirect(HTTPRedirectHandler):
    """Never forward signed cloud headers to a redirect target."""

    def redirect_request(self, req, fp, code, msg, headers, new_url):
        del req, fp, code, msg, headers, new_url
        return None


def validate_cloud_endpoint(endpoint: str) -> str:
    """Validate and normalize a cloud base URL at the trust boundary."""
    if not isinstance(endpoint, str) or not endpoint or len(endpoint) > 2048:
        raise ValueError("cloud endpoint must be an absolute HTTPS URL")
    if any(
        char.isspace()
        or char == "\\"
        or ord(char) < 0x20
        or ord(char) == 0x7f
        for char in endpoint
    ):
        raise ValueError("cloud endpoint contains control characters")
    parsed = urlsplit(endpoint)
    try:
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("cloud endpoint is invalid") from exc
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or not hostname
        or not hostname.isascii()
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("cloud endpoint must be an absolute HTTPS URL")
    return endpoint.rstrip("/")


def _validate_invitation(invitation: str) -> str:
    if not isinstance(invitation, str) or not _TOKEN_RE.fullmatch(invitation):
        raise CloudEnrollmentError("invalid enrollment invitation")
    return invitation


def _validate_public_key_hex(public_key: str) -> bytes:
    if not isinstance(public_key, str) or not _PUBLIC_KEY_RE.fullmatch(public_key):
        raise CloudEnrollmentError("invalid enrollment public key")
    return bytes.fromhex(public_key)


def _is_timeout_error(error: BaseException) -> bool:
    """Recognize socket timeouts without exposing exception text to callers."""
    seen: set[int] = set()
    current: Optional[BaseException] = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (TimeoutError, socket.timeout)):
            return True
        if isinstance(current, URLError):
            reason = current.reason
            current = reason if isinstance(reason, BaseException) else None
            continue
        current = current.__cause__ or current.__context__
    return False


@dataclass(frozen=True)
class SyncCredentials:
    credential_id: str
    subscription_key: str
    signing_key: bytes
    namespace: str
    signer: Optional[Callable[[bytes, bytes], str]] = None
    signature_algorithm: str = "hmac-sha256"

    def __post_init__(self) -> None:
        if not self.credential_id or not self.subscription_key or not self.signing_key or not self.namespace:
            raise ValueError("complete sync credentials are required")
        if self.signature_algorithm not in {"hmac-sha256", "ed25519"}:
            raise ValueError("unsupported signature algorithm")


@dataclass(frozen=True)
class SyncResult:
    ok: bool
    status_code: Optional[int]
    detail: str
    revision: Optional[int] = None
    replayed: bool = False


@dataclass(frozen=True)
class EnrollmentResult:
    credentials: SyncCredentials
    sync_endpoint: str


def https_transport(
    *,
    client_certificate: Optional[str] = None,
    client_key: Optional[str] = None,
    ca_file: Optional[str] = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT,
    post_timeout: float = DEFAULT_POST_TIMEOUT,
) -> Callable[
    [str, Mapping[str, str], bytes], tuple[int, bytes, Mapping[str, str]],
]:
    """Create a strict HTTPS/mTLS transport for an enabled desktop worker.

    Certificate verification remains enabled; there is no insecure HTTP or
    ``verify=False`` fallback.  The key paths are deployment-managed secure
    material and are never serialized into a request or log message.
    """
    if (client_certificate is None) != (client_key is None):
        raise ValueError("client certificate and key must be configured together")
    context = ssl.create_default_context(cafile=ca_file)
    if client_certificate is not None and client_key is not None:
        context.load_cert_chain(client_certificate, client_key)
    opener = build_opener(_NoRedirect, HTTPSHandler(context=context))

    def send(
        url: str, headers: Mapping[str, str], body: bytes, method: str = "POST",
    ) -> tuple[int, bytes, Mapping[str, str]]:
        validate_cloud_endpoint(url.rsplit("/api/v1/", 1)[0])
        method = method.upper()
        if method not in {"GET", "POST"}:
            raise ValueError("unsupported cloud method")
        request = Request(
            url,
            data=None if method == "GET" else body,
            headers={"User-Agent": USER_AGENT, **headers},
            method=method,
        )
        try:
            request_timeout = post_timeout if method == "POST" else timeout
            response = opener.open(request, timeout=request_timeout)
        except HTTPError as exc:
            response_headers = dict(exc.headers.items()) if exc.headers else {}
            return exc.code, exc.read(MAX_RESPONSE_BYTES), response_headers
        with response:
            response_headers = getattr(response, "headers", {}) or {}
            return (
                int(response.status), response.read(MAX_RESPONSE_BYTES),
                dict(response_headers.items()),
            )

    send.supports_method = True  # type: ignore[attr-defined]
    return send


class CloudSyncClient:
    """Sign and send bounded batches through an injected HTTPS transport."""

    def __init__(
        self,
        endpoint: str,
        credentials: Optional[SyncCredentials] = None,
        *,
        sync_endpoint: Optional[str] = None,
        transport: Optional[
            Callable[
                [str, Mapping[str, str], bytes],
                tuple[int, bytes] | tuple[int, bytes, Mapping[str, str]],
            ]
        ] = None,
        mtls_headers: Optional[Mapping[str, str]] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.read_endpoint = validate_cloud_endpoint(endpoint)
        self.sync_endpoint = (
            None if sync_endpoint is None else validate_cloud_endpoint(sync_endpoint)
        )
        self.credentials = credentials
        self.transport = transport
        self.mtls_headers = dict(mtls_headers or {})
        self.clock = clock
        self.last_retry_after_seconds: Optional[int] = None
        self._transport_accepts_method = bool(
            getattr(self.transport, "supports_method", False)
        )
        if self.transport is not None and not self._transport_accepts_method:
            try:
                signature = inspect.signature(self.transport)
                parameters = tuple(signature.parameters.values())
                self._transport_accepts_method = (
                    any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in parameters)
                    or len(parameters) >= 4
                )
            except (TypeError, ValueError):
                self._transport_accepts_method = False

    def _request(
        self, method: str, path: str, body: bytes,
        *, headers: Optional[Mapping[str, str]] = None,
    ) -> tuple[Optional[int], dict[str, Any]]:
        self.last_retry_after_seconds = None
        if self.transport is None:
            return None, {}
        request_headers = {"Content-Length": str(len(body))}
        if body:
            request_headers["Content-Type"] = "application/json"
        request_headers.update(self.mtls_headers)
        request_headers.update(headers or {})
        endpoint = (
            self.sync_endpoint
            if path.startswith("/api/v1/sync/")
            else self.read_endpoint
        )
        if endpoint is None:
            return None, {}
        try:
            if self._transport_accepts_method:
                response = self.transport(
                    endpoint + path, request_headers, body, method,
                )
            else:
                response = self.transport(
                    endpoint + path, request_headers, body,
                )
        except Exception as exc:
            if _is_timeout_error(exc):
                return None, {_TRANSPORT_ERROR_KEY: _TRANSPORT_TIMEOUT}
            return None, {}
        if not isinstance(response, tuple) or len(response) not in (2, 3):
            return None, {}
        status, response_body = response[:2]
        response_headers = response[2] if len(response) == 3 else {}
        try:
            payload = json.loads(response_body.decode("utf-8"))
            if not isinstance(payload, dict):
                payload = {}
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            payload = {}
        try:
            status_code = int(status)
        except (TypeError, ValueError):
            return None, {}
        if status_code in (429, 503) and isinstance(response_headers, Mapping):
            retry_after = next(
                (value for name, value in response_headers.items()
                 if isinstance(name, str) and name.lower() == "retry-after"),
                None,
            )
            if (
                isinstance(retry_after, str)
                and retry_after.isascii()
                and retry_after.isdigit()
                and len(retry_after) <= 6
            ):
                # A spent quota can last the day; an outage should not.
                self.last_retry_after_seconds = min(
                    int(retry_after), 86_400 if status_code == 429 else 3_600,
                )
        return status_code, payload

    @classmethod
    def enroll(
        cls,
        endpoint: str,
        invitation: str,
        *,
        transport: Optional[
            Callable[..., tuple[int, bytes] | tuple[int, bytes, Mapping[str, str]]]
        ] = None,
        mtls_headers: Optional[Mapping[str, str]] = None,
        clock: Callable[[], float] = time.time,
    ) -> EnrollmentResult:
        """Complete an invitation and return private material for keyring storage."""
        endpoint = validate_cloud_endpoint(endpoint)
        invitation = _validate_invitation(invitation)
        try:
            from .security import generate_signing_keypair
            private_key, public_key = generate_signing_keypair()
        except Exception as exc:
            raise CloudEnrollmentError("cloud signing crypto is unavailable") from exc
        client = cls(
            endpoint, transport=transport, mtls_headers=mtls_headers, clock=clock,
        )
        body = json.dumps(
            {"invitation": invitation, "public_key": public_key.hex()},
            sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
        status, payload = client._request("POST", ENROLLMENT_PATH, body)
        if status != 200:
            raise CloudEnrollmentError("cloud enrollment failed")
        credential_id = payload.get("credential")
        subscription = payload.get("subscription_key")
        namespace = payload.get("signing_namespace")
        sync_endpoint_value = payload.get("sync_endpoint")
        algorithm = payload.get("signature_algorithm", "ed25519")
        if (
            not isinstance(credential_id, str)
            or not _CREDENTIAL_ID_RE.fullmatch(credential_id)
            or not isinstance(subscription, str)
            or not subscription
            or len(subscription) > 512
            or any(ord(char) < 0x21 or ord(char) > 0x7e for char in subscription)
            or not isinstance(namespace, str)
            or not _NAMESPACE_RE.fullmatch(namespace)
            or not isinstance(sync_endpoint_value, str)
            or algorithm != "ed25519"
        ):
            raise CloudEnrollmentError("cloud enrollment response is invalid")
        try:
            sync_endpoint = validate_cloud_endpoint(sync_endpoint_value)
        except ValueError as exc:
            raise CloudEnrollmentError("cloud enrollment response is invalid") from exc
        return EnrollmentResult(
            credentials=SyncCredentials(
                credential_id=credential_id,
                subscription_key=subscription,
                signing_key=private_key,
                namespace=namespace,
                signature_algorithm="ed25519",
            ),
            sync_endpoint=sync_endpoint,
        )

    def _signed_headers(
        self, method: str, path: str, body: bytes,
        *, idempotency_key: str, revision: int,
    ) -> dict[str, str]:
        credentials = self.credentials
        if credentials is None:
            raise CloudEnrollmentError("cloud credentials are unavailable")
        timestamp = int(self.clock())
        nonce = secrets.token_urlsafe(24)
        canonical = canonical_request(
            method, path, credentials.namespace, timestamp, nonce,
            digest_body(body), idempotency_key, str(revision),
        )
        if credentials.signer is not None:
            signature = credentials.signer(credentials.signing_key, canonical)
        elif credentials.signature_algorithm == "ed25519":
            signature = sign_request_ed25519(credentials.signing_key, canonical)
        else:
            signature = sign_request(credentials.signing_key, canonical)
        return {
            "Authorization": "Writer " + credentials.credential_id,
            "Content-Length": str(len(body)),
            "Ocp-Apim-Subscription-Key": credentials.subscription_key,
            "X-Writer-Credential": credentials.credential_id,
            "X-Writer-Timestamp": str(timestamp),
            "X-Writer-Nonce": nonce,
            "X-Writer-Idempotency-Key": idempotency_key,
            "X-Writer-Revision": str(revision),
            "X-Writer-Signature": signature,
        }

    def push(self, batch: SyncBatch, *, namespace: Optional[str] = None) -> SyncResult:
        # A namespace supplied at construction is the server-issued signing
        # context.  The optional argument only preserves compatibility with
        # callers written before enrollment returned that context; it can
        # never override the bound value.
        del namespace  # Compatibility argument; the enrolled binding wins.
        if self.credentials is None:
            return SyncResult(False, None, OFFLINE_MESSAGE)
        if self.sync_endpoint is None:
            return SyncResult(False, None, SYNC_ENDPOINT_NOT_CONFIGURED)
        signing_namespace = self.credentials.namespace
        raw = json.dumps(
            {
                "batch_id": batch.batch_id,
                "revision": batch.revision,
                "objects": [item.wire() for item in batch.objects],
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        try:
            headers = self._signed_headers(
                "POST", SYNC_PATH, raw,
                idempotency_key=batch.batch_id, revision=batch.revision,
            )
        except Exception:
            return SyncResult(False, None, OFFLINE_MESSAGE)
        status, payload = self._request("POST", SYNC_PATH, raw, headers=headers)
        if status is None:
            detail = (
                UPLOAD_TIMEOUT_MESSAGE
                if payload.get(_TRANSPORT_ERROR_KEY) == _TRANSPORT_TIMEOUT
                else OFFLINE_MESSAGE
            )
            return SyncResult(False, None, detail)
        if status in (200, 201):
            return SyncResult(
                True, status, "ok", payload.get("revision"), bool(payload.get("replayed"))
            )
        if status in (401, 403, 404, 409, 413, 429, 503):
            return SyncResult(False, status, str(payload.get("detail") or OFFLINE_MESSAGE))
        return SyncResult(False, status, OFFLINE_MESSAGE)

    def mint_pairing_code(self) -> dict[str, Any]:
        """Mint a pairing code using the fixed signed writer envelope."""
        headers = self._signed_headers(
            "POST", PAIRING_CODE_PATH, b"",
            idempotency_key=PAIRING_IDEMPOTENCY_KEY, revision=0,
        )
        status, payload = self._request("POST", PAIRING_CODE_PATH, b"", headers=headers)
        if status not in (200, 201) or not isinstance(payload.get("pairing_code"), str):
            raise CloudEnrollmentError("pairing code request failed")
        result = {"pairing_code": payload["pairing_code"]}
        for key in ("expires_at", "expires_in"):
            value = payload.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                result[key] = value
        return result

    @staticmethod
    def _pulled_edit(value: object) -> Optional[PulledEdit]:
        if not isinstance(value, dict) or set(value) != _EDIT_FIELDS:
            return None
        edit_id = value.get("edit_id")
        activity_id = value.get("activity_id")
        rpe = value.get("rpe")
        base_rpe = value.get("base_rpe")
        created_at = value.get("created_at")
        try:
            created_timestamp = float(created_at)
        except (OverflowError, TypeError, ValueError):
            return None
        if (
            not isinstance(edit_id, str) or _EDIT_ID_RE.fullmatch(edit_id) is None
            or type(activity_id) is not int or not 1 <= activity_id <= 2**53 - 1
            or type(rpe) is not int or not 1 <= rpe <= 10
            or (base_rpe is not None and (
                type(base_rpe) is not int or not 1 <= base_rpe <= 10
            ))
            or base_rpe == rpe
            or isinstance(created_at, bool)
            or not isinstance(created_at, (int, float))
            or not math.isfinite(created_timestamp)
            or created_timestamp < 0
        ):
            return None
        return PulledEdit(
            edit_id=edit_id,
            activity_id=activity_id,
            rpe=rpe,
            base_rpe=base_rpe,
            created_at=created_timestamp,
        )

    def pull_edits(self) -> list[PulledEdit]:
        """Pull pending RPE edits, keeping only S2's strict wire shape."""
        body = b""
        headers = self._signed_headers(
            "POST", EDIT_PULL_PATH, body,
            idempotency_key=EDIT_PULL_IDEMPOTENCY_KEY, revision=0,
        )
        status, payload = self._request("POST", EDIT_PULL_PATH, body, headers=headers)
        if status == 404:
            raise CloudEditsNotSupported("cloud RPE edits are not available")
        if (
            status != 200 or set(payload) != {"edits"}
            or not isinstance(payload.get("edits"), list)
            or len(payload["edits"]) > 50
        ):
            raise CloudEnrollmentError("cloud RPE edits request failed")
        edits: list[PulledEdit] = []
        seen: set[str] = set()
        for value in payload["edits"]:
            edit = self._pulled_edit(value)
            if edit is None or edit.edit_id in seen:
                _log.warning("cloud RPE pull discarded malformed entry")
                continue
            seen.add(edit.edit_id)
            edits.append(edit)
        return edits

    def ack_edits(self, results: list[dict[str, str]]) -> bool:
        """Acknowledge validated edit outcomes; a stale ack may settle zero rows."""
        if not isinstance(results, list) or len(results) > 50:
            return False
        seen: set[str] = set()
        for item in results:
            if (
                not isinstance(item, dict) or set(item) != {"edit_id", "status"}
                or not isinstance(item.get("edit_id"), str)
                or _EDIT_ID_RE.fullmatch(item["edit_id"]) is None
                or item["edit_id"] in seen
                or not isinstance(item.get("status"), str)
                or item["status"] not in _EDIT_ACK_STATUSES
            ):
                return False
            seen.add(item["edit_id"])
        body = json.dumps(
            {"results": results}, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
        headers = self._signed_headers(
            "POST", EDIT_ACK_PATH, body,
            idempotency_key=EDIT_ACK_IDEMPOTENCY_KEY, revision=0,
        )
        status, payload = self._request("POST", EDIT_ACK_PATH, body, headers=headers)
        acked = payload.get("acked")
        return (
            status == 200
            and set(payload) == {"acked"}
            and type(acked) is int
            and 0 <= acked <= len(results)
        )

    def list_devices(self) -> list[dict[str, Any]]:
        """List allowlisted device metadata; response secrets are discarded."""
        headers = self._signed_headers(
            "GET", DEVICES_PATH, b"",
            idempotency_key=DEVICE_LIST_IDEMPOTENCY_KEY, revision=0,
        )
        status, payload = self._request("GET", DEVICES_PATH, b"", headers=headers)
        if status != 200 or not isinstance(payload.get("devices"), list):
            raise CloudEnrollmentError("device listing request failed")
        allowed = {
            "credential_id", "label", "capabilities", "created_at",
            "last_seen_at", "revoked", "self",
        }
        devices: list[dict[str, Any]] = []
        for device in payload["devices"]:
            if not isinstance(device, dict):
                continue
            safe = {key: device[key] for key in allowed if key in device}
            credential_id = safe.get("credential_id")
            if not isinstance(credential_id, str) or not _CREDENTIAL_ID_RE.fullmatch(credential_id):
                continue
            devices.append(safe)
        return devices

    def revoke_device(self, credential_id: str) -> bool:
        """Revoke one device by its server-issued opaque credential id."""
        if not isinstance(credential_id, str) or not _CREDENTIAL_ID_RE.fullmatch(credential_id):
            raise ValueError("credential_id is invalid")
        path = DEVICES_PATH + "/" + credential_id + "/revoke"
        headers = self._signed_headers(
            "POST", path, b"",
            idempotency_key=DEVICE_REVOKE_IDEMPOTENCY_KEY, revision=0,
        )
        status, payload = self._request("POST", path, b"", headers=headers)
        return status == 200 and payload.get("revoked") is True

    def set_device_capabilities(self, credential_id: str, annotate: bool) -> frozenset[str]:
        """Set one phone's annotation grant using a signed writer request."""
        if not isinstance(credential_id, str) or not _CREDENTIAL_ID_RE.fullmatch(credential_id):
            raise ValueError("credential_id is invalid")
        if type(annotate) is not bool:
            raise ValueError("annotate must be a boolean")
        path = DEVICES_PATH + "/" + credential_id + "/capabilities"
        body = json.dumps({"annotate": annotate}, separators=(",", ":")).encode()
        headers = self._signed_headers(
            "POST", path, body,
            idempotency_key=DEVICE_CAPABILITIES_IDEMPOTENCY_KEY, revision=0,
        )
        status, payload = self._request("POST", path, body, headers=headers)
        expected = frozenset({"read", "annotate"} if annotate else {"read"})
        values = payload.get("capabilities")
        if (
            status != 200 or set(payload) != {"credential_id", "capabilities"}
            or payload.get("credential_id") != credential_id
            or not isinstance(values, list)
            or any(not isinstance(value, str) or value not in {"read", "write", "annotate"} for value in values)
            or len(values) != len(set(values)) or frozenset(values) != expected
        ):
            raise CloudEnrollmentError("device capabilities request failed")
        return expected

    def wipe_scope(self) -> Optional[bool]:
        """Request one irreversible wipe without retrying an ambiguous result.

        ``True`` is an acknowledged wipe, ``False`` is a definitive 404, and
        ``None`` means the client cannot tell whether the request reached the
        server.  The caller must not blindly repeat ``None``.
        """
        try:
            headers = self._signed_headers(
                "POST", WIPE_PATH, b"",
                idempotency_key=WIPE_IDEMPOTENCY_KEY, revision=0,
            )
        except Exception:
            return None
        status, payload = self._request("POST", WIPE_PATH, b"", headers=headers)
        if status == 200 and payload.get("wiped") is True:
            return True
        if status == 404:
            return False
        return None


    def push_snapshot(
        self,
        path: str,
        user_id: int,
        *,
        limit: int = 1_000,
        include_streams: bool = False,
        include_derived: bool = True,
        republish: bool = False,
        derived_first: bool = False,
        should_continue: Optional[Callable[[], bool]] = None,
    ) -> list[SyncResult]:
        """Upload resumable local deltas, acknowledging each successful page."""
        if should_continue is not None and not should_continue():
            return []
        if self.credentials is None:
            return [SyncResult(False, None, OFFLINE_MESSAGE)]
        if self.sync_endpoint is None:
            return [SyncResult(False, None, SYNC_ENDPOINT_NOT_CONFIGURED)]
        if republish:
            if self.transport is None:
                return [SyncResult(False, None, OFFLINE_MESSAGE)]
            try:
                clear_snapshot_publication(
                    path, user_id, reject_pending=True,
                )
            except SnapshotError as exc:
                return [SyncResult(False, None, str(exc))]
        results: list[SyncResult] = []
        while True:
            if should_continue is not None and not should_continue():
                return results
            batch = build_snapshot_batch(
                path, user_id, limit=limit,
                include_streams=include_streams,
                include_derived=include_derived,
                derived_first=derived_first,
            )
            if batch is None:
                return results
            if should_continue is not None and not should_continue():
                return results
            result = self.push(batch)
            results.append(result)
            if not result.ok:
                return results
            commit_snapshot_batch(path, user_id, batch)


def local_snapshot_status(path: str, user_id: int) -> dict[str, Any]:
    """Read integrity counts without taking a write connection or changing DB state."""
    try:
        return {"ok": True, "counts": snapshot_counts(path, user_id)}
    except Exception:
        return {"ok": False, "detail": OFFLINE_MESSAGE}


def build_snapshot_batch(
    path: str,
    user_id: int,
    *,
    batch_id: Optional[str] = None,
    revision: Optional[int] = None,
    limit: int = 1_000,
    include_streams: bool = False,
    include_derived: bool = True,
    derived_first: bool = False,
    offset: int = 0,
    previously_published: Optional[Mapping[str, Mapping[str, object]]] = None,
    complete: Optional[bool] = None,
    republish: bool = False,
) -> Optional[SyncBatch]:
    """Convenience seam used by an opt-in background sync worker."""
    return snapshot_batch(
        path,
        user_id,
        batch_id=batch_id,
        revision=revision,
        limit=limit,
        include_streams=include_streams,
        include_derived=include_derived,
        derived_first=derived_first,
        offset=offset,
        previously_published=previously_published,
        complete=complete,
        republish=republish,
    )
