"""Opt-in desktop coordinator for the cloud synchronization plane."""
from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import json
import logging
import re
import secrets
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Collection
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Optional

from .. import db
from ..timeutil import parse_naive
from .client import (
    CloudEditsNotSupported,
    CloudEnrollmentError,
    CloudSyncClient,
    EnrollmentResult,
    SyncResult,
    https_transport,
    validate_cloud_endpoint,
)
from .credentials import CloudCredentialStore, CloudCredentialUnavailable, KeyringBackend
from .security import PublicKeyUnavailable
from .snapshot import (
    SnapshotError,
    clear_snapshot_publication,
    pending_snapshot_objects,
    snapshot_change_token,
)

DEFAULT_BATCH_LIMIT = 100
_EDIT_PULL_OFFSETS = (0.0, 600.0, 1_800.0, 7_200.0, 21_600.0, 43_200.0, 64_800.0, 86_400.0)
_EDIT_PULL_LIMIT_PER_DAY = 8
_EDIT_UNSUPPORTED_BACKOFF = 86_400.0
_REFERENCE_RE = re.compile(r"[0-9a-f]{64}")
_EDIT_PULL_STATE_ERROR_BACKOFF = 60.0


_log = logging.getLogger(__name__)


class CloudDependencyUnavailable(RuntimeError):
    """The optional packages required for desktop cloud sync are absent."""


class CloudInstallationUnavailable(RuntimeError):
    """The operation was not attempted.  The text is fixed and safe to show."""


class CloudInstallationIncomplete(CloudInstallationUnavailable):
    """No enrollment has finished, so there is no endpoint to talk to."""

    def __init__(self) -> None:
        super().__init__(
            "Cloud enrollment is not complete. Unlock the system credential "
            "store and try again, or enroll with a new invitation."
        )


class CloudInstallationBusy(CloudInstallationUnavailable):
    """Another cloud operation for this rider did not finish in time."""

    def __init__(self) -> None:
        super().__init__(
            "Another cloud operation is still running, so this one was not "
            "started. Try again in a minute."
        )


class CloudInstallationChanged(CloudInstallationUnavailable):
    """The rider confirmed a wipe for something other than what is enrolled now."""

    def __init__(self) -> None:
        super().__init__(
            "Cloud enrollment changed or this page is out of date, so this "
            "request did not delete anything. Review the current installation "
            "before confirming again."
        )


class CloudCredentialUnreadable(CloudInstallationUnavailable):
    """A wipe could not tell which installation is enrolled."""

    def __init__(self) -> None:
        super().__init__(
            "The cloud credential could not be read, so this request did not "
            "delete anything. If the system credential store is locked, unlock "
            "it and try again."
        )


class _NoStoredWriter(CloudCredentialUnavailable):
    """The credential store answered, and holds no writer for this rider."""


class EditPullSchedule:
    """In-memory pull cadence with bounded idle polling and injectable time."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self.anchor: Optional[float] = None
        self.slot = 0
        self.day: Optional[int] = None
        self.pulls_today = 0
        self.pending = False
        self.immediate = False
        self.retry_required = False
        self.retry_until: Optional[float] = None
        self.unsupported_until: Optional[float] = None

    @staticmethod
    def _utc_day(now: float) -> int:
        return int(now // 86_400)

    def _roll_day(self, now: float) -> None:
        day = self._utc_day(now)
        if self.day != day:
            self.day = day
            self.pulls_today = 0

    def _clear_expired_unsupported(self, now: float) -> None:
        if self.unsupported_until is not None and now >= self.unsupported_until:
            self.unsupported_until = None
            # The old anchor is at least a day behind. Reset it so all of the
            # decayed slots do not become due as a burst after the 404 window.
            self.anchor = now
            self.slot = 0
            self.immediate = True

    def start(self, now: Optional[float] = None) -> None:
        current = self.clock() if now is None else float(now)
        if self.anchor is None:
            self.anchor = current
            self.slot = 0
            self.immediate = True
        self._roll_day(current)

    def due(self, now: Optional[float] = None) -> bool:
        current = self.clock() if now is None else float(now)
        self.start(current)
        self._clear_expired_unsupported(current)
        if self.unsupported_until is not None and current < self.unsupported_until:
            return False
        if self.pulls_today >= _EDIT_PULL_LIMIT_PER_DAY:
            return False
        if self.retry_until is not None and current < self.retry_until:
            return False
        if self.retry_until is not None:
            self.retry_until = None
        if self.pending:
            return True
        if self.immediate:
            return True
        assert self.anchor is not None
        return current >= self.anchor + _EDIT_PULL_OFFSETS[self.slot]

    def next_due(self, now: Optional[float] = None) -> float:
        current = self.clock() if now is None else float(now)
        self.start(current)
        if self.unsupported_until is not None:
            if current < self.unsupported_until:
                return self.unsupported_until
            self._clear_expired_unsupported(current)
        if self.pulls_today >= _EDIT_PULL_LIMIT_PER_DAY:
            return (self._utc_day(current) + 1) * 86_400.0
        if self.retry_until is not None:
            if current < self.retry_until:
                return self.retry_until
            self.retry_until = None
        if self.pending:
            return current
        if self.immediate:
            return current
        assert self.anchor is not None
        return max(current, self.anchor + _EDIT_PULL_OFFSETS[self.slot])

    def pulled(self, now: float, *, has_edits: bool) -> None:
        current = float(now)
        self.start(current)
        self.pulls_today += 1
        was_immediate = self.immediate
        self.immediate = False
        self.retry_required = False
        self.retry_until = None
        self.pending = bool(has_edits)
        if not has_edits:
            if was_immediate:
                self.slot = max(self.slot, 1)
            elif self.slot == len(_EDIT_PULL_OFFSETS) - 1:
                # Once the final +24h slot fires, start a fresh 24h wait.
                # Leaving the old anchor in place makes this slot immediately
                # due again after the UTC daily cap rolls over.
                self.anchor = current
            else:
                self.slot += 1

    def published(self, now: float) -> None:
        """Reset the decay after a successful publish containing objects."""
        self.anchor = float(now)
        self.slot = 1
        self.immediate = False

    def acknowledged(self, *, remaining: bool = False) -> None:
        self.pending = remaining
        self.immediate = not remaining
        if not remaining:
            self.retry_until = None

    def retry_pull(
        self, now: Optional[float] = None, retry_after_seconds: Optional[int] = None,
    ) -> None:
        self.immediate = True
        self.retry_required = True
        if retry_after_seconds is not None and retry_after_seconds > 0:
            current = self.clock() if now is None else float(now)
            self.retry_until = current + min(int(retry_after_seconds), 86_400)

    def unsupported(self, now: float) -> None:
        self.unsupported_until = float(now) + _EDIT_UNSUPPORTED_BACKOFF
        self.pending = False
        self.immediate = False
        self.retry_required = False
        self.retry_until = None


class _UnavailableSecretBackend:
    """Fail closed when no OS keyring provider is installed."""

    def get(self, account: str) -> Optional[str]:
        del account
        raise CloudCredentialUnavailable("OS secure storage is unavailable")

    def set(self, account: str, value: str) -> None:
        del account, value
        raise CloudCredentialUnavailable("OS secure storage is unavailable")

    def delete(self, account: str) -> None:
        del account
        raise CloudCredentialUnavailable("OS secure storage is unavailable")


@dataclass(frozen=True)
class CloudSyncStatus:
    """Non-secret state suitable for a settings screen or API response."""

    enabled: bool
    enrolled: bool
    read_endpoint: Optional[str]
    sync_endpoint: Optional[str]
    last_success: Optional[float]
    pending: int
    retry: int
    next_retry_at: Optional[float]
    last_error: Optional[str]
    devices: list[dict[str, Any]] = field(default_factory=list)
    # Opaque id of the enrolled writer; None unless enrollment is complete.
    installation: Optional[str] = None
    # Names that same installation in a form without giving away its id.
    installation_reference: Optional[str] = None
    # The installation is being replaced, so none can be named right now.
    busy: bool = False

    @property
    def last_success_at(self) -> Optional[float]:
        return self.last_success

    @property
    def pending_objects(self) -> int:
        return self.pending

    @property
    def pending_count(self) -> int:
        return self.pending

    @property
    def retry_count(self) -> int:
        return self.retry

    def __iter__(self):
        """Support the existing server/UI ``dict(status)`` seam."""
        for name in (
            "enabled", "enrolled", "read_endpoint", "sync_endpoint",
            "last_success", "pending",
            "last_success_at", "pending_objects", "retry", "retry_count",
            "next_retry_at", "last_error", "devices", "installation",
            "installation_reference", "busy",
        ):
            yield name, getattr(self, name)


class DesktopCloudSync:
    """Durable, opt-in desktop cloud sync with a background-only scheduler."""

    def __init__(
        self,
        path: Optional[str] = None,
        credential_store: Optional[CloudCredentialStore] = None,
        *,
        transport: Optional[Callable[..., tuple[int, bytes]]] = None,
        mtls_headers: Optional[dict[str, str]] = None,
        clock: Callable[[], float] = time.time,
        batch_limit: int = DEFAULT_BATCH_LIMIT,
        include_streams: bool = True,
        include_derived: bool = True,
        derived_first: bool = True,
        retry_base_seconds: float = 5.0,
        retry_max_seconds: float = 3_600.0,
        periodic_interval_seconds: float = 900.0,
        lock_wait_seconds: float = 30.0,
        status_wait_seconds: float = 2.0,
        client_factory: type[CloudSyncClient] = CloudSyncClient,
    ) -> None:
        self.path = path or db.db_path()
        if credential_store is None:
            try:
                credential_store = CloudCredentialStore(KeyringBackend())
            except CloudCredentialUnavailable:
                credential_store = CloudCredentialStore(_UnavailableSecretBackend())
        self.credential_store = credential_store
        self.transport = transport if transport is not None else https_transport()
        self.mtls_headers = dict(mtls_headers or {})
        self.clock = clock
        self.batch_limit = batch_limit
        self.include_streams = include_streams
        self.include_derived = include_derived
        self.derived_first = derived_first
        self.retry_base_seconds = retry_base_seconds
        self.retry_max_seconds = retry_max_seconds
        self.periodic_interval_seconds = periodic_interval_seconds
        self.lock_wait_seconds = lock_wait_seconds
        self.status_wait_seconds = status_wait_seconds
        self.client_factory = client_factory
        self._scheduler_lock = threading.Condition()
        self._scheduled: dict[int, float] = {}
        # Guarded by _scheduler_lock. Requested syncs no cycle has picked up
        # (or that gave way to another operation, which then requeues them),
        # the cycle in progress, whether that cycle has published everything
        # local, and riders whose latest cycle must be retried, mapped to
        # whether it left local data unpublished.
        self._requested: set[int] = set()
        self._running: Optional[int] = None
        self._published = False
        self._failed: dict[int, bool] = {}
        self._devices_cache: dict[int, list[dict[str, Any]]] = {}
        self._stop_event = threading.Event()
        self._worker: Optional[threading.Thread] = None
        self._snapshot_gate_lock = threading.Lock()
        self._snapshot_gate_connection: Optional[sqlite3.Connection] = None
        self._snapshot_gate_baseline: dict[
            int,
            tuple[int, tuple[Any, ...], Optional[tuple[float, Optional[float]]]],
        ] = {}
        self._edit_schedule_lock = threading.Lock()
        self._edit_schedules: dict[int, EditPullSchedule] = {}
        # One lock per rider covers everything that uses or replaces that
        # rider's installation, including its local cleanup.  It is not
        # reentrant: take it only through ``_installation`` or ``sync_once``,
        # and never from code that already holds it.  Operations waiting for it
        # are counted, which stops a running upload at its next page.
        # ``_installation_guard`` protects this bookkeeping and may be held
        # while taking ``_scheduler_lock``, never the other way round.
        self._installation_guard = threading.Lock()
        self._installation_locks: dict[int, threading.Lock] = {}
        self._installation_waiters: Counter[int] = Counter()
        self._deferred_syncs: set[int] = set()
        # How many pairing codes each rider has minted in this run.  Changed
        # only while holding that rider's installation lock.
        self._pairing_sequences: Counter[int] = Counter()
        # A second lock per rider makes the endpoints, the stored writer, the
        # device cache and the pending batch change, and be read by ``status``,
        # as one.  It is held only for that, never during a network call, so
        # opening Settings neither waits for an upload nor interrupts it.
        # Always taken after the installation lock, never before it.
        self._identity_locks: dict[int, threading.Lock] = {}
        # Forgotten at exit: a page from an earlier run has to be reloaded.
        self._reference_key = secrets.token_bytes(32)
        # Credential writes that failed without showing which credential the
        # keyring now holds: the previous writer's id, and the read and sync
        # endpoints that belong to it alone.  Memory only, and no secrets.
        self._unsettled_swaps: dict[
            int, tuple[Optional[str], Optional[str], Optional[str]]
        ] = {}

    @staticmethod
    def _user_id(user_id: int) -> int:
        if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id < 1:
            raise ValueError("user_id must be positive")
        return user_id

    def _pending_count(self, user_id: int) -> int:
        try:
            return pending_snapshot_objects(self.path, user_id)
        except Exception:
            return 0

    def _snapshot_gate_options(self) -> tuple[Any, ...]:
        return (
            self.batch_limit,
            self.include_streams,
            self.include_derived,
            self.derived_first,
        )

    def _snapshot_gate_connection_locked(self) -> sqlite3.Connection:
        connection = self._snapshot_gate_connection
        if connection is None:
            connection = sqlite3.connect(
                self.path,
                timeout=10,
                check_same_thread=False,
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout=10000")
            connection.execute("PRAGMA checkpoint_fullfsync=ON")  # see db.connect
            self._snapshot_gate_connection = connection
        return connection

    def _snapshot_gate_token(self, user_id: int) -> Optional[tuple[int, bool]]:
        with self._snapshot_gate_lock:
            connection = None
            try:
                connection = self._snapshot_gate_connection_locked()
                return snapshot_change_token(connection, user_id)
            except (OSError, sqlite3.Error):
                if connection is not None:
                    try:
                        connection.close()
                    except sqlite3.Error:
                        pass
                self._snapshot_gate_connection = None
                self._snapshot_gate_baseline.clear()
                return None

    def _snapshot_gate_validity_locked(
        self, connection: sqlite3.Connection, user_id: int,
    ) -> Optional[tuple[float, Optional[float]]]:
        if not self.include_derived:
            return None
        now_epoch = float(self.clock())
        now = _dt.datetime.fromtimestamp(
            now_epoch, tz=_dt.timezone.utc,
        ).replace(tzinfo=None)
        tomorrow = _dt.datetime.combine(
            now.date() + _dt.timedelta(days=1), _dt.time.min,
        )
        next_midnight = tomorrow.replace(tzinfo=_dt.timezone.utc).timestamp()
        next_curve_expiry = None

        # The calendar's ``missed`` flag changes at UTC midnight. The measured
        # power curve also drops activities at their exact 90-day boundary,
        # which can happen within a day. Reading timestamps after a successful
        # rebuild is cheap compared with decoding every stream, and lets the
        # gate remain valid until the first possible derived-object change.
        try:
            rows = connection.execute(
                "SELECT start_time FROM activities WHERE user_id = ?",
                (user_id,),
            ).fetchall()
        except sqlite3.Error:
            return now_epoch, now_epoch
        for row in rows:
            started = parse_naive(row["start_time"])
            if started is None:
                continue
            try:
                expires = (started + _dt.timedelta(days=90)).replace(
                    tzinfo=_dt.timezone.utc,
                ).timestamp()
            except (OverflowError, OSError, ValueError):
                continue
            if now_epoch <= expires and (
                next_curve_expiry is None or expires < next_curve_expiry
            ):
                next_curve_expiry = expires
        return next_midnight, next_curve_expiry

    def _snapshot_gate_unchanged(self, user_id: int) -> bool:
        token = self._snapshot_gate_token(user_id)
        if token is None:
            return False
        version, pending = token
        if pending:
            return False
        baseline = self._snapshot_gate_baseline.get(user_id)
        if baseline is None or baseline[:2] != (
            version, self._snapshot_gate_options(),
        ):
            return False
        validity = baseline[2]
        if validity is None:
            return True
        next_midnight, next_curve_expiry = validity
        now = self.clock()
        return now < next_midnight and (
            next_curve_expiry is None or now <= next_curve_expiry
        )

    def _close_snapshot_gate(self) -> None:
        with self._snapshot_gate_lock:
            if self._snapshot_gate_connection is not None:
                try:
                    self._snapshot_gate_connection.close()
                except sqlite3.Error:
                    pass
                self._snapshot_gate_connection = None
            self._snapshot_gate_baseline.clear()

    def _writer_id(self, user_id: int) -> Optional[str]:
        try:
            return self.credential_store.stored_writer_id(user_id=user_id)
        except Exception:
            return None

    def _installation_reference(
        self, user_id: int, read_endpoint: str, writer_id: str,
    ) -> str:
        """Name one rider's enrollment, for a form to send back.

        Only says what the rider was looking at.  It grants nothing and is
        never used to find an installation.
        """
        return hmac.new(
            self._reference_key,
            json.dumps([user_id, read_endpoint, writer_id]).encode("ascii"),
            hashlib.sha256,
        ).hexdigest()

    def status(self, user_id: int) -> CloudSyncStatus:
        user_id = self._user_id(user_id)
        lock = self._identity_lock(user_id)
        busy = not lock.acquire(timeout=self.status_wait_seconds)
        try:
            state = db.get_cloud_sync_state(user_id, path=self.path)
            installation, devices = None, []
            if not busy:
                if state["read_endpoint"]:
                    installation = self._writer_id(user_id)
                devices = [dict(d) for d in self._devices_cache.get(user_id, [])]
            # While busy this is still what the database holds; like the rest
            # of ``state`` it is then not attributed to any installation.
            pending = self._pending_count(user_id)
        finally:
            if not busy:
                lock.release()
        reference = None
        if installation is not None:
            try:
                reference = self._installation_reference(
                    user_id, validate_cloud_endpoint(state["read_endpoint"]), installation,
                )
            except ValueError:
                pass  # No request can go to such an endpoint.
        return CloudSyncStatus(
            enabled=bool(state["enabled"]),
            enrolled=installation is not None,
            read_endpoint=state["read_endpoint"],
            sync_endpoint=state["sync_endpoint"],
            last_success=state["last_success_at"],
            pending=pending,
            retry=state["retry_count"],
            next_retry_at=state["next_retry_at"],
            last_error=state["last_error"],
            devices=devices,
            installation=installation,
            installation_reference=reference,
            busy=busy,
        )

    def set_enabled(self, user_id: int, enabled: bool) -> CloudSyncStatus:
        user_id = self._user_id(user_id)
        self._store_enabled(user_id, enabled)
        return self.status(user_id)

    def _store_enabled(self, user_id: int, enabled: bool) -> None:
        """Switch sync on or off.  Takes neither of the rider's locks."""
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        db.save_cloud_sync_state(
            user_id,
            {"enabled": enabled, "next_retry_at": None if not enabled else db.get_cloud_sync_state(user_id, path=self.path)["next_retry_at"]},
            path=self.path,
        )
        with self._scheduler_lock:
            if not enabled:
                self._scheduled.pop(user_id, None)
                self._requested.discard(user_id)
                self._failed.pop(user_id, None)
            self._scheduler_lock.notify_all()
        if enabled:
            self.request_sync(user_id)

    def enroll(
        self,
        user_id: int,
        read_endpoint: str,
        invitation: str,
    ) -> CloudSyncStatus:
        """Enroll on read, then persist the server-supplied sync endpoint."""
        user_id = self._user_id(user_id)
        read_endpoint = validate_cloud_endpoint(read_endpoint)
        # Prove that the private credential can be stored before consuming the
        # one-time invitation at the cloud endpoint.
        self.credential_store.probe()
        # Take the lock first: a busy installation must not cost the rider the
        # one-time invitation.
        with self._installation(user_id):
            self._replace_installation(user_id, read_endpoint, invitation)
        return self.status(user_id)

    def _replace_installation(
        self, user_id: int, read_endpoint: str, invitation: str,
    ) -> None:
        """Complete the invitation and swap writers; the caller holds the lock."""
        # Only this exact writer may get the current endpoints back.  If the
        # keyring cannot say which one it is, refuse now: nothing has changed
        # and the invitation is unspent.  A damaged record reads as None, which
        # is never restored but must not prevent enrolling again.
        if user_id in self._unsettled_swaps:
            raise CloudInstallationIncomplete()
        previous_writer_id = self.credential_store.stored_writer_id(user_id=user_id)
        try:
            enrollment = CloudSyncClient.enroll(
                read_endpoint,
                invitation,
                transport=self.transport,
                mtls_headers=self.mtls_headers,
                clock=self.clock,
            )
        except CloudEnrollmentError as exc:
            if isinstance(exc.__cause__, PublicKeyUnavailable):
                raise CloudDependencyUnavailable(
                    "install wattracker[cloud] to enroll this desktop"
                ) from exc
            raise
        with self._identity_lock(user_id):
            self._swap_writer(user_id, previous_writer_id, read_endpoint, enrollment)

    def _swap_writer(
        self, user_id: int, previous_writer_id: Optional[str], read_endpoint: str,
        enrollment: EnrollmentResult,
    ) -> None:
        """Store the new installation; the caller holds both locks."""
        credentials = enrollment.credentials
        state = db.get_cloud_sync_state(user_id, path=self.path)
        self._unsettled_swaps[user_id] = (
            previous_writer_id, state["read_endpoint"], state["sync_endpoint"],
        )
        # Every invitation names a new, empty server scope, so the ledger and
        # both endpoints describe a cloud the new writer must never talk to.
        # SQLite and the keyring cannot commit together, so absent endpoints
        # mark the swap as unfinished: if this process dies part-way, every
        # cloud operation refuses, instead of sending the new credential to the
        # old deployment or trusting the old ledger and uploading nothing.
        # Every write of the swap is durable, so a power loss cannot undo one
        # that the keyring change or a reported success already relied on.
        db.save_cloud_sync_state(
            user_id, {"read_endpoint": None, "sync_endpoint": None}, path=self.path,
            durable=True,
        )
        # The single credential record is written only after a valid server
        # response.  The endpoints contain no credential material and are
        # persisted only after keyring storage succeeds.
        try:
            self.credential_store.save_writer(credentials, user_id=user_id)
        except Exception:
            self._settle_failed_swap(user_id)
            raise
        self._unsettled_swaps.pop(user_id, None)
        # Keeps the revision high-water mark (a new scope starts at zero).
        # Applied RPE edit ids also stay: they guard local ratings.
        clear_snapshot_publication(self.path, user_id, durable=True)
        db.save_cloud_sync_state(
            user_id,
            {
                "read_endpoint": read_endpoint,
                "sync_endpoint": enrollment.sync_endpoint,
                "last_success_at": None,
                "last_error": None,
                "retry_count": 0,
                "next_retry_at": None,
            },
            path=self.path,
            durable=True,
        )
        with self._snapshot_gate_lock:
            self._snapshot_gate_baseline.pop(user_id, None)
        # Pull backoff and paired devices also belong to the old scope.
        with self._edit_schedule_lock:
            self._edit_schedules.pop(user_id, None)
        self._devices_cache.pop(user_id, None)

    def _settle_failed_swap(self, user_id: int) -> None:
        """Reopen the old installation if a failed swap left its credential.

        The caller holds the installation lock.  A backend can store a value
        and then raise, delete the old value and then fail to add the new one,
        or refuse to be read at all, and another process may have stored a
        writer of its own.  So only the exact previous writer is accepted.
        While the keyring cannot be read the endpoints stay absent and the next
        operation asks again; a restart forgets the question, and then the
        rider has to enroll again.
        """
        swap = self._unsettled_swaps.get(user_id)
        if swap is None:
            return
        previous_writer_id, read_endpoint, sync_endpoint = swap
        try:
            stored = self.credential_store.stored_writer_id(user_id=user_id)
            if stored is not None and stored == previous_writer_id:
                # Another process may have enrolled since; its endpoints win.
                db.restore_cloud_endpoints(
                    user_id, read_endpoint, sync_endpoint, path=self.path,
                )
        except Exception:
            return
        self._unsettled_swaps.pop(user_id, None)

    def _installation_lock(self, user_id: int) -> threading.Lock:
        with self._installation_guard:
            return self._installation_locks.setdefault(user_id, threading.Lock())

    def _identity_lock(self, user_id: int) -> threading.Lock:
        with self._installation_guard:
            return self._identity_locks.setdefault(user_id, threading.Lock())

    @contextmanager
    def _installation(self, user_id: int) -> Iterator[None]:
        """Hold the rider's installation, or refuse after a bounded wait."""
        lock = self._installation_lock(user_id)
        with self._installation_guard:
            self._installation_waiters[user_id] += 1
        acquired = False
        try:
            try:
                acquired = lock.acquire(timeout=self.lock_wait_seconds)
            finally:
                with self._installation_guard:
                    self._installation_waiters[user_id] -= 1
            if not acquired:
                raise CloudInstallationBusy()
            self._settle_failed_swap(user_id)
            yield
        finally:
            if acquired:
                lock.release()
            self._resume_deferred_sync(user_id)

    def _defer_sync_to_waiter(self, user_id: int) -> bool:
        """Give way to a waiting operation, which then requeues the sync."""
        with self._installation_guard:
            if not self._installation_waiters[user_id]:
                return False
            self._deferred_syncs.add(user_id)
            return True

    def _resume_deferred_sync(self, user_id: int) -> None:
        with self._installation_guard:
            if self._installation_waiters[user_id] or user_id not in self._deferred_syncs:
                return
            # Queued before the mark goes, and in one step for the worker:
            # otherwise it could settle the skipped cycle in between, and
            # quitting would not wait for the one that replaces it.
            self.request_sync(user_id)
            self._deferred_syncs.discard(user_id)

    def _state_enabled(self, user_id: int) -> bool:
        try:
            return bool(db.get_cloud_sync_state(user_id, path=self.path)["enabled"])
        except Exception:
            return False

    def _edit_schedule(self, user_id: int) -> EditPullSchedule:
        with self._edit_schedule_lock:
            schedule = self._edit_schedules.get(user_id)
            if schedule is None:
                schedule = EditPullSchedule(clock=self.clock)
                schedule.start(self.clock())
                self._edit_schedules[user_id] = schedule
            return schedule

    def _client(self, user_id: int) -> CloudSyncClient:
        state = db.get_cloud_sync_state(user_id, path=self.path)
        read_endpoint = state["read_endpoint"]
        if not read_endpoint:
            raise CloudInstallationIncomplete()
        read_endpoint = validate_cloud_endpoint(read_endpoint)
        sync_endpoint = state["sync_endpoint"]
        if sync_endpoint:
            sync_endpoint = validate_cloud_endpoint(sync_endpoint)
        credentials = self.credential_store.load_writer(user_id=user_id)
        if credentials is None:
            raise _NoStoredWriter("cloud credentials are unavailable")
        return self.client_factory(
            read_endpoint,
            credentials,
            sync_endpoint=sync_endpoint,
            transport=self.transport,
            mtls_headers=self.mtls_headers,
            clock=self.clock,
        )

    @staticmethod
    def _error_text(result: Optional[SyncResult] = None, fallback: str = "cloud sync unavailable") -> str:
        if result is None:
            return fallback
        if result.status_code is None:
            return result.detail[:2048]
        return f"cloud sync failed ({result.status_code})"

    def _record_failure(
        self, user_id: int, error: str, retry_after: Optional[int] = None,
    ) -> None:
        state = db.get_cloud_sync_state(user_id, path=self.path)
        retry_count = int(state["retry_count"]) + 1
        delay = min(
            self.retry_max_seconds,
            max(
                self.retry_base_seconds * (2 ** min(retry_count - 1, 30)),
                retry_after or 0,
            ),
        )
        db.save_cloud_sync_state(
            user_id,
            {
                "retry_count": retry_count,
                "next_retry_at": self.clock() + delay,
                "last_error": error[:2048],
            },
            path=self.path,
        )

    def _record_success(
        self, user_id: int, snapshot_token: Optional[tuple[int, bool]],
    ) -> None:
        with self._snapshot_gate_lock:
            connection = None
            try:
                connection = self._snapshot_gate_connection_locked()
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "UPDATE cloud_sync_state SET last_success_at = ?, "
                    "retry_count = 0, next_retry_at = NULL, last_error = NULL "
                    "WHERE user_id = ?",
                    (self.clock(), user_id),
                )
                token = snapshot_change_token(connection, user_id)
                validity = self._snapshot_gate_validity_locked(
                    connection, user_id,
                )
                connection.commit()
            except Exception:
                if connection is not None:
                    try:
                        connection.rollback()
                        connection.close()
                    except sqlite3.Error:
                        pass
                self._snapshot_gate_connection = None
                self._snapshot_gate_baseline.clear()
                raise

            if token is None or token[1] or token != snapshot_token:
                self._snapshot_gate_baseline.pop(user_id, None)
            else:
                self._snapshot_gate_baseline[user_id] = (
                    token[0], self._snapshot_gate_options(), validity,
                )

    def sync_once(self, user_id: int) -> list[SyncResult]:
        """Pull edits before the snapshot gate, then publish and acknowledge.

        Never waits for the rider's installation: the one worker serves every
        rider.  Whoever holds or is waiting for it requeues the skipped cycle.
        """
        user_id = self._user_id(user_id)
        if self._defer_sync_to_waiter(user_id):
            return []
        lock = self._installation_lock(user_id)
        # Marked before trying, so a holder that releases just after a failed
        # attempt still sees that this cycle has to be requeued.
        with self._installation_guard:
            self._deferred_syncs.add(user_id)
        if not lock.acquire(blocking=False):
            return []
        try:
            with self._installation_guard:
                self._deferred_syncs.discard(user_id)
            return self._sync_once_locked(user_id)
        finally:
            lock.release()
            self._resume_deferred_sync(user_id)

    def _sync_once_locked(self, user_id: int) -> list[SyncResult]:
        if not self._state_enabled(user_id):
            return []
        self._settle_failed_swap(user_id)
        now = float(self.clock())
        schedule = self._edit_schedule(user_id)
        edit_acks: list[dict[str, str]] = []
        pull_error = False
        unprocessed_edits = False
        client: Optional[CloudSyncClient] = None
        client_error: Optional[Exception] = None
        client_attempted = False

        def get_client() -> CloudSyncClient:
            nonlocal client, client_error, client_attempted
            if client is not None:
                return client
            if client_attempted:
                assert client_error is not None
                raise client_error
            client_attempted = True
            try:
                client = self._client(user_id)
            except Exception as exc:
                client_error = exc
                raise
            return client

        # A read endpoint can exist before enrollment has supplied a write
        # endpoint. Keep the unsupported edit route dormant until publishing
        # is configured, preserving the no-request behavior of sync_once.
        if schedule.due(now):
            try:
                sync_endpoint = db.get_cloud_sync_state(
                    user_id, path=self.path,
                ).get("sync_endpoint")
            except Exception:
                sync_endpoint = None
                schedule.pulled(now, has_edits=False)
                schedule.retry_pull(now, _EDIT_PULL_STATE_ERROR_BACKOFF)
                pull_error = True
            if sync_endpoint:
                from ..ingest import importer

                try:
                    importer.retry_pending_cloud_rpe_feedback(
                        user_id,
                        _dt.datetime.fromtimestamp(now, tz=_dt.timezone.utc),
                        path=self.path,
                    )
                except Exception:
                    _log.info("cloud RPE FTP feedback recovery deferred")
                try:
                    edits = get_client().pull_edits()
                except CloudEditsNotSupported:
                    schedule.pulled(now, has_edits=False)
                    schedule.unsupported(now)
                except Exception:
                    # A read failure must not prevent normal snapshot publication.
                    schedule.pulled(now, has_edits=False)
                    schedule.retry_pull(now, getattr(client, "last_retry_after_seconds", None))
                    pull_error = True
                else:
                    schedule.pulled(now, has_edits=bool(edits))
                    if edits:
                        for edit in edits:
                            try:
                                status = importer.apply_cloud_rpe_edit(
                                    user_id,
                                    edit.activity_id,
                                    edit.rpe,
                                    edit.base_rpe,
                                    edit_id=edit.edit_id,
                                    now=_dt.datetime.fromtimestamp(
                                        now, tz=_dt.timezone.utc,
                                    ),
                                    path=self.path,
                                )
                            except Exception:
                                _log.info(
                                    "cloud RPE edit activity=%s status=deferred",
                                    edit.activity_id,
                                )
                                unprocessed_edits = True
                                continue
                            _log.info(
                                "cloud RPE edit activity=%s status=%s rpe=%s",
                                edit.activity_id,
                                status,
                                edit.rpe,
                            )
                            edit_acks.append(edit.ack(status))
                        if unprocessed_edits:
                            schedule.retry_pull()
            elif not pull_error:
                # Without a writer endpoint there is no pull to perform. Move
                # past the immediate start slot instead of requeueing now.
                schedule.pulled(now, has_edits=False)

        snapshot_token = None
        snapshot_gated = self._snapshot_gate_unchanged(user_id)

        gave_way = False

        def should_continue() -> bool:
            nonlocal snapshot_token, gave_way
            if not self._state_enabled(user_id):
                return False
            gave_way = self._defer_sync_to_waiter(user_id)
            if gave_way:
                return False
            snapshot_token = self._snapshot_gate_token(user_id)
            return True

        try:
            results = [] if snapshot_gated else get_client().push_snapshot(
                self.path,
                user_id,
                limit=self.batch_limit,
                include_streams=self.include_streams,
                include_derived=self.include_derived,
                derived_first=self.derived_first,
                should_continue=should_continue,
            )
        except (
            CloudCredentialUnavailable, CloudEnrollmentError,
            CloudInstallationIncomplete, SnapshotError, ValueError,
        ) as exc:
            if self._state_enabled(user_id):
                self._record_failure(user_id, str(exc)[:2048])
            return []
        if gave_way or not self._state_enabled(user_id):
            return results
        failed = next((result for result in results if not result.ok), None)
        if failed is None:
            with self._scheduler_lock:
                self._published = True
            if not snapshot_gated:
                self._record_success(user_id, snapshot_token)
            if results:
                schedule.published(float(self.clock()))
        else:
            self._record_failure(
                user_id, self._error_text(failed),
                getattr(client, "last_retry_after_seconds", None),
            )
            if failed.status_code == 429:
                schedule.retry_pull(
                    float(self.clock()),
                    getattr(client, "last_retry_after_seconds", None),
                )
        if failed is None and edit_acks:
            try:
                assert client is not None
                ack_ok = client.ack_edits(edit_acks)
            except Exception:
                ack_ok = False
            if ack_ok:
                schedule.acknowledged(remaining=unprocessed_edits)
                if unprocessed_edits:
                    self._record_failure(
                        user_id, "Cloud RPE edit application was deferred."
                    )
            else:
                schedule.retry_pull(
                    float(self.clock()),
                    getattr(client, "last_retry_after_seconds", None),
                )
                self._record_failure(user_id, "Cloud RPE edit acknowledgement failed.")
        elif failed is None and unprocessed_edits:
            self._record_failure(user_id, "Cloud RPE edit application was deferred.")
        if failed is None and unprocessed_edits:
            # A changed publication resets the normal decay schedule. Keep
            # deferred items due for the next retry cycle after that reset.
            schedule.retry_pull()
        if pull_error and failed is None:
            self._record_failure(user_id, "Cloud RPE edit pull failed.")
        return results

    def mint_pairing_code(self, user_id: int) -> Optional[dict[str, Any]]:
        user_id = self._user_id(user_id)
        with self._installation(user_id):
            if not self._state_enabled(user_id):
                return None
            try:
                client = self._client(user_id)
                pairing = client.mint_pairing_code()
                # Lets the caller show the code only while this writer is
                # enrolled; it pairs a phone with this installation alone.
                pairing["installation"] = client.credentials.credential_id
                # The lock makes this the order in which the cloud minted them,
                # whatever order the callers then get to run in.
                self._pairing_sequences[user_id] += 1
                pairing["sequence"] = self._pairing_sequences[user_id]
                return pairing
            except CloudInstallationIncomplete:
                raise
            except Exception:
                return None

    def list_devices(self, user_id: int) -> list[dict[str, Any]]:
        user_id = self._user_id(user_id)
        # The second deliberate exception to the kill switch, and the one that
        # makes the first reachable.  ``_devices_cache`` lives only in memory,
        # so after a restart with sync off there is no device list on screen
        # and therefore no Revoke control -- and sync off after losing a phone
        # is precisely the state the rider is in when they need to revoke it.
        # Gating the read would leave re-enabling cloud sync as the only route
        # to the button, resuming the outbound pushes the rider just stopped.
        # Reading the device list on an explicit click is the same bargain
        # already struck below for revocation, so do not restore the
        # ``enabled`` gate here.  Minting a pairing code stays gated above:
        # adding a new device is not recovery.
        with self._installation(user_id):
            try:
                devices = self._client(user_id).list_devices()
                self._devices_cache[user_id] = [dict(device) for device in devices]
                return devices
            except CloudInstallationIncomplete:
                raise
            except Exception:
                return []

    def revoke_device(self, user_id: int, credential_id: str) -> bool:
        user_id = self._user_id(user_id)
        # Revocation deliberately remains available while sync is disabled: it
        # is the rider's recovery path for a lost or compromised paired device.
        with self._installation(user_id):
            try:
                revoked = self._client(user_id).revoke_device(credential_id)
                if revoked:
                    for device in self._devices_cache.get(user_id, []):
                        if device.get("credential_id") == credential_id:
                            device["revoked"] = True
                return revoked
            except CloudInstallationIncomplete:
                raise
            except Exception:
                return False

    def set_device_capabilities(self, user_id: int, credential_id: str, annotate: bool) -> bool:
        user_id = self._user_id(user_id)
        # Withdrawing a grant remains possible even while publication is off.
        with self._installation(user_id):
            try:
                capabilities = self._client(user_id).set_device_capabilities(credential_id, annotate)
                for device in self._devices_cache.get(user_id, []):
                    if device.get("credential_id") == credential_id:
                        device["capabilities"] = sorted(capabilities)
                return True
            except CloudInstallationIncomplete:
                raise
            except Exception:
                return False

    def wipe_cloud_data(self, user_id: int, reference: str) -> Optional[bool]:
        """Permanently remove the user's cloud scope, with no blind retry.

        ``reference`` is the ``installation_reference`` of the status the rider
        confirmed.  Anything else than the installation enrolled when the wipe
        gets its turn raises ``CloudInstallationChanged`` and sends nothing.
        ``CloudCredentialUnreadable`` says that this could not be determined.
        """
        user_id = self._user_id(user_id)
        if not isinstance(reference, str) or not _REFERENCE_RE.fullmatch(reference):
            raise CloudInstallationChanged()
        # Held until the local cleanup is done, so the writer removed below is
        # the one that signed the wipe and never a replacement.
        with self._installation(user_id):
            return self._wipe_cloud_data_locked(user_id, reference)

    def _wipe_cloud_data_locked(self, user_id: int, reference: str) -> Optional[bool]:
        try:
            client = self._client(user_id)
        except CloudInstallationIncomplete:
            raise
        except (_NoStoredWriter, ValueError):
            # Nothing usable is enrolled, for example because it was wiped.
            raise CloudInstallationChanged() from None
        except Exception:
            # Perhaps only locked, so do not suggest that enrollment changed:
            # enrolling again would give up access to the old installation.
            raise CloudCredentialUnreadable() from None
        # Compared with what signs and receives the wipe, not with a second read.
        current = self._installation_reference(
            user_id, client.read_endpoint, client.credentials.credential_id,
        )
        if not hmac.compare_digest(current, reference):
            raise CloudInstallationChanged()
        try:
            result = client.wipe_scope()
        except Exception:
            return None
        if result not in (True, False):
            return result
        # A 404 means the server no longer recognizes this writer.  Treat it
        # as a revoked local credential, while retaining False so the UI can
        # tell the rider that an operator may still need to finish the wipe.
        # The same cleanup after success is what lets a later enrollment
        # republish a clean scope instead of trusting stale acknowledgements.
        cleanup_ok = True
        try:
            self._store_enabled(user_id, False)
        except Exception:
            cleanup_ok = False
        try:
            self.credential_store.revoke_local_writer(user_id=user_id)
        except Exception:
            cleanup_ok = False
        try:
            clear_snapshot_publication(self.path, user_id)
        except Exception:
            cleanup_ok = False
        with self._snapshot_gate_lock:
            self._snapshot_gate_baseline.pop(user_id, None)
        self._devices_cache.pop(user_id, None)
        return result if cleanup_ok else None

    def request_sync(self, user_id: int) -> bool:
        """Wake the opt-in worker; this method performs no network I/O."""
        user_id = self._user_id(user_id)
        now = self.clock()
        with self._scheduler_lock:
            current = self._scheduled.get(user_id)
            self._scheduled[user_id] = now if current is None else min(current, now)
            self._requested.add(user_id)
            # New data deserves a fresh attempt, whatever the last one did.
            self._failed.pop(user_id, None)
            self._scheduler_lock.notify_all()
        return True

    def sync_unfinished(self) -> frozenset[int]:
        """Riders for whom quitting now would cut short a sync.

        A rider with sync enabled is included while a requested sync (such as
        one for a just-saved ride) is queued, or a cycle is running. The
        periodic timer does not count, and neither does backing off or
        retrying after a failure: an offline rider gains nothing by waiting.
        """
        with self._scheduler_lock:
            if self._worker is None or not self._worker.is_alive():
                return frozenset()
            users = set(self._requested)
            if self._running is not None and self._running not in self._failed:
                users.add(self._running)
        return frozenset(
            user_id for user_id in users if self._state_enabled(user_id)
        )

    def sync_failed(self, user_ids: Collection[int]) -> bool:
        """Whether any of these riders' latest sync left local data unsent.

        A cycle that published everything but could not pull or acknowledge
        phone edits is retried too, but does not count here.
        """
        with self._scheduler_lock:
            return any(self._failed.get(user_id, False) for user_id in user_ids)

    def start(self) -> None:
        with self._scheduler_lock:
            if self._worker is not None and self._worker.is_alive():
                return
            now = self.clock()
            try:
                enabled_users = db.enabled_cloud_sync_users(path=self.path)
            except Exception:
                enabled_users = []
            for entry in enabled_users:
                user_id = int(entry["user_id"])
                schedule = self._edit_schedule(user_id)
                schedule.start(now)
                deadline = entry.get("next_retry_at")
                if deadline is None:
                    due = schedule.next_due(now)
                else:
                    due = max(now, float(deadline))
                self._scheduled[user_id] = min(
                    due, self._scheduled.get(user_id, due)
                )
            self._stop_event.clear()
            self._worker = threading.Thread(
                target=self._run_scheduler,
                name="wattracker-cloud-sync",
                daemon=True,
            )
            self._worker.start()

    def stop(self) -> None:
        if self.sync_unfinished():
            _log.warning(
                "stopping with a cloud sync unfinished; it resumes at the next start"
            )
        self._stop_event.set()
        with self._scheduler_lock:
            self._scheduler_lock.notify_all()
            worker = self._worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=5)
        with self._scheduler_lock:
            if self._worker is worker:
                self._worker = None
        self._close_snapshot_gate()

    def _finish_cycle(self, user_id: int, *, failed: bool) -> None:
        with self._scheduler_lock:
            self._running = None
            # A request that arrived mid-cycle still has its own attempt due.
            if failed and user_id not in self._requested:
                self._failed[user_id] = not self._published
            else:
                self._failed.pop(user_id, None)

    def _run_scheduler(self) -> None:
        while not self._stop_event.is_set():
            with self._scheduler_lock:
                while not self._scheduled and not self._stop_event.is_set():
                    self._scheduler_lock.wait()
                if self._stop_event.is_set():
                    return
                user_id, due = min(self._scheduled.items(), key=lambda item: item[1])
                wait_for = due - self.clock()
                if wait_for > 0:
                    self._scheduler_lock.wait(timeout=min(wait_for, 60.0))
                    continue
                self._scheduled.pop(user_id, None)
                self._requested.discard(user_id)
                self._running = user_id
                self._published = False
            try:
                self.sync_once(user_id)
            except Exception as exc:
                # Keep unexpected failures on the same durable retry path as
                # ordinary offline errors. The fixed text avoids persisting
                # exception details that could contain local or remote data.
                _log.debug(
                    "cloud sync cycle failed for user %s (%s)",
                    user_id,
                    type(exc).__name__,
                )
                if self._state_enabled(user_id):
                    try:
                        self._record_failure(
                            user_id, "Cloud sync encountered an unexpected error."
                        )
                    except Exception:
                        # If the state store itself is unavailable, preserve the
                        # worker; a later import or restart can schedule again.
                        pass
            with self._installation_guard:
                # The operation in the way requeues this rider when it is done.
                # The mark goes only together with that request, so there is no
                # moment at which skipping here could lose the cycle, and
                # queueing it now would only spin until the lock is free.
                skipped = user_id in self._deferred_syncs
                if skipped:
                    with self._scheduler_lock:
                        self._running = None
                        # Quitting now would still cut this sync short, unless
                        # it only retries one that has already failed.
                        if user_id not in self._failed:
                            self._requested.add(user_id)
            if skipped:
                continue
            try:
                state = db.get_cloud_sync_state(user_id, path=self.path)
            except Exception as exc:
                _log.debug(
                    "cloud sync requeue state read failed for user %s (%s)",
                    user_id,
                    type(exc).__name__,
                )
                due = self.clock() + self.periodic_interval_seconds
                self._finish_cycle(user_id, failed=True)
            else:
                self._finish_cycle(
                    user_id,
                    failed=bool(state["enabled"])
                    and state["next_retry_at"] is not None,
                )
                if not state["enabled"]:
                    continue
                if state["next_retry_at"] is not None:
                    due = float(state["next_retry_at"])
                else:
                    due = self.clock() + self.periodic_interval_seconds
                schedule = self._edit_schedule(user_id)
                pull_due = schedule.next_due(self.clock())
                if state["next_retry_at"] is not None:
                    pull_due = max(pull_due, float(state["next_retry_at"]))
                due = min(due, pull_due)
            with self._scheduler_lock:
                current = self._scheduled.get(user_id)
                self._scheduled[user_id] = (
                    due if current is None else min(current, due)
                )
                self._scheduler_lock.notify_all()
