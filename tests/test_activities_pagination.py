"""Pagination tests for db.list_activities and GET /api/activities."""
import json
from types import SimpleNamespace

import pytest

from wattracker import db
from wattracker.server import create_app


def _seed(path, uid, start_time, ident):
    return db.insert_activity(
        uid,
        {
            "dedup_hash": ident,
            "filename": f"{ident}.fit",
            "start_time": start_time,
            "duration_s": 3600,
            "distance_m": 1000,
            "avg_power": 200,
            "avg_hr": 130,
            "np": 200,
            "if_": 0.8,
            "tss": 64,
            "streams": {"power": [200, 200]},
        },
        path,
    )


def test_list_activities_pagination_slices_visible_rows_deterministically(tmp_path):
    path = str(tmp_path / "paged.db")
    db.init_db(path)
    uid = db.create_user("rider", "hash", path)
    # Two rows share a timestamp to verify deterministic id DESC tie-breaking.
    a1 = _seed(path, uid, "2026-06-01T10:00:00", "r1")
    a2 = _seed(path, uid, "2026-06-02T10:00:00", "r2")
    a3 = _seed(path, uid, "2026-06-02T10:00:00", "r3")
    a4 = _seed(path, uid, "2026-06-03T10:00:00", "r4")
    a5 = _seed(path, uid, "2026-06-04T10:00:00", "r5")

    full = [row["id"] for row in db.list_activities(uid, path)]
    assert full == [a5, a4, a3, a2, a1]

    p1 = [row["id"] for row in db.list_activities(uid, path, limit=2, offset=0)]
    p2 = [row["id"] for row in db.list_activities(uid, path, limit=2, offset=2)]
    p3 = [row["id"] for row in db.list_activities(uid, path, limit=2, offset=4)]
    p4 = [row["id"] for row in db.list_activities(uid, path, limit=2, offset=6)]
    assert (p1, p2, p3, p4) == ([a5, a4], [a3, a2], [a1], [])


def test_list_activities_rejects_invalid_bounds(tmp_path):
    path = str(tmp_path / "bounds.db")
    db.init_db(path)
    uid = db.create_user("rider", "hash", path)
    with pytest.raises(ValueError):
        db.list_activities(uid, path, limit=0)
    with pytest.raises(ValueError):
        db.list_activities(uid, path, offset=-1)


def test_api_activities_endpoint_paginates_and_validates(tmp_path, monkeypatch):
    path = str(tmp_path / "api_paged.db")
    monkeypatch.setenv("WATTRACKER_DB", path)
    db.init_db(path)
    uid = db.create_user("rider", "hash", path)
    for day in range(1, 6):
        _seed(path, uid, f"2026-06-0{day}T10:00:00", f"ride-{day}")

    app = create_app()
    endpoint = next(r.endpoint for r in app.routes if getattr(r, "path", None) == "/api/activities")
    req = SimpleNamespace(session={"user_id": uid})

    unpaged = endpoint(req)
    assert unpaged.status_code == 200
    assert "x-activities-paged" not in {k.lower() for k in unpaged.headers}
    all_ids = [row["id"] for row in json.loads(unpaged.body)]
    assert len(all_ids) == 5

    p1 = endpoint(req, limit=2, offset=0)
    p2 = endpoint(req, limit=2, offset=2)
    p3 = endpoint(req, limit=2, offset=4)
    p4 = endpoint(req, limit=2, offset=6)
    assert p1.headers.get("X-Activities-Paged") == "1"
    paged_ids = [row["id"] for page in (p1, p2, p3, p4) for row in json.loads(page.body)]
    assert paged_ids == all_ids

    assert endpoint(req, limit=0).status_code == 400
    assert endpoint(req, limit=1001).status_code == 400
    assert endpoint(req, offset=-1).status_code == 400
