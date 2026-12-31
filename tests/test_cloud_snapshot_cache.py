"""Snapshot builds: one consistent read, and no stale reuse between builds."""

import datetime as dt
import hashlib
import json
import sys

import pytest

from wattracker import db
from wattracker.cloud import snapshot as snapshot_module
from wattracker.cloud.snapshot import (
    _all_snapshot_objects,
    _RideCache,
    commit_snapshot_batch,
    snapshot_batch,
    snapshot_objects,
    snapshot_publish_pages,
)

# Digest of every ride object from _history(), recorded from the publisher as
# it was before results were cached (one full rebuild per 1,000-object page).
RIDE_OBJECTS_DIGEST = "a6f9cc6e27318a97a5bc7c087db3c4bb9e3624b6ee414a8cf1428751daf48709"

_START = dt.datetime(2026, 8, 20, 10)


@pytest.fixture(autouse=True)
def _cold_cache():
    snapshot_module._ride_cache.clear()
    yield
    snapshot_module._ride_cache.clear()


def _streams(number, seconds):
    power = [float(150 + (index * (7 + number)) % 190) for index in range(seconds)]
    heartrate = [110 + (index // 30 + number) % 70 for index in range(seconds)]
    power[5] = None
    heartrate[9] = None
    # Real rides carry ISO timestamps; include a recording gap.
    start = _START + dt.timedelta(days=number)
    time = [
        (start + dt.timedelta(seconds=index + (60 if index > 400 else 0))).isoformat()
        for index in range(seconds)
    ]
    return {
        "time": time, "power": power, "heartrate": heartrate,
        "cadence": [80 + index % 13 for index in range(seconds)],
        "altitude": [100 + index / 7 for index in range(seconds)],
    }


def _ride(path, user_id, number, seconds=900):
    return db.insert_activity(
        user_id,
        {
            "dedup_hash": f"ride-{number}",
            "filename": f"ride-{number}.fit",
            "start_time": (_START + dt.timedelta(days=number)).isoformat(),
            "duration_s": seconds,
            "distance_m": 9000.0 + number,
            "avg_power": 200.0,
            "avg_hr": 140.0,
            "np": 210.0,
            "if_": 0.9,
            "tss": 40.0,
            "streams": _streams(number, seconds),
        },
        path=str(path),
    )


def _history(tmp_path):
    path = tmp_path / "history.db"
    db.init_db(str(path))
    user_id = db.create_user("rider", "not-a-password", path=str(path))
    db.save_user_settings(
        user_id,
        {"ftp": 240, "hr_max": 190, "weight_kg": 70, "timezone": "UTC"},
        path=str(path),
    )
    db.add_ftp_entry(user_id, "2026-08-01", 230, path=str(path))
    rides = [
        _ride(path, user_id, 0),
        _ride(path, user_id, 1, seconds=3000),
        _ride(path, user_id, 2),
        # Beyond the ordinary decode guard: published from the wider bound.
        _ride(path, user_id, 3, seconds=12_000),
    ]
    assert _correct(path, user_id, rides[0]) is not None
    return path, user_id, rides


def _correct(path, user_id, activity_id, start=100, end=160):
    return db.apply_power_correction(
        user_id, activity_id, start, end, 240.0, None,
        {"avg_power": 200.0, "np": 210.0, "if_": 0.9, "tss": 40.0},
        path=str(path),
    )


def _build(path, user_id):
    return _all_snapshot_objects(
        path, user_id, include_streams=True, include_derived=True,
        derived_first=True,
    )


def _wire(objects):
    return [json.dumps(obj.wire()) for obj in objects]


def _count_decodes(monkeypatch):
    calls = []
    original = snapshot_module._decode_streams

    def counted(blob, *args, **kwargs):
        calls.append(blob)
        return original(blob, *args, **kwargs)

    monkeypatch.setattr(snapshot_module, "_decode_streams", counted)
    return calls


def test_ride_payloads_match_the_uncached_publisher(tmp_path):
    path, user_id, _rides = _history(tmp_path)
    for _build_number in range(2):  # cold, then warm
        rides = [
            obj.wire() for obj in _build(path, user_id)
            if obj.kind in {"activity", "activity_detail", "stream"}
        ]
        assert len(rides) == 12
        digest = hashlib.sha256(json.dumps(rides).encode()).hexdigest()
        assert digest == RIDE_OBJECTS_DIGEST


def test_unchanged_rides_are_not_recomputed(tmp_path, monkeypatch):
    path, user_id, _rides = _history(tmp_path)
    cold = _build(path, user_id)
    decodes = _count_decodes(monkeypatch)

    warm = _build(path, user_id)
    assert _wire(warm) == _wire(cold)
    assert decodes == []

    _ride(path, user_id, 4)
    after_import = _build(path, user_id)
    assert len(decodes) == 1
    snapshot_module._ride_cache.clear()
    assert _wire(after_import) == _wire(_build(path, user_id))


def _sql(path, statement, args):
    conn = db.connect(str(path))
    try:
        with conn:
            assert conn.execute(statement, args).rowcount == 1
    finally:
        conn.close()


def _setting(**values):
    return lambda path, user_id, rides: db.save_user_settings(
        user_id, values, path=str(path),
    )


def _replace_streams(path, user_id, rides):
    _sql(path, "UPDATE activities SET streams = ? WHERE id = ?",
         (db._pack_streams(_streams(11, 900)), rides[2]))


def _edit_summary(path, user_id, rides):
    _sql(path, "UPDATE activities SET np = 222.0, tss = 55.0, distance_m = 1.0 "
         "WHERE id = ?", (rides[2],))


def _move_ride(path, user_id, rides):
    _sql(path, "UPDATE activities SET start_time = '2026-07-15T10:00:00' "
         "WHERE id = ?", (rides[2],))


def _undo_correction(path, user_id, rides):
    _sql(path, "UPDATE power_sample_corrections SET undone_at = '2026-09-01' "
         "WHERE activity_id = ?", (rides[0],))


def _link_workout(path, user_id, rides):
    workout_id = db.add_standalone_workout(
        user_id, "linked", "2026-08-22", "Recovery", "recovery", 1800, 20,
        "{}", 200, path=str(path),
    )
    assert db.mark_standalone_completed(
        user_id, workout_id, rides[2], "2026-08-22", None, None, path=str(path),
    )
    assert db.set_standalone_rpe(user_id, workout_id, 7, path=str(path))


@pytest.mark.parametrize("change", [
    pytest.param(_replace_streams, id="streams"),
    pytest.param(_edit_summary, id="summary"),
    pytest.param(_move_ride, id="date"),
    pytest.param(lambda p, u, r: _correct(p, u, r[2]), id="correction"),
    pytest.param(lambda p, u, r: _correct(p, u, r[0], 300, 340),
                 id="second-correction"),
    pytest.param(_undo_correction, id="correction-undone"),
    pytest.param(lambda p, u, r: db.add_ftp_entry(
        u, "2026-08-21", 300, path=str(p)), id="ftp-as-of"),
    pytest.param(_setting(ftp=310), id="ftp-setting"),
    pytest.param(_setting(hr_max=175), id="hr-max"),
    pytest.param(_setting(weight_kg=64), id="weight-setting"),
    pytest.param(lambda p, u, r: db.record_weight(
        u, "2026-08-21", 61.5, path=str(p)), id="weight-as-of"),
    pytest.param(_setting(timezone="Pacific/Kiritimati"), id="timezone"),
    pytest.param(_setting(history_start_date="2026-08-21"), id="history-start"),
    pytest.param(lambda p, u, r: db.set_activity_rpe(
        u, r[2], 6, path=str(p)), id="rpe"),
    pytest.param(_link_workout, id="workout-link"),
    pytest.param(lambda p, u, r: db.set_duplicate_of(
        u, r[2], r[1], path=str(p)), id="duplicate-link"),
    pytest.param(lambda p, u, r: _sql(
        p, "DELETE FROM activities WHERE id = ?", (r[2],)), id="deleted"),
])
def test_each_input_change_reaches_the_next_build(tmp_path, change):
    path, user_id, rides = _history(tmp_path)
    before = _wire(_build(path, user_id))

    change(path, user_id, rides)
    warm = _wire(_build(path, user_id))
    snapshot_module._ride_cache.clear()
    cold = _wire(_build(path, user_id))

    assert warm == cold
    assert warm != before


def test_include_streams_option_does_not_leak_between_builds(tmp_path):
    path, user_id, _rides = _history(tmp_path)
    with_streams = _build(path, user_id)
    without = snapshot_objects(path, user_id)
    assert "stream" not in {obj.kind for obj in without}
    assert _wire(_build(path, user_id)) == _wire(with_streams)


def _count_builds(monkeypatch):
    builds = []
    original = snapshot_module._activity_rows

    def counted(*args, **kwargs):
        builds.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(snapshot_module, "_activity_rows", counted)
    return builds


def test_each_batch_builds_the_snapshot_once(tmp_path, monkeypatch):
    path, user_id, _rides = _history(tmp_path)
    expected = _build(path, user_id)
    # Make the snapshot span many of the pages it used to be read through.
    monkeypatch.setattr(snapshot_module, "MAX_BATCH_OBJECTS", 5)
    builds = _count_builds(monkeypatch)
    published = []
    while True:
        batch = snapshot_batch(
            path, user_id, limit=5, include_streams=True, derived_first=True,
        )
        if batch is None:
            break
        published.extend(batch.objects)
        assert len(builds) == 1
        builds.clear()
        commit_snapshot_batch(path, user_id, batch)
    assert len(builds) == 1
    assert [obj.object_id for obj in published] == [
        obj.object_id for obj in expected
    ]


def test_paging_returns_slices_of_the_complete_snapshot(tmp_path, monkeypatch):
    path, user_id, _rides = _history(tmp_path)
    whole = _wire(_build(path, user_id))
    paged = []
    while page := snapshot_objects(
        path, user_id, limit=7, offset=len(paged), include_streams=True,
        derived_first=True,
    ):
        paged.extend(_wire(page))
    assert paged == whole

    builds = _count_builds(monkeypatch)
    batches = snapshot_publish_pages(
        path, user_id, batch_id="page", revision=1, limit=7,
    )
    assert len(batches) > 1 and len(builds) == 1


def test_an_import_during_a_build_is_not_partly_published(tmp_path, monkeypatch):
    path, user_id, rides = _history(tmp_path)
    before = _wire(_build(path, user_id))
    original = snapshot_module._derived_objects

    def import_mid_build(*args, **kwargs):
        # The writer must also not be blocked by the build's read.
        monkeypatch.setattr(snapshot_module, "_derived_objects", original)
        new_ride = _ride(path, user_id, 5)
        assert db.set_duplicate_of(user_id, rides[2], new_ride, path=str(path))
        db.add_ftp_entry(user_id, "2026-08-20", 280, path=str(path))
        db.record_weight(user_id, "2026-08-20", 66.0, path=str(path))
        return original(*args, **kwargs)

    monkeypatch.setattr(snapshot_module, "_derived_objects", import_mid_build)
    assert _wire(_build(path, user_id)) == before

    after = _build(path, user_id)
    ids = {obj.object_id for obj in after}
    assert f"activity-{rides[2]}" not in ids
    assert f"activity-detail-{rides[2]}" not in ids
    snapshot_module._ride_cache.clear()
    assert _wire(after) == _wire(_build(path, user_id))


def test_cache_is_bounded_without_evicting_what_the_build_still_uses():
    size = 100 + _RideCache._ENTRY_OVERHEAD
    cache = _RideCache(2 * size)
    first = cache.begin_build()
    for name in "abc":
        cache.put((name,), bytes(100), first)
    # Evicting "a" for "c" would leave a repeat of this build all misses.
    assert [bool(cache.get((name,), first)) for name in "abc"] == [
        True, True, False,
    ]

    second = cache.begin_build()
    assert cache.get(("b",), second)
    cache.put(("c",), bytes(100), second)
    assert cache.get(("a",), second) is None
    assert cache.get(("b",), second) and cache.get(("c",), second)
    assert cache._bytes == 2 * size


def test_cache_accounts_for_the_keys_of_heavily_corrected_rides(tmp_path):
    path, user_id, rides = _history(tmp_path)
    conn = db.connect(str(path))
    try:
        with conn:
            conn.executemany(
                "INSERT INTO power_sample_corrections (user_id, activity_id, "
                "start_index, end_index, ftp_basis, created) "
                "VALUES (?, ?, ?, ?, 240, '2026-09-01')",
                [(user_id, rides[1], index, index) for index in range(0, 2900, 2)],
            )
    finally:
        conn.close()
    _build(path, user_id)

    def size(value):
        nested = sum(map(size, value)) if isinstance(value, tuple) else 0
        return sys.getsizeof(value) + nested

    cache = snapshot_module._ride_cache
    assert len(cache._entries) >= 4 * len(rides)
    for key in cache._entries:
        assert size(key) < cache._ENTRY_OVERHEAD


def test_builds_are_correct_when_nothing_fits_in_the_cache(tmp_path, monkeypatch):
    path, user_id, _rides = _history(tmp_path)
    expected = _wire(_build(path, user_id))
    monkeypatch.setattr(snapshot_module, "_ride_cache", _RideCache(0))
    assert _wire(_build(path, user_id)) == expected
    assert _wire(_build(path, user_id)) == expected
