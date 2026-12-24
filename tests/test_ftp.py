"""Tests for per-user FTP history storage, and that nothing updates it automatically."""
import datetime as dt

import pytest

from wattracker import db
from wattracker.ingest import importer
from wattracker.timeutil import utc_now


def _insert_activity(user_id, start_time, power_watts=300.0, seconds=1200):
    db.init_db()
    db.insert_activity(
        user_id,
        {
            "dedup_hash": f"h-{start_time}-{power_watts}",
            "filename": "a.fit",
            "start_time": start_time,
            "duration_s": seconds,
            "distance_m": 0.0,
            "avg_power": power_watts,
            "avg_hr": 0.0,
            "np": power_watts,
            "if_": 1.0,
            "tss": 100.0,
            "streams": {"power": [power_watts] * seconds},
        },
    )


def test_add_and_latest_ftp(user_id):
    db.add_ftp_entry(user_id, "2026-01-01", 240.0, "estimated")
    db.add_ftp_entry(user_id, "2026-02-01", 250.0, "manual")
    latest = db.latest_ftp(user_id)
    assert latest["date"] == "2026-02-01"
    assert latest["ftp_watts"] == pytest.approx(250.0)
    assert latest["source"] == "manual"


def test_estimated_does_not_overwrite_existing_date(user_id):
    db.add_ftp_entry(user_id, "2026-03-01", 260.0, "manual")
    db.add_ftp_entry(user_id, "2026-03-01", 999.0, "estimated")
    same_day = [r for r in db.ftp_history_list(user_id) if r["date"] == "2026-03-01"]
    assert len(same_day) == 1
    assert same_day[0]["source"] == "manual"
    assert same_day[0]["ftp_watts"] == pytest.approx(260.0)


def test_manual_overwrites_same_date(user_id):
    db.add_ftp_entry(user_id, "2026-04-01", 200.0, "estimated")
    db.add_ftp_entry(user_id, "2026-04-01", 275.0, "manual")
    rows = [r for r in db.ftp_history_list(user_id) if r["date"] == "2026-04-01"]
    assert len(rows) == 1
    assert rows[0]["source"] == "manual"
    assert rows[0]["ftp_watts"] == pytest.approx(275.0)


def _sweep(monkeypatch, now):
    """The daily sweep, minus the watch-folder scan (nothing to import)."""
    monkeypatch.setattr(importer, "scan_activities", lambda uid: {})
    monkeypatch.setattr(importer, "utc_now", lambda: now)
    importer.run_auto_scan(now)


def test_the_sweep_leaves_a_stale_estimated_ftp_frozen(user_id, monkeypatch):
    """#540 revision 7 (owner decision A): nothing changes FTP automatically.
    Before, an estimated row 31 days old was superseded by a fresh estimate
    from the new 300 W ride (~285 W)."""
    now = dt.datetime(2026, 7, 1, 12, 0)
    last = (now - dt.timedelta(days=31)).date().isoformat()
    db.add_ftp_entry(user_id, last, 200.0, "estimated")
    _insert_activity(user_id, (now - dt.timedelta(days=5)).isoformat(), power_watts=300.0)

    _sweep(monkeypatch, now)

    assert db.ftp_history_list(user_id) == [
        {"date": last, "ftp_watts": 200.0, "source": "estimated"}
    ]
    assert importer.current_ftp(user_id, now=now) == pytest.approx(200.0)


def test_the_sweep_never_seeds_a_first_ftp(user_id, monkeypatch):
    """A rider with rides but no FTP gets no estimated row (it used to seed
    one); the estimate is read live, to pre-fill setup, and never stored."""
    now = dt.datetime(2026, 7, 1, 12, 0)
    _insert_activity(user_id, (now - dt.timedelta(days=2)).isoformat(), power_watts=300.0)

    _sweep(monkeypatch, now)

    assert db.latest_ftp(user_id) is None
    assert not importer.has_ftp_basis(user_id)
    assert importer.recent_best_effort_ftp(user_id, now=now) == pytest.approx(285.0)


def test_the_sweep_never_touches_a_manual_row(user_id, monkeypatch):
    now = dt.datetime(2026, 7, 3, 12, 0)
    _insert_activity(user_id, (now - dt.timedelta(days=3)).isoformat(),
                     power_watts=300.0)
    db.add_ftp_entry(user_id, now.date().isoformat(), 260.0, "manual")

    _sweep(monkeypatch, now + dt.timedelta(days=60))

    rows = db.ftp_history_list(user_id)
    assert len(rows) == 1
    assert rows[0]["ftp_watts"] == pytest.approx(260.0)
    assert rows[0]["source"] == "manual"


def test_the_live_estimate_reads_a_zwift_ramp_test(user_id):
    now = dt.datetime(2026, 8, 14, 12, 0)
    stream = [100.0] * 180 + [
        watts for watts in (200.0, 220.0, 240.0, 260.0, 284.0, 304.0)
        for _ in range(60)
    ]
    db.insert_activity(
        user_id,
        {
            "dedup_hash": "zwift-ramp-test",
            "filename": "zwift-ramp.fit",
            "start_time": (now - dt.timedelta(days=1)).isoformat(),
            "duration_s": len(stream),
            "avg_power": sum(stream) / len(stream),
            "np": 0.0,
            "streams": {"power": stream},
        },
    )

    assert importer.current_ftp(user_id, now=now) == pytest.approx(228.0, abs=0.5)
    assert db.latest_ftp(user_id) is None


def test_recent_best_effort_ftp_is_undecayed_90_day_estimate(user_id):
    now = dt.datetime(2026, 7, 1, 12, 0)
    _insert_activity(
        user_id,
        (now - dt.timedelta(days=180)).isoformat(),
        power_watts=300.0,
    )
    _insert_activity(
        user_id,
        (now - dt.timedelta(days=2)).isoformat(),
        power_watts=250.0,
    )

    assert importer.recent_best_effort_ftp(user_id, now=now) == pytest.approx(237.5)
    assert importer.current_ftp(user_id, now=now) < 285.0


def test_recent_best_effort_ftp_is_zero_without_usable_power(user_id):
    assert importer.recent_best_effort_ftp(user_id) == 0.0


def test_recent_best_effort_window_is_anchored_in_utc(user_id):
    """The default trailing window is UTC-anchored, like stored start_times.

    A ride recorded seconds ago carries a naive-UTC start_time. Against a naive
    LOCAL "now" it looks hours in the future west of Greenwich (so the
    ``when <= now`` guard drops it) or hours too old to the east; against UTC it
    is simply inside the window.
    """
    _insert_activity(user_id, (utc_now() - dt.timedelta(minutes=1)).isoformat(),
                     power_watts=300.0)
    assert importer.recent_best_effort_ftp(user_id) > 0.0


def test_recent_best_effort_window_edges_come_from_the_utc_clock(monkeypatch,
                                                                 user_id):
    # The default "now" is the shared UTC clock (03:00 UTC here is still the
    # previous day for a local clock in the Americas), and the 90-day window is
    # measured from it.
    frozen = dt.datetime(2027, 1, 1, 3, 0)
    monkeypatch.setattr(importer, "utc_now", lambda: frozen)
    _insert_activity(user_id, (frozen - dt.timedelta(hours=2)).isoformat(),
                     power_watts=300.0)
    _insert_activity(user_id, (frozen - dt.timedelta(days=91)).isoformat(),
                     power_watts=400.0)

    # Only the in-window ride counts (400 W would win if the old one leaked in),
    # and it counts despite being "in the future" by a local UTC-4 clock.
    assert importer.recent_best_effort_ftp(user_id) == pytest.approx(285.0)


def _decayed(watts, effort, anchor, days):
    """Expected estimate for a single effort given the activity calendar."""
    from wattracker.metrics.power import detraining_factor, _idle_active_days
    idle, active = _idle_active_days(effort, anchor, days)
    return watts * detraining_factor(idle, active) * 0.95


def test_estimate_decays_after_layoff_anchored_at_now(user_id):
    # Semantics changed: the estimate is anchored at wall-clock `now` and the
    # 33-day-old effort is detraining-decayed against the activity calendar
    # (a lone effort with no rides since -> the whole 33-day gap past the grace
    # window is idle). Decayed, but nowhere near a collapse.
    #
    # The recent-evidence floor sees this effort too (33 days is inside its
    # 6-week window) but is decayed by the same factor, so it lands on the same
    # number rather than cancelling the layoff.
    now = dt.datetime(2026, 7, 3, 12, 0)
    effort = now - dt.timedelta(days=33)
    _insert_activity(user_id, effort.isoformat(), power_watts=300.0)
    expected = _decayed(300.0, effort, now, [effort])
    assert importer.current_ftp(user_id, now=now) == pytest.approx(expected, abs=0.5)
    assert importer.current_ftp(user_id, now=now) > 250.0


def test_current_ftp_precedence(user_id):
    now = dt.datetime(2026, 7, 1, 12, 0)
    _insert_activity(user_id, (now - dt.timedelta(days=3)).isoformat(), power_watts=300.0)
    # No history, no override -> estimate (~285, minus a fraction for staleness).
    assert importer.current_ftp(user_id, now=now) == pytest.approx(285.0, abs=1.5)
    # A manual history row now wins.
    db.add_ftp_entry(user_id, now.date().isoformat(), 260.0, "manual")
    assert importer.current_ftp(user_id, now=now) == pytest.approx(260.0)
    # An explicit Rider Profile override wins over history.
    db.set_user_ftp_override(user_id, 275.0)
    assert importer.current_ftp(user_id, now=now) == pytest.approx(275.0)
    db.set_user_ftp_override(user_id, None)
    assert importer.current_ftp(user_id, now=now) == pytest.approx(260.0)


def test_settings_ftp_override_used_before_estimate(user_id):
    now = dt.datetime(2026, 7, 1, 12, 0)
    _insert_activity(user_id, (now - dt.timedelta(days=3)).isoformat(), power_watts=300.0)
    db.save_user_settings(user_id, {"ftp": 270.0})
    assert importer.current_ftp(user_id, now=now) == pytest.approx(270.0)


def test_ftp_history_isolated_per_user():
    from wattracker import auth

    db.init_db()
    a = db.create_user("alice", auth.hash_password("password123"))
    b = db.create_user("bob", auth.hash_password("password123"))
    db.add_ftp_entry(a, "2026-05-01", 300.0, "manual")
    assert db.latest_ftp(a)["ftp_watts"] == pytest.approx(300.0)
    assert db.latest_ftp(b) is None
    assert db.ftp_history_list(b) == []


def test_estimate_ftp_tz_aware_start_time_does_not_crash():
    # Regression: FIT timestamps are tz-aware (UTC) while the window cutoff is
    # naive; the trailing-window filter must not raise TypeError.
    from wattracker.metrics.power import estimate_ftp

    acts = [{"start_time": "2026-06-20T10:00:00+00:00",
             "streams": {"power": [200] * 1300}}]
    assert round(estimate_ftp(acts, window_days=42), 1) == 190.0
