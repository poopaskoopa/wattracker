"""#540 revision 12: heart rate points only where its bpm offset points.

The reason text and the neutral band use the weighted mean bpm offset at
matched power; the direction used the weighted mean of per-ride shifts, each
ride's bpm turned into a share of its own power. Rides at different powers
weigh differently in the two, so they could disagree on the sign: 240 -> 233
with the reason "2 bpm lower", or a raise to 244 with "1 bpm higher".
"""
import datetime as dt
import random

import pytest

from wattracker import ftp_estimate as fe

_NOW = dt.datetime(2026, 12, 24, 12)


def _pred(watts):
    return 120 + 0.25 * (watts - 140)


def _ride(days, watts, dh, rpe=None, s=3600):
    return fe.Ride(_NOW - dt.timedelta(days=days), s, [float(watts)] * s,
                   [_pred(watts) + dh] * s, [90] * s, rpe)


def _base(s=3600):
    return [_ride(d, w, 0.0, s=s) for d, w in
            ((18, 150), (22, 170), (26, 160), (30, 180), (34, 150), (40, 170))]


def _hr(est):
    return next(s for s in est.signals if s.name == "hr_efficiency")


def _lower_low_power_higher(rpe_a=None, rpe_b=None):
    # hr_sign.py: low-power rides +7.9 bpm, high-power rides -11.9 bpm.
    a = lambda d: _ride(d, 125, 7.9, rpe_a)  # noqa: E731
    b = lambda d: _ride(d, 215, -11.9, rpe_b)  # noqa: E731
    return _base() + [a(1), b(4), a(7), b(10)]


def test_lower_heart_rate_on_average_does_not_point_down():
    sig = fe.hr_efficiency_signal(_lower_low_power_higher(), 240, _NOW)
    assert sig.estimate == 240
    assert sig.agreeing == 0
    assert "do not agree" in sig.reason and "lower" not in sig.reason


@pytest.mark.parametrize("rpe_a,rpe_b", [(5, 10), (6, 10), (4, 10)])
def test_harder_ratings_with_mixed_heart_rate_do_not_drop(rpe_a, rpe_b):
    """Repro: 240 -> 233 with the heart-rate reason "2 bpm lower"."""
    est = fe.estimate_ftp_from_rides(_lower_low_power_higher(rpe_a, rpe_b),
                                     240, _NOW)
    assert est.direction == "unchanged" and est.proposed_ftp == 240
    assert est.reasons[0] == ("Rides felt harder, but heart rate does not "
                              "confirm it — no drop.")


def test_higher_heart_rate_on_average_does_not_point_up():
    """hr_sign_up.py: "1 bpm higher" used to raise 240 -> 244."""
    rides = _base() + [_ride(1, 215, 7.9), _ride(4, 125, -6.0),
                       _ride(7, 215, 7.9), _ride(10, 125, -6.0)]
    sig = fe.hr_efficiency_signal(rides, 240, _NOW)
    assert sig.estimate == 240
    assert "do not agree" in sig.reason and "higher" not in sig.reason


@pytest.mark.parametrize("dh,word", [(-3.0, "lower"), (3.0, "higher")])
def test_consistent_heart_rate_still_points(dh, word):
    rides = _base() + [_ride(d, w, dh) for d, w in
                       ((1, 125), (4, 215), (7, 160), (10, 190))]
    sig = fe.hr_efficiency_signal(rides, 240, _NOW)
    assert f"3 bpm {word}" in sig.reason
    assert sig.agreeing == 4
    assert (sig.estimate > 240) if dh < 0 else (sig.estimate < 240)


def test_the_drop_gate_names_lower_heart_rate():
    """Harder ratings against heart rate pointing up: the gate says so."""
    rides = _base() + [_ride(d, w, -3.0, 10) for d, w in
                       ((1, 150), (4, 170), (7, 160), (10, 180))]
    est = fe.estimate_ftp_from_rides(rides, 240, _NOW)
    assert _hr(est).estimate > 240
    assert {s.name: s for s in est.signals}["rpe"].estimate < 240
    drop = fe.drop_held_back(est.signals, 240.0)
    assert drop == ("Rides felt harder, but heart rate is lower at matched "
                    "power — no drop.")


def test_heart_rate_fuzz_never_points_against_its_reason():
    """Random multi-ride weeks at mixed powers, every residual inside the
    anomaly (+8 bpm) and fault (12 bpm) limits. Most weeks pair
    low-power rides above the fit with high-power rides below it, which is
    where the two means part ways."""
    rng = random.Random(0)
    base = _base(s=1200)
    held = 0
    for _ in range(200):
        days = rng.sample(range(1, 14), rng.randint(2, 5))
        split = rng.random() < 0.8
        recent = []
        for d in days:
            if split and rng.random() < 0.5:
                w, dh = rng.randint(110, 140), rng.uniform(3, 7.9)
            elif split:
                w, dh = rng.randint(190, 240), -rng.uniform(6, 11.9)
            else:
                w, dh = rng.randint(110, 240), rng.uniform(-11.9, 7.9)
            recent.append(_ride(d, w, round(dh, 1),
                                rng.choice([None, 3, 5, 6, 7, 8, 9, 10]),
                                s=1200))
        est = fe.estimate_ftp_from_rides(base + recent, 240, _NOW)
        hr = _hr(est)
        case = [(r.when, r.power[0], r.heartrate[0], r.rpe) for r in recent]
        if "lower" in hr.reason:
            assert hr.estimate >= 240, (case, hr)
            assert est.direction != "down", (case, est.reasons)
        elif "higher" in hr.reason:
            assert hr.estimate <= 240, (case, hr)
        else:
            assert hr.estimate in (None, 240), (case, hr)
        held += "do not agree" in hr.reason
    # The mismatch weeks exist in this sample and are now held.
    assert held >= 5
