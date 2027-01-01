"""Keep export and calendar work independent of unrelated history."""
import datetime as dt

from wattracker import db, exporter
from wattracker.timeutil import utc_today


def test_manifest_database_connections_do_not_scale_with_workouts(user_id, monkeypatch):
    days = [(utc_today() + dt.timedelta(days=i)).isoformat() for i in range(10)]
    plan = db.create_plan(user_id, "Plan", days[0], 2)
    db.add_ooto_range(user_id, days[2], days[4])
    db.add_race_date(user_id, days[7])
    connect = db.connect
    calls = 0

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return connect(*args, **kwargs)

    monkeypatch.setattr(db, "connect", counted)
    for i, day in enumerate(days):
        db.add_plan_workout(plan, user_id, day, "Ride", "threshold", 3600, 60, "<x/>")
        if i == 0:
            calls = 0
            exporter.plan_export_manifest(user_id)
            baseline = calls
    calls = 0
    manifest = exporter.plan_export_manifest(user_id)
    assert [w["date"] for w in manifest.write] == [days[i] for i in (0, 1, 5, 6, 8, 9)]
    assert calls == baseline


def test_calendar_limits_timestamp_parsing_to_month_candidates(user_id, monkeypatch):
    db.save_user_settings(user_id, {"timezone": "Asia/Tokyo"})
    for start in ("2025-01-01T00:00:00", "2025-12-31T16:00:00", "20260115T120000",
                  "2026-01-31T16:00:00", "2026-07-01T12:00:00"):
        db.insert_activity(user_id, {"dedup_hash": start, "start_time": start, "streams": {}})

    parse = db.parse_naive
    parsed = []

    def record(value):
        parsed.append(value)
        return parse(value)

    monkeypatch.setattr(db, "parse_naive", record)
    rows = db.activities_for_month_unlinked(user_id, 2026, 1)
    assert [row["start_time"] for row in rows] == ["2025-12-31T16:00:00", "20260115T120000"]
    assert "2025-01-01T00:00:00" not in parsed
    assert "2026-07-01T12:00:00" not in parsed
