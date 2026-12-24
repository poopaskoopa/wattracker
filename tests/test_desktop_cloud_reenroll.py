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
from wattracker.cloud.desktop_sync import DesktopCloudSync
from wattracker.cloud.security import MemorySecurityStateBackend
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

    def __init__(self, secret=b"reenroll-test-server-secret-32-bytes"):
        common = dict(
            server_secret=secret, operator_token="operator-token",
            require_gateway_proof=False, require_verified_subject=False,
            clock=lambda: 1_000,
        )
        backend = MemorySecurityStateBackend()
        read = CloudConfig(plane="read", sync_endpoint=SYNC_ENDPOINT, **common)
        sync = CloudConfig(plane="sync", **common)
        self.state = CloudState.create(sync, security_backend=backend)
        self.read = TestClient(create_cloud_app(
            read, state=CloudState.create(read, security_backend=backend),
        ))
        self.sync = TestClient(create_cloud_app(sync, state=self.state))
        self.pushed_by = []

    def transport(self, url, headers, body, method="POST"):
        plane, path = (
            (self.read, url[len(READ_ENDPOINT):]) if url.startswith(READ_ENDPOINT)
            else (self.sync, url[len(SYNC_ENDPOINT):])
        )
        if path == SYNC_ROUTE:
            self.pushed_by.append(headers["X-Writer-Credential"])
        response = plane.request(method, path, headers=headers, content=body)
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
    assert [r.ok for r in desktop.sync_once(user_id)] == [False]
    assert desktop.status(user_id).last_error == "Cloud sync endpoint is not configured."
    writer = _enroll_and_sync(desktop, cloud, user_id)
    assert cloud.object_ids(writer) == _local_ids(path, user_id)


class LockingSecrets(MemorySecrets):
    """A keyring that can refuse the writer record after the probe passed."""

    mode = None

    def get(self, account):
        if self.mode in ("refuse", "store") and account.startswith("writer-credentials"):
            raise CloudCredentialUnavailable("OS secure storage is unavailable")
        return super().get(account)

    def set(self, account, value):
        if self.mode is None or not account.startswith("writer-credentials"):
            return super().set(account, value)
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
    for _attempt in range(attempts):
        with pytest.raises(CloudCredentialUnavailable):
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
    assert [r.ok for r in restarted.sync_once(user_id)] == [False]
    status = restarted.status(user_id)
    assert status.last_error == "Cloud sync endpoint is not configured."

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
            deadline = time.monotonic() + 10
            while enrolling.is_alive() and user_id not in desktop._replacing:
                assert time.monotonic() < deadline
                time.sleep(0.005)
        return build(*args, **kwargs)

    monkeypatch.setattr(cloud_client, "build_snapshot_batch", build_while_enrolling)
    assert all(result.ok for result in desktop.sync_once(user_id))
    enrolling.join(timeout=10)
    assert not enrolling.is_alive()

    # The old upload stopped at the page boundary instead of running to the end.
    assert cloud.pushed_by == [old_writer.credential_id]
    writer = desktop.credential_store.load_writer(user_id=user_id)
    assert writer != old_writer
    assert all(result.ok for result in desktop.sync_once(user_id))
    assert cloud.object_ids(writer) == _local_ids(path, user_id)
