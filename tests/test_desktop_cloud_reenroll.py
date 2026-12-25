"""Re-enrolling a desktop must republish everything into the new cloud scope."""
import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient

from wattracker import db
from wattracker.cloud import client as cloud_client
from wattracker.cloud.api import CloudConfig, CloudState, create_cloud_app
from wattracker.cloud.client import CloudEnrollmentError
from wattracker.cloud.credentials import CloudCredentialStore, CloudCredentialUnavailable
from wattracker.cloud.desktop_sync import (
    CloudInstallationBusy,
    CloudInstallationIncomplete,
    DesktopCloudSync,
)
from wattracker.cloud.security import MemorySecurityStateBackend, generate_signing_keypair
from wattracker.cloud.snapshot import snapshot_batch, snapshot_objects

READ_ENDPOINT = "https://read.example"
SYNC_ENDPOINT = "https://sync.example"
SYNC_ROUTE = "/api/v1/sync/batches"

pytest.importorskip("cryptography")


class MemorySecrets:
    def __init__(self):
        self.values = {}

    def get(self, account):
        return self.values.get(account)

    def set(self, account, value):
        self.values[account] = value

    def delete(self, account):
        self.values.pop(account, None)


class Cloud:
    """The real cloud app, split into planes, behind an in-process transport."""

    def __init__(
        self, secret=b"reenroll-test-server-secret-32-bytes",
        read_endpoint=READ_ENDPOINT, sync_endpoint=SYNC_ENDPOINT,
    ):
        self.read_endpoint, self.sync_endpoint = read_endpoint, sync_endpoint
        common = dict(
            server_secret=secret, operator_token="operator-token",
            require_gateway_proof=False, require_verified_subject=False,
            clock=lambda: 1_000, allow_account_wipe=True,
        )
        backend = MemorySecurityStateBackend()
        read = CloudConfig(plane="read", sync_endpoint=sync_endpoint, **common)
        sync = CloudConfig(plane="sync", **common)
        self.state = CloudState.create(sync, security_backend=backend)
        self.read = TestClient(create_cloud_app(
            read, state=CloudState.create(read, security_backend=backend),
        ))
        self.sync = TestClient(create_cloud_app(sync, state=self.state))
        self.pushed_by = []
        self.issued = set()

    def transport(self, url, headers, body, method="POST"):
        plane, path = (
            (self.read, url[len(self.read_endpoint):])
            if url.startswith(self.read_endpoint)
            else (self.sync, url[len(self.sync_endpoint):])
        )
        if path == SYNC_ROUTE:
            self.pushed_by.append(headers["X-Writer-Credential"])
        response = plane.request(method, path, headers=headers, content=body)
        if path == "/api/v1/enrollment/complete" and response.status_code == 200:
            self.issued.add(response.json()["credential"])
        return response.status_code, response.content

    transport.supports_method = True

    def invite(self):
        response = self.read.post(
            "/api/v1/enrollment/start", headers={"X-Operator-Token": "operator-token"},
        )
        assert response.status_code == 200, response.text
        return response.json()["invitation"]

    def object_ids(self, credentials):
        writer = self.state.credentials.authenticate_writer(
            credentials.credential_id, credentials.subscription_key,
        )
        return {obj.object_id for obj in self.state.store.list_objects(
            writer.namespace, writer.local_user_scope, limit=101,
        )}


class TwoClouds:
    """An old and a new deployment, recording which writer reaches which."""

    def __init__(self):
        self.old = Cloud()
        self.new = Cloud(
            b"another-deployment-server-secret-32b",
            "https://read.new.example", "https://sync.new.example",
        )
        self.sent, self.misdirected = [], []

    def transport(self, url, headers, body, method="POST"):
        cloud = self.new if ".new.example" in url else self.old
        response = cloud.transport(url, headers, body, method)
        writer = headers.get("X-Writer-Credential")
        if writer is not None:
            self.sent.append((url, writer))
            # Recorded, because the client would swallow an assertion here.
            if writer not in cloud.issued:
                self.misdirected.append(url)
        return response

    transport.supports_method = True


class Held:
    """Lets one request reach the cloud, then delays its response."""

    def __init__(self, cloud, suffix, method="POST"):
        self.cloud, self.suffix, self.method = cloud, suffix, method
        self.reached, self.release = threading.Event(), threading.Event()

    def transport(self, url, headers, body, method="POST"):
        response = self.cloud.transport(url, headers, body, method)
        if (
            url.endswith(self.suffix) and method == self.method
            and not self.reached.is_set()
        ):
            self.reached.set()
            assert self.release.wait(20)
        return response

    transport.supports_method = True


def _in_thread(target, *args):
    """Run ``target`` and return its thread and a list for its outcome."""
    outcome = []

    def run():
        try:
            outcome.append(target(*args))
        except Exception as exc:
            outcome.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome


def _wait_for(condition):
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.005)


def _pair_phone(cloud, desktop, user_id):
    pairing = desktop.mint_pairing_code(user_id)
    assert pairing["installation"] == desktop.status(user_id).installation
    code = pairing["pairing_code"]
    response = cloud.read.post("/api/v1/devices/pair", json={
        "code": code, "label": "phone",
        "public_key": generate_signing_keypair()[1].hex(),
    })
    assert response.status_code == 200, response.text
    return response.json()["device_credential"]


def _every_cloud_operation(desktop, user_id):
    device = "d" * 64
    return [
        lambda: desktop.list_devices(user_id),
        lambda: desktop.mint_pairing_code(user_id),
        lambda: desktop.revoke_device(user_id, device),
        lambda: desktop.set_device_capabilities(user_id, device, True),
        lambda: desktop.wipe_cloud_data(user_id),
    ]


def _add_ride(path, user_id, number):
    db.insert_activity(
        user_id,
        {
            "dedup_hash": f"reenroll-{user_id}-{number}",
            "filename": f"ride-{number}.fit",
            "start_time": f"2026-08-{number:02d}T10:00:00",
            "duration_s": 600,
            "distance_m": 10_000.0,
            "avg_power": 180.0,
            "avg_hr": 140.0,
        },
        path=path,
    )


def _database(tmp_path, *, rides=3):
    path = str(tmp_path / "desktop.db")
    db.init_db(path)
    user_id = db.create_user("rider", "not-a-password", path=path)
    for number in range(1, rides + 1):
        _add_ride(path, user_id, number)
    return path, user_id


def _desktop(path, cloud, secrets, **options):
    return DesktopCloudSync(
        path, CloudCredentialStore(secrets), transport=cloud.transport,
        include_derived=False, clock=lambda: 1_000, **options,
    )


def _enroll_and_sync(desktop, cloud, user_id):
    desktop.enroll(user_id, READ_ENDPOINT, cloud.invite())
    desktop.set_enabled(user_id, True)
    results = desktop.sync_once(user_id)
    assert results and all(result.ok for result in results)
    return desktop.credential_store.load_writer(user_id=user_id)


def _local_ids(path, user_id):
    ids = {obj.object_id for obj in snapshot_objects(
        path, user_id, limit=1_000, include_streams=True, include_derived=False,
    )}
    assert ids
    return ids


def _publication(path, user_id):
    with sqlite3.connect(path) as conn:
        return {
            table: conn.execute(
                f"SELECT * FROM {table} WHERE user_id = ? ORDER BY 1, 2, 3"
                if table != "cloud_publication_state"
                else f"SELECT * FROM {table} WHERE user_id = ?",
                (user_id,),
            ).fetchall()
            for table in (
                "cloud_publication_ledger", "cloud_publication_pending",
                "cloud_publication_state",
            )
        }


def _copy_database(source, target):
    with sqlite3.connect(source) as src, sqlite3.connect(target) as dst:
        src.backup(dst)


def test_restored_database_republishes_everything_to_a_fresh_cloud(tmp_path):
    path, user_id = _database(tmp_path)
    old_cloud = Cloud()
    _enroll_and_sync(_desktop(path, old_cloud, MemorySecrets()), old_cloud, user_id)
    # A batch prepared for the old cloud whose response never arrived.
    _add_ride(path, user_id, 9)
    assert snapshot_batch(path, user_id, include_derived=False) is not None
    edit = (user_id, "a" * 32, "2026-08-02T00:00:00+00:00", "applied", 0)
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO cloud_applied_rpe_edits VALUES (?, ?, ?, ?, ?)", edit)

    restored = str(tmp_path / "restored.db")
    _copy_database(path, restored)
    new_cloud = Cloud(b"another-deployment-server-secret-32b")
    desktop = _desktop(restored, new_cloud, MemorySecrets())
    desktop.enroll(user_id, READ_ENDPOINT, new_cloud.invite())

    assert desktop.status(user_id).last_success is None
    writer = desktop.credential_store.load_writer(user_id=user_id)
    results = desktop.sync_once(user_id)
    assert results and all(result.ok for result in results)
    assert new_cloud.object_ids(writer) == _local_ids(restored, user_id)
    with sqlite3.connect(restored) as conn:
        assert conn.execute("SELECT * FROM cloud_applied_rpe_edits").fetchall() == [edit]


def test_reenrolling_recovers_an_older_database_stuck_on_a_stale_revision(tmp_path):
    cloud, secrets = Cloud(), MemorySecrets()
    path, user_id = _database(tmp_path)
    desktop = _desktop(path, cloud, secrets)
    _enroll_and_sync(desktop, cloud, user_id)
    older = str(tmp_path / "older.db")
    _copy_database(path, older)
    _add_ride(path, user_id, 8)
    assert desktop.sync_once(user_id)[0].ok

    _add_ride(older, user_id, 9)
    desktop = _desktop(older, cloud, secrets)
    for _attempt in range(2):
        assert [r.status_code for r in desktop.sync_once(user_id)] == [409]

    writer = _enroll_and_sync(desktop, cloud, user_id)
    assert cloud.object_ids(writer) == _local_ids(older, user_id)
    status = desktop.status(user_id)
    assert (status.retry, status.last_error, status.pending) == (0, None, 0)


def test_reenrolling_resets_only_the_old_installations_pull_state(tmp_path):
    cloud = Cloud()
    path, user_id = _database(tmp_path)
    desktop = _desktop(path, cloud, MemorySecrets())
    _enroll_and_sync(desktop, cloud, user_id)
    desktop._edit_schedule(user_id).unsupported(1_000)
    desktop._devices_cache[user_id] = [{"credential_id": "d" * 64}]
    assert not desktop._edit_schedule(user_id).due(1_000)

    desktop.enroll(user_id, READ_ENDPOINT, cloud.invite())

    assert desktop._edit_schedule(user_id).due(1_000)
    assert desktop.status(user_id).devices == []


def test_reenrolling_leaves_another_local_users_publication_alone(tmp_path):
    cloud = Cloud()
    path, first = _database(tmp_path)
    second = db.create_user("second", "not-a-password", path=path)
    _add_ride(path, second, 1)
    desktop = _desktop(path, cloud, MemorySecrets())
    _enroll_and_sync(desktop, cloud, first)
    second_writer = _enroll_and_sync(desktop, cloud, second)
    _add_ride(path, second, 2)
    assert snapshot_batch(path, second, include_derived=False) is not None
    before = _publication(path, second)
    assert all(before.values())
    state = db.get_cloud_sync_state(second, path=path)

    _enroll_and_sync(desktop, cloud, first)

    assert _publication(path, second) == before
    assert db.get_cloud_sync_state(second, path=path) == state
    assert desktop.credential_store.load_writer(user_id=second) == second_writer


def test_rejected_enrollment_leaves_the_installation_intact(tmp_path):
    cloud = Cloud()
    path, user_id = _database(tmp_path)
    desktop = _desktop(path, cloud, MemorySecrets())
    writer = _enroll_and_sync(desktop, cloud, user_id)
    _add_ride(path, user_id, 9)
    assert snapshot_batch(path, user_id, include_derived=False) is not None
    before = _publication(path, user_id)
    assert all(before.values())
    state = db.get_cloud_sync_state(user_id, path=path)

    with pytest.raises(CloudEnrollmentError):
        desktop.enroll(user_id, READ_ENDPOINT, "I" * 32)

    assert _publication(path, user_id) == before
    assert db.get_cloud_sync_state(user_id, path=path) == state
    assert desktop.credential_store.load_writer(user_id=user_id) == writer


@pytest.mark.parametrize("stored", [False, True], ids=["not-stored", "stored-then-raised"])
def test_credential_store_failure_never_pairs_new_writer_with_old_ledger(tmp_path, stored):
    class FailingSecrets(MemorySecrets):
        failing = False

        def set(self, account, value):
            failing = self.failing and account.startswith("writer-credentials")
            if stored or not failing:
                super().set(account, value)
            if failing:
                raise CloudCredentialUnavailable("OS secure storage is unavailable")

    cloud, secrets = Cloud(), FailingSecrets()
    path, user_id = _database(tmp_path)
    desktop = _desktop(path, cloud, secrets)
    writer = _enroll_and_sync(desktop, cloud, user_id)
    before = _publication(path, user_id)
    state = db.get_cloud_sync_state(user_id, path=path)

    secrets.failing = True
    with pytest.raises(CloudCredentialUnavailable):
        desktop.enroll(user_id, READ_ENDPOINT, cloud.invite())
    secrets.failing = False

    assert _publication(path, user_id) == before
    if not stored:
        assert db.get_cloud_sync_state(user_id, path=path) == state
        _add_ride(path, user_id, 9)
        assert desktop.sync_once(user_id)[0].ok
        assert cloud.object_ids(writer) == _local_ids(path, user_id)
        return
    # The new writer is live, so its empty scope must not look up to date.
    assert desktop.sync_once(user_id) == []
    assert desktop.status(user_id).last_error == str(CloudInstallationIncomplete())
    writer = _enroll_and_sync(desktop, cloud, user_id)
    assert cloud.object_ids(writer) == _local_ids(path, user_id)


class LockingSecrets(MemorySecrets):
    """A keyring that fails on the writer record after the probe passed.

    ``refuse`` and ``store`` lock it at the first write, which leaves unknown
    what it holds; ``lose`` deletes the old record; ``locked`` starts locked.
    """

    def __init__(self):
        super().__init__()
        self.mode = None

    @property
    def mode(self):
        return self._mode

    @mode.setter
    def mode(self, mode):
        self._mode, self._locked = mode, mode == "locked"

    def get(self, account):
        if self._locked and account.startswith("writer-credentials"):
            raise CloudCredentialUnavailable("OS secure storage is unavailable")
        return super().get(account)

    def set(self, account, value):
        if self.mode is None or not account.startswith("writer-credentials"):
            return super().set(account, value)
        self._locked = self.mode != "lose"
        if self.mode == "store":
            super().set(account, value)
        elif self.mode == "lose":
            self.delete(account)
        raise CloudCredentialUnavailable("OS secure storage is unavailable")


@pytest.mark.parametrize("attempts", [1, 2])
def test_locked_keyring_does_not_disable_the_working_installation(tmp_path, attempts):
    cloud, secrets = Cloud(), LockingSecrets()
    path, user_id = _database(tmp_path)
    desktop = _desktop(path, cloud, secrets)
    # No sync in between: a finished enrollment must not leave its writer listed
    # as one that a failed swap was storing.
    desktop.enroll(user_id, READ_ENDPOINT, cloud.invite())
    desktop.set_enabled(user_id, True)
    writer = desktop.credential_store.load_writer(user_id=user_id)

    secrets.mode = "refuse"
    with pytest.raises(CloudCredentialUnavailable):
        desktop.enroll(user_id, READ_ENDPOINT, cloud.invite())
    if attempts == 2:
        with pytest.raises(CloudInstallationIncomplete):
            desktop.enroll(user_id, READ_ENDPOINT, cloud.invite())
    # Nobody can tell yet which credential is stored, so nothing is sent.
    assert desktop.sync_once(user_id) == []
    assert db.get_cloud_sync_state(user_id, path=path)["sync_endpoint"] is None
    assert cloud.pushed_by == []

    secrets.mode = None
    assert [r.ok for r in desktop.sync_once(user_id)] == [True]
    assert set(cloud.pushed_by) == {writer.credential_id}
    assert cloud.object_ids(writer) == _local_ids(path, user_id)
    assert desktop.status(user_id).last_error is None


@pytest.mark.parametrize("last_mode", ["store", "lose"])
def test_locked_keyring_never_reopens_without_the_old_credential(tmp_path, last_mode):
    cloud, secrets = Cloud(), LockingSecrets()
    path, user_id = _database(tmp_path)
    desktop = _desktop(path, cloud, secrets)
    _enroll_and_sync(desktop, cloud, user_id)
    _add_ride(path, user_id, 9)
    cloud.pushed_by.clear()

    # The credential changes hands on the first attempt; the second attempt
    # must not mistake what the first one left behind for the old writer.
    for secrets.mode in (last_mode, "refuse"):
        with pytest.raises(CloudCredentialUnavailable):
            desktop.enroll(user_id, READ_ENDPOINT, cloud.invite())
    secrets.mode = None

    assert not any(r.ok for r in desktop.sync_once(user_id))
    assert db.get_cloud_sync_state(user_id, path=path)["sync_endpoint"] is None
    assert cloud.pushed_by == []
    assert desktop.status(user_id).last_error

    writer = _enroll_and_sync(desktop, cloud, user_id)
    assert cloud.object_ids(writer) == _local_ids(path, user_id)


def test_unreadable_keyring_refuses_before_anything_changes(tmp_path):
    cloud, secrets = Cloud(), LockingSecrets()
    path, user_id = _database(tmp_path)
    desktop = _desktop(path, cloud, secrets)
    # No operation in between: a finished enrollment must not leave a record
    # that makes the next one look unfinished.
    desktop.enroll(user_id, READ_ENDPOINT, cloud.invite())
    writer = desktop.credential_store.load_writer(user_id=user_id)
    state, invitation = db.get_cloud_sync_state(user_id, path=path), cloud.invite()

    secrets.mode = "locked"
    with pytest.raises(CloudCredentialUnavailable):
        desktop.enroll(user_id, READ_ENDPOINT, invitation)
    assert db.get_cloud_sync_state(user_id, path=path) == state

    # Also after a restart, which forgets anything held in memory.
    secrets.mode = None
    desktop = _desktop(path, cloud, secrets)
    assert desktop.list_devices(user_id) == []
    assert desktop.credential_store.load_writer(user_id=user_id) == writer
    assert desktop.enroll(user_id, READ_ENDPOINT, invitation).enrolled


def test_damaged_credential_can_still_be_replaced(tmp_path):
    cloud, secrets = Cloud(), MemorySecrets()
    path, user_id = _database(tmp_path)
    desktop = _desktop(path, cloud, secrets)
    _enroll_and_sync(desktop, cloud, user_id)
    secrets.values[f"writer-credentials:user:{user_id}"] = "damaged"
    assert not desktop.status(user_id).enrolled

    writer = _enroll_and_sync(desktop, cloud, user_id)
    assert cloud.object_ids(writer) == _local_ids(path, user_id)


def test_swap_writes_are_durable_before_anything_relies_on_them(tmp_path, monkeypatch):
    cloud, secrets = Cloud(), LockingSecrets()
    path, user_id = _database(tmp_path)
    desktop = _desktop(path, cloud, secrets)
    _enroll_and_sync(desktop, cloud, user_id)
    events, connect = [], db.connect

    class Recording:
        """Notes how each commit that changed something was synchronized."""

        def __init__(self, conn):
            self._conn, self._changes = conn, conn.total_changes

        def __getattr__(self, name):
            return getattr(self._conn, name)

        def commit(self):
            self._conn.commit()
            if self._conn.total_changes != self._changes:
                events.append(("commit", *(
                    self._conn.execute(f"PRAGMA {name}").fetchone()[0]
                    for name in ("synchronous", "fullfsync", "checkpoint_fullfsync")
                )))

    monkeypatch.setattr(db, "connect", lambda *a, **k: Recording(connect(*a, **k)))
    save_writer = desktop.credential_store.save_writer

    def recorded_save(*args, **kwargs):
        events.append("keyring")
        save_writer(*args, **kwargs)

    monkeypatch.setattr(desktop.credential_store, "save_writer", recorded_save)
    durable = ("commit", 2, 1, 1)
    desktop.enroll(user_id, READ_ENDPOINT, cloud.invite())
    # Marker, credential, ledger, endpoints.
    assert events == [durable, "keyring", durable, durable]

    # A refused swap: marker, credential, restored endpoints.
    events.clear()
    secrets.mode = "refuse"
    with pytest.raises(CloudCredentialUnavailable):
        desktop.enroll(user_id, READ_ENDPOINT, cloud.invite())
    secrets.mode = None
    assert desktop.list_devices(user_id) == []
    assert events == [durable, "keyring", durable]

    # Ordinary writes stay cheap, but may not retire a durable one unsafely.
    events.clear()
    desktop.set_enabled(user_id, False)
    assert events == [("commit", 1, 0, 1)]
    with desktop._snapshot_gate_lock:
        gate = desktop._snapshot_gate_connection_locked()
        assert gate.execute("PRAGMA checkpoint_fullfsync").fetchone()[0] == 1


def test_concurrent_state_updates_do_not_undo_each_other(tmp_path, monkeypatch):
    path, user_id = _database(tmp_path)
    db.save_cloud_sync_state(user_id, {"sync_endpoint": "https://old.example"}, path=path)
    about_to_write, resume = threading.Event(), threading.Event()
    connect = db.connect

    def pausing_connect(*args, **kwargs):
        conn = connect(*args, **kwargs)
        if threading.current_thread() is toggle:
            def pause(statement):
                if statement.startswith("INSERT INTO cloud_sync_state"):
                    about_to_write.set()
                    resume.wait(10)
            conn.set_trace_callback(pause)
        return conn

    toggle = threading.Thread(target=db.save_cloud_sync_state, args=(
        user_id, {"enabled": True}), kwargs={"path": path})
    swap = threading.Thread(target=db.save_cloud_sync_state, args=(
        user_id, {"sync_endpoint": "https://new.example"}), kwargs={"path": path})
    monkeypatch.setattr(db, "connect", pausing_connect)
    toggle.start()
    assert about_to_write.wait(10)
    swap.start()
    # Without the write lock the swap lands here, between the read and write.
    swap.join(timeout=0.5)
    resume.set()
    toggle.join(timeout=20)
    swap.join(timeout=20)

    state = db.get_cloud_sync_state(user_id, path=path)
    assert (state["enabled"], state["sync_endpoint"]) == (True, "https://new.example")


def test_crash_after_storing_the_credential_is_visible_and_recoverable(
    tmp_path, monkeypatch,
):
    class Crash(BaseException):
        pass

    def crash(*_args, **_kwargs):
        raise Crash

    cloud, secrets = Cloud(), MemorySecrets()
    path, user_id = _database(tmp_path)
    desktop = _desktop(path, cloud, secrets)
    old_writer = _enroll_and_sync(desktop, cloud, user_id)
    with monkeypatch.context() as patch:
        patch.setattr("wattracker.cloud.desktop_sync.clear_snapshot_publication", crash)
        with pytest.raises(Crash):
            desktop.enroll(user_id, READ_ENDPOINT, cloud.invite())

    restarted = _desktop(path, cloud, secrets)
    assert restarted.credential_store.load_writer(user_id=user_id) != old_writer
    assert restarted.sync_once(user_id) == []
    status = restarted.status(user_id)
    assert status.last_error == str(CloudInstallationIncomplete())
    assert not status.enrolled

    writer = _enroll_and_sync(restarted, cloud, user_id)
    assert cloud.object_ids(writer) == _local_ids(path, user_id)


def test_sync_in_flight_cannot_refill_the_ledger_for_the_old_installation(
    tmp_path, monkeypatch,
):
    cloud = Cloud()
    path, user_id = _database(tmp_path, rides=6)
    desktop = _desktop(path, cloud, MemorySecrets(), batch_limit=2)
    desktop.enroll(user_id, READ_ENDPOINT, cloud.invite())
    db.save_cloud_sync_state(user_id, {"enabled": True}, path=path)
    old_writer = desktop.credential_store.load_writer(user_id=user_id)
    invitation = cloud.invite()
    enrolling = threading.Thread(
        target=desktop.enroll, args=(user_id, READ_ENDPOINT, invitation),
    )
    build, builds = cloud_client.build_snapshot_batch, []

    def build_while_enrolling(*args, **kwargs):
        builds.append(None)
        if len(builds) == 2:
            enrolling.start()
            _wait_for(lambda: desktop._installation_waiters[user_id])
        return build(*args, **kwargs)

    monkeypatch.setattr(cloud_client, "build_snapshot_batch", build_while_enrolling)
    assert all(result.ok for result in desktop.sync_once(user_id))
    enrolling.join(timeout=10)
    assert not enrolling.is_alive()

    # The old upload stopped at the page boundary instead of running to the end.
    assert cloud.pushed_by == [old_writer.credential_id]
    assert user_id in desktop._scheduled
    writer = desktop.credential_store.load_writer(user_id=user_id)
    assert writer != old_writer
    assert all(result.ok for result in desktop.sync_once(user_id))
    assert cloud.object_ids(writer) == _local_ids(path, user_id)


@pytest.mark.parametrize("interruption", ["stored-then-raised", "process-died"])
def test_unfinished_swap_sends_the_new_credential_nowhere(
    tmp_path, monkeypatch, interruption,
):
    clouds, secrets = TwoClouds(), MemorySecrets()
    path, user_id = _database(tmp_path)
    desktop = _desktop(path, clouds, secrets)
    old_writer = _enroll_and_sync(desktop, clouds.old, user_id)
    failure = {
        "stored-then-raised": CloudCredentialUnavailable, "process-died": KeyboardInterrupt,
    }[interruption]
    save_writer = desktop.credential_store.save_writer

    def save_then_fail(credentials, user_id=None):
        save_writer(credentials, user_id=user_id)
        raise failure("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(desktop.credential_store, "save_writer", save_then_fail)
        with pytest.raises(failure):
            desktop.enroll(user_id, clouds.new.read_endpoint, clouds.new.invite())
    if interruption == "process-died":
        desktop = _desktop(path, clouds, secrets)
    assert desktop.credential_store.load_writer(user_id=user_id) != old_writer
    state = db.get_cloud_sync_state(user_id, path=path)
    assert (state["read_endpoint"], state["sync_endpoint"]) == (None, None)

    clouds.sent.clear()
    assert desktop.sync_once(user_id) == []
    for operation in _every_cloud_operation(desktop, user_id):
        with pytest.raises(CloudInstallationIncomplete):
            operation()
    assert clouds.sent == []
    # Refusing the wipe must also keep the credential.
    assert desktop.status(user_id).last_error == str(CloudInstallationIncomplete())
    assert desktop.credential_store.load_writer(user_id=user_id) is not None

    desktop.enroll(user_id, clouds.new.read_endpoint, clouds.new.invite())
    assert all(result.ok for result in desktop.sync_once(user_id))
    writer = desktop.credential_store.load_writer(user_id=user_id)
    assert clouds.new.object_ids(writer) == _local_ids(path, user_id)
    assert desktop.list_devices(user_id) == []
    assert clouds.misdirected == []


def test_refused_swap_between_deployments_restores_both_old_endpoints(tmp_path):
    clouds, secrets = TwoClouds(), LockingSecrets()
    path, user_id = _database(tmp_path)
    desktop = _desktop(path, clouds, secrets)
    _enroll_and_sync(desktop, clouds.old, user_id)
    phone = _pair_phone(clouds.old, desktop, user_id)

    secrets.mode = "refuse"
    with pytest.raises(CloudCredentialUnavailable):
        desktop.enroll(user_id, clouds.new.read_endpoint, clouds.new.invite())
    clouds.sent.clear()
    with pytest.raises(CloudInstallationIncomplete):
        desktop.list_devices(user_id)
    assert clouds.sent == []

    # Device management alone recovers the installation, also with sync off.
    secrets.mode = None
    desktop.set_enabled(user_id, False)
    assert desktop.revoke_device(user_id, phone) is True
    state = db.get_cloud_sync_state(user_id, path=path)
    assert (state["read_endpoint"], state["sync_endpoint"]) == (
        READ_ENDPOINT, SYNC_ENDPOINT,
    )
    assert clouds.misdirected == []


def test_restore_ignores_the_writer_of_another_unfinished_swap(tmp_path):
    clouds, secrets = TwoClouds(), LockingSecrets()
    path, user_id = _database(tmp_path)
    desktop = _desktop(path, clouds, secrets)
    _enroll_and_sync(desktop, clouds.old, user_id)
    secrets.mode = "refuse"
    with pytest.raises(CloudCredentialUnavailable):
        desktop.enroll(user_id, clouds.new.read_endpoint, clouds.new.invite())
    secrets.mode = None

    # A second process on the same database dies right after its keyring write.
    other = _desktop(path, clouds, secrets)
    save_writer = other.credential_store.save_writer

    def save_then_die(credentials, user_id=None):
        save_writer(credentials, user_id=user_id)
        raise KeyboardInterrupt

    other.credential_store.save_writer = save_then_die
    with pytest.raises(KeyboardInterrupt):
        other.enroll(user_id, clouds.new.read_endpoint, clouds.new.invite())

    clouds.sent.clear()
    assert desktop.sync_once(user_id) == []
    with pytest.raises(CloudInstallationIncomplete):
        desktop.list_devices(user_id)
    assert db.get_cloud_sync_state(user_id, path=path)["read_endpoint"] is None
    assert clouds.sent == []


def test_restore_yields_to_an_enrollment_finished_after_the_keyring_read(tmp_path):
    clouds, secrets = TwoClouds(), LockingSecrets()
    path, user_id = _database(tmp_path)
    desktop = _desktop(path, clouds, secrets)
    _enroll_and_sync(desktop, clouds.old, user_id)
    secrets.mode = "refuse"
    with pytest.raises(CloudCredentialUnavailable):
        desktop.enroll(user_id, clouds.new.read_endpoint, clouds.new.invite())
    secrets.mode = None

    other = _desktop(path, clouds, secrets)
    stored_writer_id = desktop.credential_store.stored_writer_id

    def read_then_lose_the_race(user_id=None):
        stored = stored_writer_id(user_id=user_id)
        desktop.credential_store.stored_writer_id = stored_writer_id
        other.enroll(user_id, clouds.new.read_endpoint, clouds.new.invite())
        return stored

    desktop.credential_store.stored_writer_id = read_then_lose_the_race
    assert desktop.list_devices(user_id) == []
    state = db.get_cloud_sync_state(user_id, path=path)
    assert (state["read_endpoint"], state["sync_endpoint"]) == (
        clouds.new.read_endpoint, clouds.new.sync_endpoint,
    )
    assert clouds.misdirected == []


@pytest.mark.parametrize("retried", [False, True])
def test_late_restore_never_replaces_endpoints_stored_meanwhile(tmp_path, retried):
    clouds, secrets = TwoClouds(), LockingSecrets()
    path, user_id = _database(tmp_path)
    desktop = _desktop(path, clouds, secrets)
    _enroll_and_sync(desktop, clouds.old, user_id)
    secrets.mode = "refuse"
    with pytest.raises(CloudCredentialUnavailable):
        desktop.enroll(user_id, clouds.new.read_endpoint, clouds.new.invite())
    secrets.mode = None

    # A second desktop process on the same database finishes an enrollment.
    other = _desktop(path, clouds, secrets)
    other.enroll(user_id, clouds.new.read_endpoint, clouds.new.invite())
    if retried:
        # A further refused swap must fall back to those newer endpoints.
        secrets.mode = "refuse"
        with pytest.raises(CloudCredentialUnavailable):
            desktop.enroll(user_id, clouds.old.read_endpoint, clouds.old.invite())
        secrets.mode = None

    assert all(result.ok for result in desktop.sync_once(user_id))
    state = db.get_cloud_sync_state(user_id, path=path)
    assert (state["read_endpoint"], state["sync_endpoint"]) == (
        clouds.new.read_endpoint, clouds.new.sync_endpoint,
    )
    assert clouds.misdirected == []


def test_delayed_wipe_cannot_remove_the_replacement_writer(tmp_path):
    cloud = Cloud()
    path, user_id = _database(tmp_path)
    desktop = _desktop(path, cloud, MemorySecrets())
    old_writer = _enroll_and_sync(desktop, cloud, user_id)
    invitation = cloud.invite()
    held = Held(cloud, "/api/v1/account/wipe")
    desktop.transport = held.transport
    wiping, wiped = _in_thread(desktop.wipe_cloud_data, user_id)
    assert held.reached.wait(10)

    # A bounded wait refuses without spending the invitation.
    desktop.lock_wait_seconds = 0.05
    with pytest.raises(CloudInstallationBusy):
        desktop.enroll(user_id, READ_ENDPOINT, invitation)
    assert desktop.credential_store.load_writer(user_id=user_id) == old_writer

    desktop.lock_wait_seconds = 10
    enrolling, enrolled = _in_thread(desktop.enroll, user_id, READ_ENDPOINT, invitation)
    _wait_for(lambda: enrolled or desktop._installation_waiters[user_id])
    held.release.set()
    wiping.join(10)
    enrolling.join(10)

    assert wiped == [True]
    assert enrolled[0].enrolled
    desktop.set_enabled(user_id, True)
    assert all(result.ok for result in desktop.sync_once(user_id))
    writer = desktop.credential_store.load_writer(user_id=user_id)
    assert writer not in (None, old_writer)
    assert cloud.object_ids(writer) == _local_ids(path, user_id)


def test_delayed_device_list_cannot_describe_the_replacement_installation(tmp_path):
    cloud = Cloud()
    path, user_id = _database(tmp_path)
    desktop = _desktop(path, cloud, MemorySecrets())
    _enroll_and_sync(desktop, cloud, user_id)
    phone = _pair_phone(cloud, desktop, user_id)
    invitation = cloud.invite()
    held = Held(cloud, "/api/v1/devices", method="GET")
    desktop.transport = held.transport
    listing, listed = _in_thread(desktop.list_devices, user_id)
    assert held.reached.wait(10)
    enrolling, enrolled = _in_thread(desktop.enroll, user_id, READ_ENDPOINT, invitation)
    _wait_for(lambda: enrolled or desktop._installation_waiters[user_id])
    held.release.set()
    listing.join(10)
    enrolling.join(10)

    assert [device["credential_id"] for device in listed[0]] == [phone]
    assert enrolled[0].enrolled
    assert desktop.status(user_id).devices == []


@pytest.mark.parametrize("operation", range(5), ids=[
    "list", "pair", "revoke", "capabilities", "wipe",
])
def test_no_replacement_while_a_cloud_operation_is_in_flight(tmp_path, operation):
    cloud = Cloud()
    path, user_id = _database(tmp_path)
    desktop = _desktop(path, cloud, MemorySecrets())
    writer = _enroll_and_sync(desktop, cloud, user_id)
    invitation = cloud.invite()
    held = Held(cloud, "", method="GET" if operation == 0 else "POST")
    desktop.transport = held.transport
    running, _ = _in_thread(_every_cloud_operation(desktop, user_id)[operation])
    assert held.reached.wait(10)
    desktop.lock_wait_seconds = 0.05
    try:
        with pytest.raises(CloudInstallationBusy):
            desktop.enroll(user_id, READ_ENDPOINT, invitation)
        assert desktop.credential_store.load_writer(user_id=user_id) == writer
    finally:
        held.release.set()
        running.join(10)
    # Refused before it was spent.
    assert desktop.enroll(user_id, READ_ENDPOINT, invitation).enrolled


def test_one_riders_slow_operation_does_not_hold_up_another_rider(tmp_path):
    cloud = Cloud()
    path, first = _database(tmp_path)
    second = db.create_user("second", "not-a-password", path=path)
    _add_ride(path, second, 1)
    desktop = _desktop(path, cloud, MemorySecrets())
    _enroll_and_sync(desktop, cloud, first)
    _enroll_and_sync(desktop, cloud, second)
    _add_ride(path, second, 2)
    held = Held(cloud, "/api/v1/account/wipe")
    desktop.transport = held.transport
    wiping, wiped = _in_thread(desktop.wipe_cloud_data, first)
    assert held.reached.wait(10)
    desktop._scheduled.clear()

    # The only worker must get past the busy rider and serve the other one.
    results = []
    working, _ = _in_thread(
        lambda: results.extend((desktop.sync_once(first), desktop.sync_once(second))),
    )
    working.join(10)
    assert results[0] == [] and [r.ok for r in results[1]] == [True]
    assert first not in desktop._scheduled
    phone = _pair_phone(cloud, desktop, second)
    assert [d["credential_id"] for d in desktop.list_devices(second)] == [phone]
    writer = desktop.credential_store.load_writer(user_id=second)

    held.release.set()
    wiping.join(10)
    assert wiped == [True]
    assert first in desktop._scheduled  # the skipped cycle was requeued
    assert desktop.credential_store.load_writer(user_id=first) is None
    assert desktop.credential_store.load_writer(user_id=second) == writer
    assert desktop.status(second).devices[0]["credential_id"] == phone
    assert cloud.object_ids(writer) == _local_ids(path, second)


@pytest.mark.parametrize("release", ["while-skipped", "before-requeue-check"])
def test_worker_waits_for_a_busy_installation_without_spinning(tmp_path, release):
    cloud = Cloud()
    path, user_id = _database(tmp_path)
    desktop = _desktop(path, cloud, MemorySecrets())
    writer = _enroll_and_sync(desktop, cloud, user_id)
    _add_ride(path, user_id, 9)
    entered, leave, left = threading.Event(), threading.Event(), threading.Event()

    def hold():
        with desktop._installation(user_id):
            entered.set()
            assert leave.wait(20)
        left.set()

    holding, _ = _in_thread(hold)
    assert entered.wait(10)
    calls, sync_once = [], desktop.sync_once

    def counted(user_id):
        calls.append(None)
        results = sync_once(user_id)
        if release == "before-requeue-check" and len(calls) == 1:
            # The holder finishes between the refused cycle and the worker's
            # decision not to queue it again.
            leave.set()
            assert left.wait(10)
        return results

    desktop.sync_once = counted
    # An edit pull is due, so requeueing the rider would run it at once.
    desktop._edit_schedule(user_id).retry_pull()
    desktop.request_sync(user_id)
    desktop.start()
    try:
        if release == "while-skipped":
            _wait_for(lambda: calls)
            time.sleep(0.3)
            assert len(calls) == 1
            leave.set()
        holding.join(10)
        _wait_for(lambda: cloud.object_ids(writer) == _local_ids(path, user_id))
        assert len(calls) < 10
    finally:
        leave.set()
        desktop.stop()


@pytest.mark.parametrize("sync_endpoint", [SYNC_ENDPOINT, None], ids=["current", "migrated"])
def test_devices_stay_manageable_while_sync_is_off(tmp_path, sync_endpoint):
    cloud = Cloud()
    path, user_id = _database(tmp_path)
    desktop = _desktop(path, cloud, MemorySecrets())
    _enroll_and_sync(desktop, cloud, user_id)
    phone = _pair_phone(cloud, desktop, user_id)
    desktop.set_enabled(user_id, False)
    db.save_cloud_sync_state(user_id, {"sync_endpoint": sync_endpoint}, path=path)

    assert [d["credential_id"] for d in desktop.list_devices(user_id)] == [phone]
    assert desktop.set_device_capabilities(user_id, phone, True) is True
    assert desktop.revoke_device(user_id, phone) is True
    assert desktop.status(user_id).devices[0]["revoked"] is True
    assert desktop.mint_pairing_code(user_id) is None
    assert desktop.wipe_cloud_data(user_id) is True
