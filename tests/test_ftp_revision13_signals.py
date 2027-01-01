"""#540 revision 13, estimator findings R13.1-R13.3.

1. Heart rate that was recorded but is faulty or cannot be compared is not a
   rider without heart rate: it never unlocks the ratings-only drop.
2. With no line to fit through the baseline, heart rate is compared only with
   baseline riding within ``HR_MATCH_TOLERANCE_W``: watts per heartbeat at
   different powers cannot confirm a drop.
3. A rating votes for a direction only when it is ``RPE_MIN_EFFECT_POINTS``
   away from what its own ride predicts.

The estimator decision matrix is at the end.
"""
import dataclasses
import random
import sqlite3
from contextlib import closing

import pytest

from wattracker import config, db, ftp_check
from wattracker import ftp_estimate as fe
from wattracker.ingest import importer
from wattracker.timeutil import utc_now

from test_ftp_revision10 import _NOW, _baseline, _r, _recent
from test_ftp_revision11 import _typed
from test_ftp_revision12 import _lower_low_power_higher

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


# ================================================ R13.2 matched-power heart rate
def _alike(watts=165, hr=136):
    """A baseline at one power: no line can be fitted through it."""
    return [_r(d, watts, hr) for d in (18, 19, 20)]


def test_low_variance_fallback_cannot_drop_on_lower_matched_hr():
    """Repro: heart rate fell from 136 to 135 bpm at 165 W, but the baseline's
    175 W rides made watts per heartbeat 1.3% worse, and that confirmed a drop
    to 233 W."""
    est = _estimate([_r(18, 175, 140), _r(19, 165, 136), _r(20, 175, 140)]
                    + _harder(135, days=(1, 2)))
    _assert_held(est)
    assert not fe._points_down(_hr(est), CURRENT)
    assert _hr(est).estimate > CURRENT
    assert "1 bpm lower" in _hr(est).reason
    assert "heart rate is lower at matched power" in est.reasons[0]


@pytest.mark.parametrize("hr", [128, 135, 139])
def test_low_variance_fallback_cannot_drop_on_unmatched_power(hr):
    """Baseline at 175 W only, recent rides at 165 W: nothing to compare with,
    whatever watts per heartbeat says."""
    est = _estimate(_alike(175, 140) + _harder(hr))
    _assert_held(est)
    assert _hr(est).estimate is None and _hr(est).abstain == "insufficient"
    assert "within 5 W" in _hr(est).reason
    assert "higher" not in _hr(est).reason and "lower" not in _hr(est).reason


def test_low_variance_fallback_can_confirm_higher_matched_hr():
    est = _estimate(_alike() + _harder(142, days=(1, 2)))
    assert _hr(est).estimate < CURRENT and _hr(est).agreeing == 2
    assert "6 bpm higher" in _hr(est).reason
    assert est.direction == "down" and est.proposed_ftp == 233


def test_a_baseline_line_with_an_impossible_slope_also_needs_matched_power():
    """Enough spread to fit, but heart rate falling with power: the fit is
    unusable, and the fallback is the same matched comparison."""
    base = [_r(18, 150, 150), _r(19, 180, 130), _r(20, 150, 150)]
    est = _estimate(base + _harder(145))
    assert _hr(est).abstain == "insufficient"
    _assert_held(est)
    est = _estimate(base + _harder(156, watts=150))
    assert "6 bpm higher" in _hr(est).reason
    assert est.direction == "down"


@pytest.mark.parametrize("dh", [-0.9, 0.0, 0.9])
def test_matched_hr_neutral_band_holds_drop(dh):
    est = _estimate(_alike() + _harder(136 + dh))
    assert _hr(est).estimate == CURRENT and _hr(est).agreeing == 0
    assert "the same" in _hr(est).reason
    _assert_held(est)


def test_matched_hr_requires_independent_rides():
    # Two rides, one of them at a power the baseline has.
    est = _estimate(_alike() + [_r(1, 165, 142, 8), _r(2, 185, 150, 8)])
    assert _hr(est).abstain == "insufficient"
    _assert_held(est)
    # Both comparable, but only one of them higher: a day, not a trend.
    est = _estimate(_alike() + [_r(1, 165, 142, 8), _r(2, 165, 136, 8)])
    assert _hr(est).estimate == CURRENT and _hr(est).agreeing == 1
    assert "only 1 of the 2" in _hr(est).reason
    _assert_held(est)


@pytest.mark.parametrize("off,matched", [
    (5.0, True), (-5.0, True), (4.9, True), (5.1, False), (-5.1, False)])
def test_matching_tolerance_boundary(off, matched):
    assert fe.HR_MATCH_TOLERANCE_W == 5.0
    est = _estimate(_alike() + _harder(142, watts=165 + off))
    if matched:
        assert "6 bpm higher" in _hr(est).reason
        assert est.direction == "down"
    else:
        assert _hr(est).abstain == "insufficient"
        _assert_held(est)


@pytest.mark.parametrize("watts,hr,rpe", [(165, 132, 8), (155, 128, 2)])
def test_a_bpm_offset_the_power_difference_explains_points_nowhere(watts, hr, rpe):
    """5 W is close enough to compare, but 2 bpm more on 5 W more is not a
    rider getting worse (nor 2 bpm less on 5 W less one getting better): bpm
    and watts per heartbeat must point the same way."""
    est = _estimate(_alike(160, 130)
                    + [_r(d, watts, hr, rpe) for d in (1, 2, 3)])
    assert _hr(est).estimate == CURRENT and _hr(est).agreeing == 0
    assert "do not agree" in _hr(est).reason
    assert est.direction != "down"


def test_a_ride_whose_offset_its_power_explains_is_not_a_vote():
    """One ride clearly higher at the same power, one only 2 bpm up on 5 W
    more: a single ride points down."""
    est = _estimate(_alike(160, 130) + [_r(1, 160, 137, 8), _r(2, 165, 132, 8)])
    assert _hr(est).agreeing == 1 and _hr(est).estimate == CURRENT
    _assert_held(est)


@pytest.mark.parametrize("base,watts,hr", [
    pytest.param([(18, 160, 127), (19, 160, 127), (20, 160, 127)], 165, 131,
                 id="4 bpm more on 5 W more"),
    pytest.param([(18, 158, 125.4), (19, 162, 128.6), (20, 162, 128.6)],
                 165, 131.0, id="on the baseline's own line"),
])
def test_extra_beats_from_extra_watts_do_not_confirm_a_drop(base, watts, hr):
    """Repro: 0.02% fewer watts per heartbeat had the same sign as the bpm
    offset, so it read "4 bpm higher at matched power" and 240 W became 233."""
    est = _estimate([_r(*b) for b in base] + _harder(hr, (1, 2), watts))
    assert _hr(est).estimate == CURRENT and _hr(est).agreeing == 0
    assert "power per heartbeat is the same" in _hr(est).reason
    assert not any("higher" in r for r in est.reasons)
    _assert_held(est)


def _hr_for(watts, change):
    """Heart rate at ``watts`` that changes watts per heartbeat by ``change``
    against 160 W at 128 bpm."""
    return watts / (160 / 128 * (1 + change))


@pytest.mark.parametrize("watts,sign", [(165, -1), (155, 1)],
                         ids=["worse", "better"])
@pytest.mark.parametrize("size,points", [(0.0029, False), (0.0031, True)])
def test_power_per_heartbeat_band_boundary(watts, sign, size, points):
    """Both directions, with the bpm offset about 4 either way: 5 W more
    heading down, 5 W less heading up."""
    assert fe.HR_POINT_MIN_EF == 0.003
    sig = fe.hr_efficiency_signal(
        _alike(160, 128) + _harder(_hr_for(watts, sign * size), (1, 2), watts),
        CURRENT, _NOW)
    if points:
        assert (sig.estimate - CURRENT) * sign > 0 and sig.agreeing == 2
        assert ("lower" if sign > 0 else "higher") in sig.reason
    else:
        assert sig.estimate == CURRENT and sig.agreeing == 0
        assert "higher" not in sig.reason and "lower" not in sig.reason


@pytest.mark.parametrize("watts,sign", [(165, -1), (155, 1)],
                         ids=["worse", "better"])
@pytest.mark.parametrize("size,votes", [(0.0029, 1), (0.0031, 2)])
def test_power_per_heartbeat_band_applies_to_each_ride(watts, sign, size, votes):
    """One ride far outside the band takes the mean out of it; the other votes
    only when it is outside itself."""
    sig = fe.hr_efficiency_signal(
        _alike(160, 128) + [_r(1, 160, _hr_for(160, sign * 0.04)),
                            _r(2, watts, _hr_for(watts, sign * size))],
        CURRENT, _NOW)
    assert sig.agreeing == votes
    assert (sig.estimate != CURRENT) == (votes == 2)


def test_fewer_beats_from_fewer_watts_do_not_raise():
    """The mirror: 4 bpm less on 5 W less adds nothing to a raise."""
    sig = fe.hr_efficiency_signal(
        _alike(160, 127) + _harder(123, (1, 2), 155), CURRENT, _NOW)
    assert sig.estimate == CURRENT and sig.agreeing == 0
    assert "power per heartbeat is the same" in sig.reason


@pytest.mark.parametrize("watts", [155, 160])
def test_higher_hr_at_the_same_or_less_power_still_drops(watts):
    est = _estimate(_alike(160, 127) + _harder(129, (1, 2), watts))
    assert "2 bpm higher" in _hr(est).reason and _hr(est).agreeing == 2
    assert est.direction == "down" and est.proposed_ftp < CURRENT


def test_the_closest_baseline_power_is_preferred():
    """169 W at 146 bpm is inside the tolerance, but 165 W is there too."""
    base = [_r(18, 165, 136), _r(19, 169, 146), _r(20, 165, 136)]
    sig = fe.hr_efficiency_signal(base + _harder(139), CURRENT, _NOW)
    assert "3 bpm higher" in sig.reason


@pytest.mark.parametrize("dh,kind", [(10, "well above"), (13, "12 bpm off"),
                                     (-13, "12 bpm off")])
def test_matched_hr_keeps_the_anomaly_and_fault_limits(dh, kind):
    est = _estimate(_alike() + _harder(136 + dh))
    assert _hr(est).abstain == "anomalous" and kind in _hr(est).reason
    _assert_held(est)


# ------------------------- only the evidence compared counts as support (#555)
def _parts(days, *parts, rpe=None):
    """A ride of (minutes, watts, bpm) parts; its first 5 minutes are warm-up,
    so ten minutes are one usable block."""
    watts = [float(w) for m, w, _ in parts for _ in range(m * 60)]
    hr = [b for m, _, b in parts for _ in range(m * 60)]
    return fe.Ride(_r(days, 0).when, len(watts), watts, hr,
                   [85] * len(watts), rpe)


def _one_block(days, bpm=136):
    """Twenty minutes rated 8 with one usable heart-rate block."""
    return _parts(days, (10, 165, bpm), (10, 165, None), rpe=8)


def _assert_insufficient(est):
    assert _hr(est).estimate is None and _hr(est).abstain == "insufficient"
    assert _hr(est).confidence == 0.0
    _assert_held(est)


def test_baseline_blocks_not_compared_do_not_count():
    """Repro: one block at 165 W was compared; eleven at 169 W, inside the
    tolerance but not the nearest, met the minimum for it. 240 W -> 233 W."""
    est = _estimate([_parts(18, (10, 165, 130)), _r(19, 169, 140)]
                    + _harder(136, (1, 2)))
    _assert_insufficient(est)
    # There is plenty within 5 W: the reason must not deny it.
    assert "only the closest within 5 W counts" in _hr(est).reason
    assert "too little steady riding within" not in _hr(est).reason


def test_an_excluded_ride_does_not_unlock_the_recent_minimum():
    """Repro: two blocks are too few, until a ride 50 bpm off, itself left out,
    brought its own blocks. 240 W -> 233 W."""
    rides = [_r(18, 165, 130), _one_block(1), _one_block(2)]
    _assert_insufficient(_estimate(rides))
    est = _estimate(rides + [_r(3, 165, 180, 8)])
    _assert_insufficient(est)
    assert "leaving out 1 recent ride with heart rate far from" in _hr(est).reason


def test_baseline_compared_only_with_an_excluded_ride_does_not_count():
    """Enough recent blocks stay, but against one baseline block; the other
    eleven were only ever compared with the ride left out."""
    est = _estimate([_parts(18, (10, 165, 130)), _r(19, 171, 130)]
                    + _harder(136, (1, 2)) + [_r(3, 171, 180, 8)])
    _assert_insufficient(est)


@pytest.mark.parametrize("minutes,blocks", [(35, 6), (30, 5)])
def test_six_compared_baseline_blocks_confirm_a_drop_five_do_not(minutes, blocks):
    """The unused 169 W blocks add nothing to either the minimum or the
    confidence, and nor does a recent ride that was left out."""
    est = _estimate([_parts(18, (minutes, 165, 130)), _r(19, 169, 140)]
                    + _harder(136, (1, 2)) + [_r(3, 165, 180, 8)])
    if blocks < fe.HR_MIN_BASE_BLOCKS:
        _assert_insufficient(est)
        return
    assert _hr(est).agreeing == 2 and "6 bpm higher" in _hr(est).reason
    # 2 of 3 rides clean, 22 recent blocks, 6 of 12 baseline blocks.
    assert _hr(est).confidence == pytest.approx(0.6 * 0.8 * 2 / 3 * 6 / 12)
    assert est.direction == "down" and est.proposed_ftp == 233


def test_confidence_counts_only_retained_recent_blocks():
    """Two rides of two blocks each stay in; the excluded hour adds none."""
    short = [_parts(d, (15, 165, 136), (10, 165, None), rpe=8) for d in (1, 2)]
    est = _estimate([_r(18, 165, 130)] + short + [_r(3, 165, 180, 8)])
    assert _hr(est).confidence == pytest.approx(
        0.6 * 0.8 * 2 / 3 * 4 / 12 * 11 / 12)
    assert est.direction == "down"


@pytest.mark.parametrize("days", [(1, 2), (1, 2, 3, 4, 5, 6)])
def test_reusing_a_baseline_block_does_not_add_support(days):
    """Five baseline blocks, compared with every block of every recent ride,
    are five."""
    est = _estimate([_parts(18, (30, 165, 130))] + [_r(19, 169, 140)]
                    + _harder(136, days))
    _assert_insufficient(est)


def test_reusing_baseline_blocks_does_not_add_confidence():
    base = [_parts(18, (35, 165, 130))]
    two, six = (_hr(_estimate(base + _harder(136, days)))
                for days in ((1, 2), (1, 2, 3, 4, 5, 6)))
    want = pytest.approx(0.6 * 0.8 * 6 / 12)
    assert two.confidence == want and six.confidence == want


# A baseline a line can be fitted through (132 to 133 bpm at 165 W), and one
# it cannot.
_SUPPORT_BASE = {
    "fitted line": lambda: [_r(18, 140, 126), _r(19, 190, 140)],
    "matched power": lambda: [_r(18, 165, 133)],
}
_both_paths = pytest.mark.parametrize("base", _SUPPORT_BASE.values(),
                                      ids=_SUPPORT_BASE)


@_both_paths
@pytest.mark.parametrize("bpm", [
    pytest.param(180, id="excluded high"), pytest.param(90, id="excluded low"),
    pytest.param(143, id="anomalous")])
def test_an_unusable_ride_does_not_unlock_the_recent_minimum(base, bpm):
    """Repros: two blocks are too few, and an hour that is left out or only
    counted at a discount took 240 W to 233 W by adding its own."""
    rides = base() + [_one_block(1, 139), _one_block(2, 139)]
    _assert_insufficient(_estimate(rides))
    est = _estimate(rides + [_r(3, 165, bpm, 8)])
    _assert_insufficient(est)
    reason = _hr(est).reason
    assert "leaving out 1 recent ride with heart rate far from" in reason
    assert ("within 5 W" in reason) == (base is _SUPPORT_BASE["matched power"])


def test_baseline_compared_only_with_an_anomalous_ride_does_not_count():
    est = _estimate([_parts(18, (10, 165, 130)), _r(19, 171, 130)]
                    + _harder(136, (1, 2)) + [_r(3, 171, 140, 8)])
    _assert_insufficient(est)


@_both_paths
@pytest.mark.parametrize("extra", [
    [], pytest.param([143], id="anomalous"), pytest.param([180], id="excluded")])
def test_a_well_supported_week_still_drops(base, extra):
    est = _estimate(base() + _harder(139, (1, 2))
                    + [_r(3, 165, bpm, 8) for bpm in extra])
    assert _hr(est).estimate < CURRENT and _hr(est).agreeing == 2
    assert "higher" in _hr(est).reason
    assert est.direction == "down" and est.proposed_ftp == 233


@_both_paths
@pytest.mark.parametrize("bpm", [143, 180], ids=["anomalous", "excluded"])
def test_an_unusable_ride_only_lowers_confidence(base, bpm):
    """Two blocks each on two clean rides: an anomalous hour's eleven more
    doubled the confidence, although it is the less certain week."""
    short = [_parts(d, (15, 165, 139), (10, 165, None), rpe=8) for d in (1, 2)]
    alone = _hr(_estimate(base() + short))
    est = _hr(_estimate(base() + short + [_r(3, 165, bpm, 8)]))
    assert alone.agreeing == est.agreeing == 2
    assert est.confidence == pytest.approx(alone.confidence * 2 / 3)


@_both_paths
def test_a_mostly_anomalous_week_says_so(base):
    """Not "too little riding": there is plenty, and its heart rate is off."""
    est = _estimate(base() + [_one_block(1, 139), _one_block(2, 139)]
                    + _harder(143, (3, 4, 5)))
    assert _hr(est).abstain == "anomalous"
    assert "3 of 5 recent rides" in _hr(est).reason
    assert "well above what their power predicts" in _hr(est).reason
    _assert_held(est)


_DIRECTION_BASE = {
    "fitted line": lambda: [_r(18, 140, 120), _r(19, 190, 140)],
    "matched power": lambda: [_r(18, 165, 130)],
}
_direction_paths = pytest.mark.parametrize(
    "base", _DIRECTION_BASE.values(), ids=_DIRECTION_BASE)


@_direction_paths
@pytest.mark.parametrize("rating", [None, 8])
def test_an_anomalous_ride_does_not_supply_a_drop(base, rating):
    """Repros: 0.8 bpm up on two rides is no change, until a ride 11.5 bpm up
    took the mean past 1 bpm. 240 W -> 233 W."""
    rides = base() + _harder(130.8, (1, 2))
    for third in (None, 130.8):
        _assert_held(_estimate(rides + [_r(3, 165, third, rating)]))
    est = _estimate(rides + [_r(3, 165, 141.5, rating)])
    _assert_held(est)
    assert _hr(est).estimate == CURRENT and _hr(est).agreeing == 0
    assert "the 2 recent rides with normal heart rate do not" in _hr(est).reason
    assert "1 ride with unusually high heart rate" in _hr(est).reason
    # Half, like any hold on rides that disagree.
    same = _hr(_estimate(rides + [_r(3, 165, 130.8, rating)]))
    assert _hr(est).confidence == pytest.approx(0.5 * same.confidence * 2 / 3)
    assert "bpm higher" not in _hr(est).reason


@_direction_paths
def test_an_anomalous_ride_does_not_reverse_the_others(base):
    """Two rides 1.5 bpm up and three 2.9 down are 1 bpm lower; five anomalous
    rides made that 1 bpm higher, with two rides agreeing."""
    est = _estimate(base() + _harder(141.9, (1, 2, 3, 4, 5))
                    + _harder(131.5, (6, 7)) + _harder(127.1, (8, 9, 10)))
    assert _hr(est).estimate == CURRENT and _hr(est).agreeing == 0
    _assert_held(est)


@pytest.mark.parametrize("clean", [
    pytest.param([(5, 190, 95), (6, 190, 95), (7, 130, 172.4), (8, 130, 172.4)],
                 id="fewer bpm, worse watts per heartbeat"),
    pytest.param([(5, 130, 187.4), (6, 130, 187.4), (7, 190, 85), (8, 190, 85)],
                 id="more bpm, better watts per heartbeat"),
])
def test_clean_rides_that_contradict_themselves_do_not_support_a_drop(clean):
    """Anomalous rides made both averages worse, and the two worse clean rides
    agreed."""
    base = [_r(18, 130, 180), _r(19, 190, 90), _r(20, 130, 180)]
    est = _estimate(base + [_r(*ride, 8) for ride in clean]
                    + _harder(101.9, (1, 2, 3, 4), 190))
    assert _hr(est).estimate == CURRENT and _hr(est).agreeing == 0
    assert "do not show the change the average does" in _hr(est).reason
    _assert_held(est)


def test_an_anomalous_ride_does_not_supply_a_raise():
    """The mirror. Anomalous heart rate is always high, so it can only help a
    raise through watts per heartbeat: three rides averaging under 0.3% better,
    and one 8 bpm up on 5 W more at a power where 5 W is 8%."""
    def ride(days, watts, better):
        return _r(days, watts, watts / (62 / 130 * (1 + better)))
    clean = [ride(1, 60.5, 0.0035), ride(2, 60.5, 0.0035), ride(3, 60.5, 0.001)]
    base = [_r(18, 62, 130)]
    sig = fe.hr_efficiency_signal(base + clean, 120.0, _NOW)
    assert sig.estimate == 120.0
    sig = fe.hr_efficiency_signal(base + clean + [_r(4, 67, 138.1)], 120.0, _NOW)
    assert sig.estimate == 120.0 and sig.agreeing == 0
    assert "do not show the change the average does" in sig.reason


@_direction_paths
@pytest.mark.parametrize("bpm,sign", [(131.5, -1), (126, 1)])
def test_an_anomalous_ride_counts_a_fifth_when_the_others_agree(base, bpm, sign):
    """Both directions: the clean rides set it, and the anomalous one keeps
    its discounted say in the size."""
    def size(hr):
        if base is _DIRECTION_BASE["fitted line"]:
            return -(hr - 130) / 0.4 / 165
        return 130 / hr - 1
    sig = fe.hr_efficiency_signal(
        base() + [_r(1, 165, bpm), _r(2, 165, bpm), _r(3, 165, 139)],
        CURRENT, _NOW)
    w = [fe.recency_weight(d) for d in (1, 2, 3)]
    want = (((w[0] + w[1]) * size(bpm) + 0.2 * w[2] * size(139))
            / (w[0] + w[1] + 0.2 * w[2]))
    assert 0 < want * sign < fe.HR_MAX_SHIFT
    assert sig.estimate == pytest.approx(CURRENT * (1 + want))
    assert sig.agreeing == 2
    assert "1 ride with unusually high heart rate" in sig.reason


# ------------------------------------------------ after the drift adjustment
def _halves(days, first, second, rpe=8, watts=165):
    """An hour whose heart rate steps down (or up) after 1,950 s, the middle
    of what follows the warm-up."""
    return _with_hr(_r(days, watts, first, rpe), [first] * 1950 + [second] * 1650)


def _drifting_base(base, drift):
    return [_with_hr(r, [h + drift * (t / 3600 - 0.5)
                         for t, h in enumerate(r.heartrate)]) for r in base()]


def _assert_drift_hold(est, agreeing=None):
    assert _hr(est).estimate == CURRENT
    assert "holding" in _hr(est).reason and "%)" not in _hr(est).reason
    if agreeing is not None:
        assert _hr(est).agreeing == agreeing
    _assert_held(est)


@_direction_paths
@pytest.mark.parametrize("third", [None, 141])
def test_an_anomalous_ride_does_not_replace_what_drift_took_away(base, third):
    """Two rides' higher heart rate is offset by their own falling drift: no
    drop, and a third ride 11 bpm up does not make it one."""
    est = _estimate(base() + [_halves(1, 135, 128), _halves(2, 135, 128),
                              _r(3, 165, third)])
    _assert_drift_hold(est)
    assert "less HR drift" in _hr(est).reason


@_direction_paths
@pytest.mark.parametrize("third", [None, 141])
def test_clean_rides_that_still_point_down_after_drift_drop(base, third):
    """The control: the same drift on rides 3 bpm higher leaves enough."""
    est = _estimate(base() + [_halves(1, 138, 131), _halves(2, 138, 131),
                              _r(3, 165, third)])
    hr = _hr(est)
    assert hr.estimate < CURRENT and hr.agreeing == 2
    assert "HR drift on long steady rides" in hr.reason
    assert est.direction == "down" and est.proposed_ftp == 233


@_direction_paths
def test_a_move_drift_leaves_too_small_to_count_holds(base):
    """All rides clean: what is left is under 1 bpm, or 0.3% per heartbeat."""
    bpm = 133 if base is _DIRECTION_BASE["matched power"] else 132
    est = _estimate(_drifting_base(base, 14) + _harder(bpm))
    _assert_drift_hold(est)
    assert "too small to count" in _hr(est).reason


def test_an_anomalous_rides_own_drift_does_not_stand_in_for_the_clean_rides():
    """Judged on their own drift the clean rides hold, whatever the third
    ride's drift would have left them."""
    base = _drifting_base(_DIRECTION_BASE["matched power"], 8)
    est = _estimate(base + _harder(132.25, (1, 2)) + [_r(3, 165, 141, None, 14)])
    _assert_drift_hold(est)
    assert "on the 2 rides with normal heart rate" in _hr(est).reason


def _minutes(ride, minutes):
    """The ride's first ``minutes``; under 45 are too short to show drift."""
    n = minutes * 60
    return dataclasses.replace(ride, duration_s=n, power=ride.power[:n],
                               heartrate=ride.heartrate[:n],
                               cadence=ride.cadence[:n])


@pytest.mark.parametrize("before,recent", [
    pytest.param(40, 40, id="no drift data"),
    pytest.param(40, 60, id="none before"),
    pytest.param(60, 40, id="none recent"),
    pytest.param(60, 60, id="same drift"),
])
def test_a_vote_at_the_threshold_stands_when_drift_changes_nothing(before, recent):
    """Exactly 0.5 bpm up is a vote, and with nothing to adjust for rounding
    must not take it away."""
    rides = [_minutes(_r(18, 140, 120), before), _minutes(_r(19, 190, 140), before)]
    rides += [_minutes(_r(1, 165, 130.5, 8), recent),
              _minutes(_r(2, 165, 132.8, 8), recent)]
    est = _estimate(rides)
    assert _hr(est).agreeing == 2 and "drift" not in _hr(est).reason
    assert est.direction == "down" and est.proposed_ftp == 233


def test_drift_can_leave_watts_per_heartbeat_too_small_to_count():
    """Still over 1 bpm higher, but on 4 W more that is under 0.3%."""
    base = _DIRECTION_BASE["matched power"]
    rides = _harder(133.7, (1, 2), 169)
    assert _estimate(base() + rides).proposed_ftp == 233
    _assert_drift_hold(_estimate(_drifting_base(base, 2) + rides))


def test_all_the_rides_together_must_also_clear_the_band_after_drift():
    """The clean rides are still over 1 bpm lower; with the anomalous ride the
    average no longer is."""
    sig = _hr(_estimate([_r(18, 165, 130), _r(1, 167, 127, 2, 7),
                         _r(2, 165, 128.25, 8, 7), _r(3, 165, 140)]))
    assert sig.estimate == CURRENT and "too small to count" in sig.reason


def _stepped(days, watts, mean, drift, rpe=None):
    """An hour averaging about ``mean`` bpm whose heart rate steps up by
    ``drift`` percent at 1,950 s."""
    return _halves(days, mean * (1 - drift / 200), mean * (1 + drift / 200),
                   rpe, watts)


@pytest.mark.parametrize("rides", [
    pytest.param([(18, 191, 130, 14), (1, 187, 131.2, 7, 8),
                  (2, 190, 133.7, 7, 8)], id="bpm"),
    pytest.param([(18, 161, 130, 8), (1, 164, 134.3, 5, 8),
                  (2, 166, 134.7, 8, 8)], id="watts per heartbeat"),
])
def test_a_vote_after_drift_needs_both_measures(rides):
    """After drift one ride points down by one measure and not the other."""
    est = _estimate([_stepped(*r) for r in rides])
    _assert_drift_hold(est, agreeing=1)
    assert "allowing for HR drift only 1 of the 2 rides" in _hr(est).reason


def test_the_clean_rides_must_clear_the_per_heartbeat_band_after_drift():
    """Two of three still point down, but the three average under 0.3%; only
    the anomalous ride takes the whole average past it."""
    est = fe.estimate_ftp_from_rides(
        [_stepped(*r) for r in [
            (18, 228, 150, 0), (1, 232, 153.9, 0, 8), (2, 230, 152.6, 0, 8),
            (3, 231, 151.5, -2, 8), (4, 224, 160, 0)]], 300.0, _NOW)
    assert _hr(est).estimate == 300.0 and _hr(est).agreeing == 2
    assert "on the 3 rides with normal heart rate" in _hr(est).reason
    assert est.proposed_ftp == 300


def test_all_the_rides_together_must_clear_the_per_heartbeat_band_after_drift():
    """Well over 1 bpm lower, on 5 W less: with the anomalous ride and its
    drift, under 0.3% better per heartbeat."""
    sig = _hr(_estimate([_stepped(*r) for r in [
        (18, 165, 130, 0), (1, 160, 125, 0, 2), (2, 160, 125, 0, 2),
        (3, 170, 139, 15)]]))
    assert sig.estimate == CURRENT and sig.agreeing == 2
    assert "too small to count; holding" in sig.reason


def test_anomalous_drift_cannot_turn_a_raise_into_a_drop():
    """Two clean rides 4 bpm lower; two anomalous ones bring the average near
    zero, and their drift is worth more than what is left of it."""
    sig = fe.hr_efficiency_signal([_stepped(*r) for r in [
        (18, 340, 137, 0), (19, 360, 163, 0), (1, 350, 146, 0),
        (2, 350, 146, 0), (3, 350, 161.5, 30), (4, 350, 161.5, 30)]],
        400.0, _NOW)
    assert "bpm lower" in sig.reason and "too small to count" in sig.reason
    assert sig.estimate == 400.0


def test_a_hold_the_clean_rides_decide_quotes_their_drift():
    """Their drift fell; the average with the anomalous ride's rose, which
    read as "less HR drift ... 0.7% vs 0.0% before"."""
    est = _estimate([_stepped(*r) for r in [
        (18, 165, 130, 0), (1, 165, 131.05, -0.6, 8), (2, 165, 131.05, -0.6, 8),
        (3, 165, 140, 12.5)]])
    _assert_drift_hold(est)
    assert "with less HR drift" in _hr(est).reason
    assert "HR drift on those rides -0.6% vs 0.0% before" in _hr(est).reason
    assert "0.7%" not in _hr(est).reason


def test_less_drift_still_reduces_a_capped_move():
    est = _hr(_estimate(_drifting_base(_DIRECTION_BASE["matched power"], 14)
                        + _harder(138)))
    assert est.estimate == pytest.approx(
        CURRENT * (1 - fe.HR_MAX_SHIFT + fe.DECOUPLING_MAX_NUDGE), abs=0.1)


def test_rides_must_still_agree_after_drift():
    """Under 1 bpm up is a vote, until less drift on both rides outweighs it: then
    the drop rests on the other ride."""
    base = _DIRECTION_BASE["fitted line"]
    rides = [_r(1, 165, 131.3, 8), _r(2, 165, 135.3, 8)]
    without = _estimate(base() + rides)
    assert _hr(without).agreeing == 2 and without.proposed_ftp == 233
    est = _estimate(_drifting_base(base, 14) + rides)
    _assert_drift_hold(est, agreeing=1)
    assert "allowing for HR drift only 1 of the 2 rides" in _hr(est).reason


@_direction_paths
def test_drift_does_not_take_a_move_past_the_cap(base):
    week = _estimate(base() + [_r(d, 165, 122, 5, -14) for d in (1, 2, 3)])
    if base is _DIRECTION_BASE["matched power"]:
        assert week.proposed_ftp == 246      # 247 with 1.5% on top of the cap
    est = _hr(week)
    assert est.estimate == pytest.approx(CURRENT * (1 + fe.HR_MAX_SHIFT))
    assert "(+5.0%)" in est.reason and est.agreeing == 3


@_direction_paths
def test_a_raise_still_moves_with_drift(base):
    """Less drift adds to a raise, more takes from it."""
    def size(drift):
        sig = _hr(_estimate(base() + [_r(d, 165, 128, 2, drift)
                                      for d in (1, 2, 3)]))
        assert sig.agreeing == 3
        return sig.estimate
    assert CURRENT < size(3) < size(0) < size(-3)
    est = _estimate(base() + [_r(d, 165, 128, 2, 3) for d in (1, 2, 3)])
    assert est.direction == "up"


def test_hr_reason_and_effect_direction_agree():
    """Random fallback weeks: the reason, the estimate and the agreeing rides
    all name the direction of the matched-power offset, or none."""
    rng = random.Random(13)
    seen = {"lower": 0, "higher": 0, "neither": 0}
    for _ in range(150):
        base = [_r(d, rng.randint(160, 175), rng.randint(130, 144))
                for d in (18, 19, 20)]
        recent = [_r(d, rng.randint(158, 180), rng.randint(126, 150),
                     rng.choice([None, 2, 5, 8, 9]))
                  for d in rng.sample(range(1, 14), rng.randint(2, 4))]
        est = _estimate(base + recent)
        hr = _hr(est)
        case = [(r.power[0], r.heartrate[0], r.rpe) for r in base + recent]
        word = next((w for w in ("lower", "higher") if w in hr.reason), "neither")
        seen[word] += 1
        if word == "lower":
            assert hr.estimate >= CURRENT, (case, hr)
        elif word == "higher":
            assert hr.estimate <= CURRENT, (case, hr)
        else:
            assert hr.estimate in (None, CURRENT), (case, hr)
        if est.direction == "down":
            assert word == "higher" and hr.agreeing >= 2, (case, est)
    assert min(seen.values()) >= 10, seen


def test_regression_path_preserves_revision12_sign_gate():
    est = _estimate(_lower_low_power_higher(6, 10))
    assert _hr(est).estimate == CURRENT and _hr(est).agreeing == 0
    assert "do not agree" in _hr(est).reason
    assert est.direction == "unchanged"


def test_the_fallback_has_the_same_sign_gate():
    """+7 bpm on 160 against -5 on 100: higher on average in bpm, better on
    average in watts per heartbeat. Hold."""
    base = [_r(18, 130, 160), _r(19, 190, 100), _r(20, 130, 160)]
    sig = fe.hr_efficiency_signal(
        base + [_r(1, 130, 167), _r(2, 190, 95)], CURRENT, _NOW)
    assert sig.estimate == CURRENT and sig.agreeing == 0
    assert "do not agree" in sig.reason


# ================================================ R13.3 individual RPE votes
def _neutral(days, neutral, rpe):
    return dataclasses.replace(_typed(days, rpe), neutral_rpe=neutral)


def _rpe_signal(rides):
    return fe.rpe_signal(rides, CURRENT, _NOW)


def test_nearest_integer_rpe_does_not_supply_harder_vote():
    """150 W for an hour predicts 3.985; the 4 a rider can enter is that."""
    assert fe.expected_rpe(150 / CURRENT, 3600) == pytest.approx(3.985, abs=0.01)
    sig = _rpe_signal([_r(1, 150, None, 4), _r(2, 150, None, 4),
                       _r(3, 165, None, 9), _r(4, 165, None, 9)])
    assert sig.estimate < CURRENT and sig.agreeing == 2


def test_two_neutral_ratings_and_one_outlier_cannot_drop():
    """Repro: 4, 4 and 9 were three rides agreeing: 240 -> 238."""
    est = _estimate([_r(1, 150, None, 4), _r(2, 150, None, 4),
                     _r(3, 165, None, 9)])
    assert est.direction == "unchanged" and est.proposed_ftp == CURRENT
    assert _rpe(est).agreeing == 1
    assert "only 1 of 3 rated rides" in _rpe(est).reason


def test_three_meaningfully_harder_ratings_can_drop_without_hr():
    est = _estimate(_harder(None))
    assert _rpe(est).agreeing == 3
    assert est.direction == "down" and est.proposed_ftp == 233


@pytest.mark.parametrize("neutral,direction", [(6.5, "down"), (7.5, "up")])
def test_rpe_agreement_exactly_at_half_point(neutral, direction):
    est = _estimate([_neutral(d, neutral, 7) for d in (1, 2, 3)])
    assert _rpe(est).agreeing == 3
    assert est.direction == direction


@pytest.mark.parametrize("neutral,outlier", [(6.51, 10), (7.49, 2)])
def test_rpe_agreement_just_inside_neutral_band(neutral, outlier):
    """0.49 points off is no vote, though the far-off third ride takes the
    average well past the threshold."""
    sig = _rpe_signal([_neutral(1, neutral, 7), _neutral(2, neutral, 7),
                       _neutral(3, 5.0, outlier)])
    assert sig.agreeing == 1
    assert sig.estimate == CURRENT and "holding" in sig.reason


def test_rpe_vote_respects_workout_specific_neutral():
    """165 W rated 7: harder than the curve's 5, easier than a neutral of 8,
    and neutral for a workout expected to feel like a 7."""
    rides = [_r(d, 165, None, 7) for d in (1, 2, 3)]
    curve = _rpe_signal(rides)
    assert curve.estimate < CURRENT and curve.agreeing == 3
    easier = _rpe_signal([dataclasses.replace(r, neutral_rpe=8.0) for r in rides])
    assert easier.estimate > CURRENT and easier.agreeing == 3
    mixed = _rpe_signal([dataclasses.replace(r, neutral_rpe=7.0)
                         for r in rides[:2]] + _harder(None, days=(3,)))
    assert mixed.estimate == CURRENT and mixed.agreeing == 1


def test_rpe_sign_gate_survives_agreement_change():
    """Two meaningful easier votes, but the average gap says harder."""
    sig = _rpe_signal([_typed(1, 9), _typed(2, 4), _typed(3, 4)])
    assert sig.estimate == CURRENT and sig.agreeing == 0
    assert "do not agree" in sig.reason


# ================================================ the decision matrix
_HARD, _NEUTRAL, _EASY = 8, 5, 2      # ratings of an hour at 165 W (predicts 5)


def _week(ratings, hr):
    """Rides at 165 W in the last fortnight, one per rating (None: unrated)."""
    line = 120 + 0.25 * (165 - 140)
    base, bpm = {
        "higher": (_baseline(), line + 5),
        "higher, matched blocks": (_alike(), 141),
        "lower": (_baseline(), line - 5),
        "neutral": (_baseline(), line),
        "missing": ([_with_hr(r, []) for r in _baseline()], None),
        "faulty": (_baseline(), 230),
        "anomalous": (_baseline(), line + 10),
        # 2.2% fewer watts per heartbeat, at another power.
        "unmatched": (_alike(175, 140), 135),
    }[hr]
    return base + [_r(1 + 2 * i, 165, bpm, rpe) for i, rpe in enumerate(ratings)]


@pytest.mark.parametrize("ratings,hr,allowed", [
    ((None, None, None), "higher", False),
    ((_HARD, None, None), "higher", False),
    ((_HARD, _NEUTRAL, _NEUTRAL), "higher", False),
    ((_HARD, _HARD), "higher", True),
    ((_HARD, _HARD), "higher, matched blocks", True),
    ((_HARD, _HARD), "missing", False),
    ((_HARD, _HARD, _HARD), "missing", True),
    ((_HARD, _HARD, _HARD), "lower", False),
    ((_HARD, _HARD, _HARD), "neutral", False),
    ((_HARD, _HARD, _HARD), "faulty", False),
    ((_HARD, _HARD, _HARD), "anomalous", False),
    ((_HARD, _HARD, _HARD), "unmatched", False),
    ((_HARD, _NEUTRAL, _NEUTRAL), "missing", False),
    ((_EASY, _EASY, _EASY), "higher", False),
])
def test_estimator_decision_matrix(ratings, hr, allowed):
    est = _estimate(_week(ratings, hr))
    if allowed:
        assert est.direction == "down"
        assert CURRENT * (1 - fe.WEEKLY_CAP) <= est.proposed_ftp < CURRENT
    else:
        assert est.direction != "down" and est.proposed_ftp >= CURRENT
