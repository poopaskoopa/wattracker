"""Page renders should not open a new SQLite connection for each ride."""

import pytest

pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from wattracker import db  # noqa: E402
from wattracker.server import create_app  # noqa: E402


def test_history_does_not_multiply_page_connections(monkeypatch):
    with TestClient(create_app()) as client:
        client.post("/register", data={"username": "rider", "password": "password123"})
        uid = db.get_user_by_username("rider")["id"]
        plan = db.create_plan(uid, "Base", "2026-06-01", 4)
        original = db.connect
        calls = []

        def counted(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)

        monkeypatch.setattr(db, "connect", counted)

        def render(path):
            calls.clear()
            response = client.get(path)
            assert response.status_code == 200
            return len(calls), response

        before = {path: render(path)[0] for path in ("/activities", "/calendar")}
        profile = (
            '<workout_file><workout><SteadyState Duration="1800" Power="0.8"/>'
            '</workout></workout_file>'
        )
        for i in range(20):
            ride = db.insert_activity(uid, {
                "dedup_hash": str(i), "filename": "ride.fit",
                "start_time": "2026-06-01T10:00:00", "duration_s": 1800,
                "streams": {"power": [200] * 1800},
            })
            if i % 2 == 0:
                workout = db.add_plan_workout(
                    plan, uid, "2026-06-01", "Endurance", "endurance", 1800, 50, profile
                )
                # A stale date keeps the drop guard but must not mask the ride's rating.
                completed = "2026-05-01" if i == 0 else "2026-06-01"
                assert db.mark_plan_workout_completed(uid, workout, ride, completed)
                if i < 4:
                    assert db.set_activity_rpe(uid, ride, 7)

        from wattracker.ingest import importer

        verified = []
        verify = importer.plan_workout_completion_verified

        def track_verification(user_id, workout, **kwargs):
            verified.append(workout["id"])
            return verify(user_id, workout, **kwargs)

        monkeypatch.setattr(importer, "plan_workout_completion_verified", track_verification)
        for path, baseline in before.items():
            verified.clear()
            count, response = render(path)
            assert count <= baseline + 2, path
            if path == "/calendar":
                assert response.text.count('class="rpe-queue-item"') == 9
            else:
                assert len(verified) == 2
                assert response.text.count("RPE 7") == 1
                assert "pending_ratings" not in response.context
                assert response.text.count("Linked to Endurance") == 10
