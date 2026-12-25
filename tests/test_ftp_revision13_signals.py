"""#540 revision 13, estimator findings R13.1-R13.3.

1. Heart rate that was recorded but is faulty or cannot be compared is not a
   rider without heart rate: it never unlocks the ratings-only drop.
"""
import dataclasses
import sqlite3
from contextlib import closing

import pytest

from wattracker import config, db, ftp_check
from wattracker import ftp_estimate as fe
from wattracker.ingest import importer
from wattracker.timeutil import utc_now

from test_ftp_revision10 import _NOW, _baseline, _r, _recent

CURRENT = 240.0


def _estimate(rides):
    return fe.estimate_ftp_from_rides(rides, CURRENT, _NOW)


def _sig(est, name):
    return next(s for s in est.signals if s.name == name)


def _hr(est):
    return _sig(est, "hr_efficiency")


def _rpe(est):
    return _sig(est, "rpe")


def _assert_held(est):
    """No drop, although the ratings alone point down."""
    assert _rpe(est).estimate < CURRENT and _rpe(est).agreeing >= 2
    assert est.direction == "unchanged" and est.proposed_ftp == CURRENT
    assert est.reasons[0].startswith("Rides felt harder")
    assert est.reasons[0].endswith("no drop.")


def _with_hr(ride, stream):
    return dataclasses.replace(ride, heartrate=stream)


def _harder(hr, days=(1, 2, 3), watts=165):
    """Rides rated 8 that predict about 5: meaningfully harder."""
    return [_r(d, watts, hr, 8) for d in days]


# ================================================ R13.1 faulty vs absent HR
_FAULTY_BASE = [(18, 175, 140), (19, 150, 130)]


def test_faulty_recent_hr_does_not_unlock_rpe_only_drop():
    """Repro: 230 bpm on every recent ride was "no data", and three harder
    ratings alone took 240 W to 233."""
    est = _estimate([_r(d, w, hr) for d, w, hr in _FAULTY_BASE] + _harder(230))
    _assert_held(est)
    assert _hr(est).estimate is None and _hr(est).abstain == "anomalous"
    assert _rpe(est).agreeing == 3
    assert "heart rate was set aside" in est.reasons[0]
    assert "3 rides had readings no heart produces" in _hr(est).reason


def test_faulty_baseline_hr_does_not_unlock_rpe_only_drop():
    est = _estimate([_r(d, w, 230) for d, w, _ in _FAULTY_BASE] + _harder(136))
    _assert_held(est)
    assert _hr(est).abstain == "anomalous"


@pytest.mark.parametrize("rides", [
    pytest.param(_harder(136), id="no baseline"),
    pytest.param([_r(d, w, hr) for d, w, hr in _FAULTY_BASE] + _harder(None),
                 id="heart rate only before the fortnight"),
    pytest.param([_r(d, w, hr) for d, w, hr in _FAULTY_BASE]
                 + _harder(136, days=(1,)) + _harder(None, days=(2, 3)),
                 id="one recent ride"),
    pytest.param([_r(18, 230, 160), _r(19, 235, 162)] + _harder(136),
                 id="baseline power unsuitable"),
    pytest.param([fe.Ride(_r(18, 0).when, 3600, [], [140.0] * 3600)]
                 + _harder(None), id="heart rate on a ride without power"),
])
def test_recorded_but_insufficient_hr_holds_drop(rides):
    est = _estimate(rides)
    assert _hr(est).estimate is None and _hr(est).abstain == "insufficient"
    _assert_held(est)
    assert "not enough comparable heart rate" in est.reasons[0]


_ABSENT = {
    "empty stream": [],
    # How fit_parser pads, and the in-app recorder fills, a missing channel.
    "None samples": [None] * 3600,
}


@pytest.mark.parametrize("absent", _ABSENT.values(), ids=_ABSENT)
def test_missing_hr_allows_three_agreeing_rpe_rides(absent):
    rides = [_with_hr(r, absent) for r in _baseline() + _harder(None)]
    est = _estimate(rides)
    assert _hr(est).abstain == "no_data"
    assert _rpe(est).agreeing == 3
    assert est.direction == "down" and est.proposed_ftp == 233


@pytest.mark.parametrize("absent", _ABSENT.values(), ids=_ABSENT)
def test_missing_hr_rejects_two_agreeing_rpe_rides(absent):
    rides = [_with_hr(r, absent)
             for r in _baseline() + _harder(None, days=(1, 2))]
    est = _estimate(rides)
    assert _hr(est).abstain == "no_data"
    _assert_held(est)
    assert "a drop needs 3" in est.reasons[0]


@pytest.mark.parametrize("stream", [
    pytest.param([0] * 3600, id="zeros"),
    pytest.param([float("inf")] * 3600, id="infinite"),
    pytest.param([-5] * 3600, id="negative"),
    pytest.param([30] * 3600, id="below 60"),
    pytest.param([140, 0] * 1800, id="half zeros"),
])
def test_invalid_hr_samples_are_a_fault_not_a_missing_channel(stream):
    """The importer writes None for a missing channel, so a 0 is a reading a
    device sent. On every ride, or only on the recent ones."""
    recent = [_with_hr(r, stream) for r in _harder(None)]
    everywhere = [_with_hr(r, stream) for r in _baseline()]
    for base in (_baseline(), everywhere):
        est = _estimate(base + recent)
        assert _hr(est).abstain == "anomalous"
        _assert_held(est)


@pytest.mark.parametrize("stream", [
    pytest.param([None] * 3599 + [140], id="one reading"),
    pytest.param([None, 140] * 1800, id="half missing"),
    pytest.param([None, 0] * 1800, id="half missing, half zeros"),
])
def test_a_mostly_missing_channel_that_recorded_something_holds(stream):
    est = _estimate(_baseline() + [_with_hr(r, stream) for r in _harder(None)])
    assert _hr(est).abstain == "insufficient"
    _assert_held(est)


@pytest.mark.parametrize("bad", [0, None])
def test_isolated_bad_hr_does_not_discard_valid_matched_evidence(bad):
    """One bad sample in 20, and one ride that is all faulty, leave the
    comparison of the good readings exactly as it was."""
    clean = _baseline() + _recent(5, 7)
    want = _estimate(clean)
    assert want.direction == "down"

    def spoil(ride):
        return _with_hr(ride, [bad if i % 20 == 0 else v
                               for i, v in enumerate(ride.heartrate)])
    spoiled = [spoil(r) for r in clean] + [_r(2, 165, 230)]
    est = _estimate(spoiled)
    assert _hr(est).estimate == pytest.approx(_hr(want).estimate, rel=0.002)
    assert _hr(est).agreeing == _hr(want).agreeing == 4
    assert est.direction == "down" and est.proposed_ftp == want.proposed_ftp


@pytest.mark.parametrize("reason", ["", "sensor_offline", "insufficient",
                                    "anomalous"])
def test_unknown_hr_abstention_cannot_authorize_drop(reason):
    rpe = fe.Signal("rpe", 200.0, 0.8, "r", agreeing=6)
    hr = fe.Signal("hr_efficiency", None, 0.0, "h", abstain=reason)
    est = fe.blend(CURRENT, [rpe, hr])
    assert est.direction == "unchanged" and est.proposed_ftp == CURRENT
    assert est.reasons[0].endswith("no drop.")
    absent = dataclasses.replace(hr, abstain="no_data")
    assert fe.blend(CURRENT, [rpe, absent]).direction == "down"


@pytest.mark.parametrize("bpm", [230, 0])
def test_faulty_hr_does_not_gate_raise(bpm):
    rides = _baseline() + [_r(d, 180, bpm, 2) for d in (1, 2, 3)]
    est = _estimate(rides)
    assert _hr(est).abstain == "anomalous"
    assert est.direction == "up" and est.proposed_ftp > CURRENT


def _store(uid, ride, now):
    """One ride through the importer's own in-app save path."""
    when = now - (_NOW - ride.when)
    activity_id, _ = importer.save_ride_record(
        uid, when, ride.duration_s,
        {"power": list(ride.power), "cadence": list(ride.cadence),
         "heartrate": list(ride.heartrate)}, "ride", CURRENT)
    if ride.rpe is not None:
        with closing(sqlite3.connect(config.db_path())) as conn, conn:
            conn.execute("UPDATE activities SET rpe=? WHERE id=?",
                         (ride.rpe, activity_id))


@pytest.mark.parametrize("stream,direction", [
    ([None] * 3600, "down"), ([0] * 3600, "unchanged"),
    ([230] * 3600, "unchanged")], ids=["absent", "zeros", "faulty"])
def test_imported_hr_channel_keeps_its_meaning_in_the_weekly_check(
        user_id, stream, direction):
    """Through storage and ``run_weekly_check``: None samples stay absent,
    zeros and impossible readings stay recorded."""
    now = utc_now()
    db.add_ftp_entry(user_id, "2026-01-01", CURRENT, "manual")
    base = [_r(d, w, hr) for d, w, hr in _FAULTY_BASE]
    if stream[0] is None:
        base = [_with_hr(r, stream) for r in base]
    for ride in base + [_with_hr(r, stream) for r in _harder(None)]:
        _store(user_id, ride, now)
    row = ftp_check.run_weekly_check(user_id, now, force=True)
    rpe = next(s for s in row["signals"] if s["name"] == "rpe")
    assert rpe["agreeing"] == 3
    assert row["direction"] == direction
    assert importer.training_ftp(user_id) == CURRENT
