"""Container entry point for the isolated Azure read and sync services.

The ordinary desktop process never imports this module.  Container images run
it explicitly after deployment injects the server secret, operator token, and
storage account name through managed configuration.
"""
from __future__ import annotations

import base64
import os
from typing import Iterable

from .api import CloudConfig, CloudState, create_cloud_app
from .client import validate_cloud_endpoint
from .security import AzureTableSecurityStateBackend
from .storage import TABLE_CLIENT_BOUNDS, AzureTenantStore


def _required(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise RuntimeError(f"{name} is required")
    return value


def _required_secret(name: str, *, minimum_length: int = 32) -> str:
    value = _required(name)
    if len(value) < minimum_length:
        raise RuntimeError(f"{name} must contain at least {minimum_length} characters")
    return value


def _server_secret() -> bytes:
    encoded = _required("WATTRACKER_CLOUD_SERVER_SECRET")
    try:
        secret = base64.b64decode(encoded.encode("ascii"), validate=True)
    except (UnicodeEncodeError, ValueError):
        secret = b""
    if len(secret) < 32:
        raise RuntimeError("WATTRACKER_CLOUD_SERVER_SECRET must be base64 256-bit material")
    return secret


def _origins() -> tuple[str, ...]:
    values: Iterable[str] = (
        value.strip()
        for value in os.environ.get("WATTRACKER_ALLOWED_ORIGINS", "").split(",")
    )
    return tuple(value for value in values if value)


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "0").strip().lower() in {
        "1", "true", "yes", "on"
    }


def _sync_endpoint(plane: str) -> str | None:
    value = os.environ.get("WATTRACKER_CLOUD_SYNC_ENDPOINT", "").strip()
    if not value:
        if plane == "read":
            raise RuntimeError(
                "WATTRACKER_CLOUD_SYNC_ENDPOINT is required for the read plane"
            )
        return None
    try:
        return validate_cloud_endpoint(value)
    except ValueError as exc:
        raise RuntimeError(
            "WATTRACKER_CLOUD_SYNC_ENDPOINT must be an absolute HTTPS URL"
        ) from exc


def create_runtime_app():
    """Build the production app with persistent Azure-backed object storage."""
    plane = os.environ.get("WATTRACKER_CLOUD_PLANE", "read")
    config = CloudConfig(
        server_secret=_server_secret(),
        operator_token=_required_secret("WATTRACKER_CLOUD_OPERATOR_TOKEN"),
        plane=plane,
        sync_endpoint=_sync_endpoint(plane),
        allow_account_wipe=_env_flag("WATTRACKER_CLOUD_ALLOW_ACCOUNT_WIPE"),
        allowed_origins=_origins(),
        # The production deployment has no gateway that can overwrite and
        # attest identity headers.  Authentication is therefore performed by
        # the durable application credentials and signatures themselves.
        require_gateway_proof=False,
        require_verified_subject=False,
    )
    account_name = _required("WATTRACKER_STORAGE_ACCOUNT_NAME")
    client_id = _required("AZURE_CLIENT_ID")
    store = AzureTenantStore.from_managed_identity(
        account_name, client_id=client_id
    )
    security_backend = AzureTableSecurityStateBackend.from_managed_identity(
        account_name, client_id=client_id
    )
    security_backend.verify_access(writable=config.plane in {"all", "read"})
    kill_backend = AzureTableSecurityStateBackend.from_managed_identity(
        account_name, table_name="CloudControl", client_id=client_id
    )
    kill_backend.verify_access(writable=False)
    replay_backend = None
    recheck_backend = None
    if config.plane in {"sync", "all"}:
        recheck_backend = AzureTableSecurityStateBackend.from_managed_identity(
            account_name, client_id=client_id, client_options=TABLE_CLIENT_BOUNDS
        )
        replay_backend = AzureTableSecurityStateBackend.from_managed_identity(
            account_name, table_name="CloudReplay", client_id=client_id
        )
        replay_backend.verify_access(writable=True)
    state = CloudState.create(
        config,
        store=store,
        security_backend=security_backend,
        kill_backend=kill_backend,
        replay_backend=replay_backend,
        recheck_backend=recheck_backend,
        require_persistent_security=True,
    )
    return create_cloud_app(config, state=state)


def main() -> None:
    import uvicorn

    uvicorn.run(
        create_runtime_app(),
        host=os.environ.get("WATTRACKER_CLOUD_HOST", "0.0.0.0"),
        port=int(os.environ.get("WATTRACKER_CLOUD_PORT", "8000")),
        access_log=False,
    )


if __name__ == "__main__":
    main()
