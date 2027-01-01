"""OS-secure storage for opt-in cloud credentials.

There is no plaintext-file fallback. If the platform keychain is unavailable,
cloud synchronization remains offline while the local app continues normally.
Tests can inject a memory backend without touching a developer keychain.
"""
from __future__ import annotations

import base64
import hmac
import json
import secrets
import threading
from dataclasses import dataclass, field
from typing import Optional, Protocol

from .client import SyncCredentials
from .security import INSTALLATION_ID_BYTES, new_installation_id
from ..credstore import _keyring

SERVICE = "wattracker.cloud"
_INSTALLATION_ACCOUNT = "installation-id"
_WRITER_ACCOUNT = "writer-credentials"
_PROBE_ACCOUNT = "credential-probe"
_PROBE_LOCK = threading.Lock()


class CloudCredentialUnavailable(RuntimeError):
    """Secure credential storage is unavailable; cloud stays disabled."""


class SecretBackend(Protocol):
    def get(self, account: str) -> Optional[str]: ...
    def set(self, account: str, value: str) -> None: ...
    def delete(self, account: str) -> None: ...


class KeyringBackend:
    """Adapter around the OS keychain through the optional keyring package."""

    def __init__(self, service: str = SERVICE) -> None:
        self.service = service
        keyring = _keyring()
        if keyring is None:
            raise CloudCredentialUnavailable("OS secure storage is unavailable")
        self._keyring = keyring

    def get(self, account: str) -> Optional[str]:
        try:
            return self._keyring.get_password(self.service, account)
        except Exception as exc:
            raise CloudCredentialUnavailable("OS secure storage is unavailable") from exc

    def set(self, account: str, value: str) -> None:
        try:
            self._keyring.set_password(self.service, account, value)
        except Exception as exc:
            raise CloudCredentialUnavailable("OS secure storage is unavailable") from exc

    def delete(self, account: str) -> None:
        try:
            self._keyring.delete_password(self.service, account)
        except Exception as exc:
            # Missing entries are harmless; backend failures are not.
            if exc.__class__.__name__ != "PasswordDeleteError":
                raise CloudCredentialUnavailable("OS secure storage is unavailable") from exc


@dataclass(frozen=True)
class StoredCloudIdentity:
    installation_id: str
    writer: Optional[SyncCredentials] = field(default=None, repr=False)


class CloudCredentialStore:
    """Persist only opaque cloud material in a caller-selected secure backend."""

    def __init__(self, backend: SecretBackend) -> None:
        self.backend = backend

    def probe(self) -> None:
        """Verify that the secure backend can round-trip and remove a value."""
        # Reuse a known account so a failed delete can be recovered on the next
        # probe, including after restart, instead of orphaning random accounts.
        # Serialize in-process probes so they cannot overwrite each other's value.
        with _PROBE_LOCK:
            value = secrets.token_urlsafe(32)
            try:
                self.backend.set(_PROBE_ACCOUNT, value)
                stored = self.backend.get(_PROBE_ACCOUNT)
                if not isinstance(stored, str) or not hmac.compare_digest(stored, value):
                    raise CloudCredentialUnavailable(
                        "OS secure storage could not verify a stored credential"
                    )
            finally:
                # A backend can write successfully and then raise from set().
                self.backend.delete(_PROBE_ACCOUNT)

    def load_or_create_installation(self) -> str:
        value = self.backend.get(_INSTALLATION_ACCOUNT)
        if value:
            try:
                if len(bytes.fromhex(value)) == INSTALLATION_ID_BYTES:
                    return value
            except (TypeError, ValueError):
                pass
        installation_id = new_installation_id()
        self.backend.set(_INSTALLATION_ACCOUNT, installation_id)
        return installation_id

    @staticmethod
    def _writer_account(user_id: Optional[int]) -> str:
        if user_id is None:
            # Compatibility for callers that predate per-user cloud sync.
            # Scoped callers intentionally never read this ambiguous record.
            return _WRITER_ACCOUNT
        if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id < 1:
            raise ValueError("user_id must be positive")
        return f"{_WRITER_ACCOUNT}:user:{user_id}"

    def save_writer(
        self, credentials: SyncCredentials, user_id: Optional[int] = None,
    ) -> None:
        payload = {
            "credential_id": credentials.credential_id,
            "subscription_key": credentials.subscription_key,
            "signing_key": base64.b64encode(credentials.signing_key).decode("ascii"),
            "namespace": credentials.namespace,
            "signature_algorithm": credentials.signature_algorithm,
        }
        self.backend.set(
            self._writer_account(user_id),
            json.dumps(payload, sort_keys=True, separators=(",", ":")),
        )

    def load_writer(self, user_id: Optional[int] = None) -> Optional[SyncCredentials]:
        raw = self.backend.get(self._writer_account(user_id))
        return self._parse_writer(raw) if raw else None

    def stored_writer_id(self, user_id: Optional[int] = None) -> Optional[str]:
        """The stored writer's credential id, or None if there is no usable one.

        Raises only when the backend cannot be read, so callers can tell an
        unknown answer from a missing or damaged record.
        """
        raw = self.backend.get(self._writer_account(user_id))
        if not raw:
            return None
        try:
            return self._parse_writer(raw).credential_id
        except CloudCredentialUnavailable:
            return None

    @staticmethod
    def _parse_writer(raw: str) -> SyncCredentials:
        try:
            payload = json.loads(raw)
            return SyncCredentials(
                credential_id=payload["credential_id"],
                subscription_key=payload["subscription_key"],
                signing_key=base64.b64decode(payload["signing_key"], validate=True),
                namespace=payload["namespace"],
                signature_algorithm=payload.get("signature_algorithm", "hmac-sha256"),
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise CloudCredentialUnavailable("stored cloud credential is invalid") from exc

    def revoke_local_writer(self, user_id: Optional[int] = None) -> None:
        self.backend.delete(self._writer_account(user_id))
