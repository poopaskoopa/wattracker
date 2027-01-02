"""#540 revision 13, R13.5 and R13.6: accepting a ramp test behind a newer FTP.

R13.5: an FTP set after the test - later the same day included - is replaced
only once the rider confirms it. R13.6: that confirmation is for the FTP they
were shown (``ftp_version``), and an FTP committed while the acceptance is in
flight wins.

Interleaving is by hooking the call the other request has to land before, not
by timing.
"""
import datetime as dt
import sqlite3
from contextlib import closing

import pytest

from wattracker import config, db, ftp_check
from wattracker import server as server_mod
from wattracker.ingest import importer
from wattracker.prescribe.planner import RAMP_TEST_NAME

from test_ftp_revision10 import _day, _history, _pending_check, _ramp, client  # noqa: F401
from test_ftp_revision11 import _FAILING_TRIGGERS, _sql
from test_ramp_test import _ridden_stream

try:
    import test_dom_smoke as dom
    from test_dom_smoke import (  # noqa: F401
        browser, console_errors, live_server, page,
    )
except pytest.skip.Exception:  # no playwright: only the dialog test skips
    dom = None

DAY = dt.date(2026, 12, 22)
RAMP_FTP = 172.5


def _at(hour, minute=0, day=DAY):
    return dt.datetime.combine(day, dt.time(hour, minute))


@pytest.fixture()
def clock(monkeypatch):
    """Set the app's idea of now: ``clock(12)`` is 12:00 UTC on ``DAY``."""
    def set_to(hour, minute=0, day=DAY):
        now = _at(hour, minute, day)
        monkeypatch.setattr(server_mod, "utc_now", lambda: now)
        monkeypatch.setattr(server_mod, "utc_today", now.date)
        monkeypatch.setattr(db, "utc_now", lambda: now)
    return set_to


def _ramp_at(uid, when, ftp=209):
    stream = _ridden_stream(ftp, steps_completed=13)
    return importer.save_ride_record(
        user_id=uid, started_at=when, duration_s=len(stream),
        samples={"power": stream, "cadence": [], "heartrate": []},
        session_name=RAMP_TEST_NAME, ftp=ftp,
    )[0]


def _accept(client, activity_id, **extra):
    return client.post("/api/ftp/ramp-test/accept",
                       json={"activity_id": activity_id, **extra})


def _confirm(client, activity_id, refused):
    return _accept(client, activity_id, confirm_older=True,
                   ftp_version=refused.json()["ftp_version"])


def _snapshot(uid):
    with closing(sqlite3.connect(config.db_path())) as conn:
        suggestions = conn.execute(
            "SELECT * FROM ftp_suggestions WHERE user_id=? ORDER BY id", (uid,)
        ).fetchall()
        checks = conn.execute(
            "SELECT * FROM ftp_checks WHERE user_id=? ORDER BY id", (uid,)
        ).fetchall()
    return {
        "training_ftp": importer.training_ftp(uid),
        "override": db.get_user_settings(uid).get("ftp"),
        "history": _history(uid),
        "latest_check_id": db.latest_ftp_check_id(uid),
        "latest_reset": db.latest_ftp_check(uid, kind="reset"),
        "suggestions": suggestions,
        "checks": checks,
        "confirm_answered": db.ftp_confirm_answered(uid),
    }


def _assert_refused(response, uid, state, *, current_ftp):
    """A 409 describing the FTP as it is now, with ``state`` untouched."""
    assert response.status_code == 409, response.text
    body = response.json()
    assert body["needs_confirmation"] is True
    assert body["current_ftp"] == current_ftp
    assert body["ftp_version"] == (db.latest_ftp_check_id(uid) or 0)
    assert _snapshot(uid) == state
    return body


# ================================================== R13.5: same-day ordering
def test_same_day_manual_ftp_after_ramp_requires_confirmation(client, clock):
    """The review's fixture: test at 00:05, 280 W typed at 12:00, the test
    accepted at 13:00. It used to answer 200 and replace the 280."""
    uid = client.uid
    ride_id = _ramp_at(uid, _at(0, 5))
    clock(12)
    client.post("/profile/ftp", data={"ftp": "280"})
    clock(13)
    before = _snapshot(uid)
    assert before["training_ftp"] == 280

    refused = _accept(client, ride_id)
    body = _assert_refused(refused, uid, before, current_ftp=280)
    assert body == {
        "error": "This test is from 2026-12-22; your FTP was set to 280 W since.",
        "needs_confirmation": True,
        "set_since": True,
        "ride_date": "2026-12-22",
        "current_ftp": 280.0,
        "current_date": "2026-12-22",
        "current_set_at": "2026-12-22T12:00:00",
        "ftp_version": before["latest_check_id"],
    }

    confirmed = _confirm(client, ride_id, refused)
    assert confirmed.status_code == 200, confirmed.text
    assert importer.training_ftp(uid) == confirmed.json()["ftp"] == RAMP_FTP
    assert confirmed.json()["cleared_override"] == 280


def test_same_day_weekly_accept_after_ramp_requires_confirmation(client, clock):
    uid = client.uid
    db.set_rider_ftp(uid, 240, date_iso="2026-12-01", when=_at(9, day=dt.date(2026, 12, 1)))
    ride_id = _ramp_at(uid, _at(0, 5))
    clock(12)
    row = _pending_check(uid)
    client.post("/ftp-suggestion", data={
        "suggestion_id": row["suggestion_id"], "decision": "use"})
    before = _snapshot(uid)
    assert before["training_ftp"] == 247
    clock(13)
    refused = _accept(client, ride_id)
    _assert_refused(refused, uid, before, current_ftp=247)
    assert _confirm(client, ride_id, refused).status_code == 200
    assert importer.training_ftp(uid) == RAMP_FTP


def test_same_day_confirm_prompt_after_ramp_requires_confirmation(client, clock):
    uid = client.uid
    db.add_ftp_entry(uid, "2026-12-01", 232, "estimated")
    ride_id = _ramp_at(uid, _at(0, 5))
    clock(12)
    r = client.post("/ftp-confirm", data={"answer": "confirm"},
                    follow_redirects=False)
    assert r.headers["location"] == "/?ftp_confirm=confirmed"
    before = _snapshot(uid)
    clock(13)
    refused = _accept(client, ride_id)
    _assert_refused(refused, uid, before, current_ftp=232)


def test_same_day_newer_ramp_requires_confirmation(client, clock):
    uid = client.uid
    morning = _ramp_at(uid, _at(0, 5))
    noon = _ramp_at(uid, _at(12), ftp=260)
    clock(13)
    newer = _accept(client, noon)
    assert newer.status_code == 200, newer.text
    before = _snapshot(uid)
    clock(14)
    refused = _accept(client, morning)
    _assert_refused(refused, uid, before, current_ftp=newer.json()["ftp"])
    assert _confirm(client, morning, refused).status_code == 200
    assert importer.training_ftp(uid) == RAMP_FTP


def test_ftp_set_before_ramp_does_not_require_confirmation(client, clock):
    uid = client.uid
    clock(8)
    client.post("/profile/ftp", data={"ftp": "280"})
    ride_id = _ramp_at(uid, _at(10))
    clock(13)
    r = _accept(client, ride_id)
    assert r.status_code == 200, r.text
    assert importer.training_ftp(uid) == RAMP_FTP
    assert r.json()["date"] == r.json()["ride_date"] == "2026-12-22"


def test_ftp_set_while_the_test_was_being_ridden_is_not_newer_than_it(
        client, clock):
    """The result dates from the end of the test, not its start."""
    uid = client.uid
    ride_id = _ramp_at(uid, _at(10))
    clock(10, 5)
    client.post("/profile/ftp", data={"ftp": "280"})
    clock(13)
    assert _accept(client, ride_id).status_code == 200


def test_a_test_whose_end_is_in_the_future_is_ordered_by_its_start(
        client, clock):
    uid = client.uid
    ride_id = _ramp_at(uid, _at(10))
    clock(10, 5)
    client.post("/profile/ftp", data={"ftp": "280"})
    before = _snapshot(uid)
    clock(10, 6)
    _assert_refused(_accept(client, ride_id), uid, before, current_ftp=280)


@pytest.mark.parametrize("start_time", [None, "not a time", "2027-01-05T10:00:00"])
def test_a_test_with_no_usable_time_requires_confirmation(
        client, clock, start_time):
    uid = client.uid
    clock(8, day=dt.date(2026, 12, 20))
    client.post("/profile/ftp", data={"ftp": "280"})
    ride_id = _ramp_at(uid, _at(10))
    with closing(sqlite3.connect(config.db_path())) as conn:
        conn.execute("UPDATE activities SET start_time=? WHERE id=?",
                     (start_time, ride_id))
        conn.commit()
    before = _snapshot(uid)
    clock(13)
    _assert_refused(_accept(client, ride_id), uid, before, current_ftp=280)


_UNUSABLE_STARTS = {
    "null": None, "garbage": "not a time",
    "hour-ahead": "2026-12-22T14:00:00",      # the clock below says 13:00
    "next-year": "2027-01-05T10:00:00",
}
_unusable = pytest.mark.parametrize(
    "start_time", list(_UNUSABLE_STARTS.values()), ids=list(_UNUSABLE_STARTS))


def _undated_ramp(uid, start_time):
    ride_id = _ramp_at(uid, _at(10, day=dt.date(2026, 12, 1)))
    with closing(sqlite3.connect(config.db_path())) as conn:
        conn.execute("UPDATE activities SET start_time=? WHERE id=?",
                     (start_time, ride_id))
        conn.commit()
    return ride_id


@_unusable
@pytest.mark.parametrize("history,override", [
    (True, False), (True, True), (False, True),
], ids=["row", "row+override", "override"])
def test_an_undated_test_asks_before_replacing_a_legacy_ftp(
        client, clock, start_time, history, override):
    """No reset row: a database from before resets. The FTP used to be
    replaced unasked, and by a row dated in the future."""
    uid = client.uid
    if history:
        db.add_ftp_entry(uid, "2026-12-21", 280, "manual")
    if override:
        db.set_user_ftp_override(uid, 280.0)
    ride_id = _undated_ramp(uid, start_time)
    clock(13)
    before = _snapshot(uid)
    assert before["training_ftp"] == 280 and before["latest_reset"] is None

    refused = _accept(client, ride_id)
    body = _assert_refused(refused, uid, before, current_ftp=280)
    assert body["set_since"] is True
    assert body["ride_date"] == "2026-12-22"

    done = _confirm(client, ride_id, refused)
    assert done.status_code == 200, done.text
    assert done.json()["date"] == "2026-12-22"
    assert done.json()["effective_ftp"] == RAMP_FTP
    assert importer.training_ftp(uid) == RAMP_FTP
    assert _history(uid)[-1] == ("2026-12-22", RAMP_FTP, "ramp_test")


@_unusable
def test_an_undated_first_ftp_is_accepted_and_does_not_hide_a_later_test(
        client, clock, start_time):
    uid = client.uid
    ride_id = _undated_ramp(uid, start_time)
    clock(13)
    first = _accept(client, ride_id)
    assert first.status_code == 200, first.text
    assert first.json()["date"] == first.json()["ride_date"] == "2026-12-22"
    assert _history(uid) == [("2026-12-22", RAMP_FTP, "ramp_test")]
    assert importer.training_ftp(uid) == RAMP_FTP

    tomorrow = dt.date(2026, 12, 23)
    later = _ramp_at(uid, _at(10, day=tomorrow), ftp=260)
    clock(13, day=tomorrow)
    second = _accept(client, later)
    assert second.status_code == 200, second.text
    assert second.json()["ftp"] != RAMP_FTP
    assert (importer.training_ftp(uid) == second.json()["ftp"]
            == second.json()["effective_ftp"])
    assert _history(uid)[-1][0] == "2026-12-23"


def test_ordinary_weekly_check_does_not_trigger_ramp_confirmation(client, clock):
    uid = client.uid
    clock(8, day=dt.date(2026, 12, 14))
    client.post("/profile/ftp", data={"ftp": "240"})
    ride_id = _ramp_at(uid, _at(0, 5))
    clock(12)
    check = _pending_check(uid)
    assert check["checked"] > "2026-12-22T00:05"
    clock(13)
    r = _accept(client, ride_id)
    assert r.status_code == 200, r.text
    assert importer.training_ftp(uid) == RAMP_FTP


def test_legacy_same_day_ambiguous_order_requires_confirmation(client, clock):
    """A row dated the test's day and no reset: a database from before resets
    recorded when. Its version is 0, which the confirmation must still name."""
    uid = client.uid
    db.add_ftp_entry(uid, DAY.isoformat(), 280, "manual")
    ride_id = _ramp_at(uid, _at(10))
    clock(13)
    before = _snapshot(uid)
    refused = _accept(client, ride_id)
    body = _assert_refused(refused, uid, before, current_ftp=280)
    assert body["ftp_version"] == 0 and body["current_set_at"] is None

    unbound = _accept(client, ride_id, confirm_older=True)
    _assert_refused(unbound, uid, before, current_ftp=280)

    assert _confirm(client, ride_id, refused).status_code == 200
    assert importer.training_ftp(uid) == RAMP_FTP


def test_legacy_same_day_row_is_not_explained_by_an_unrelated_reset(
        client, clock):
    uid = client.uid
    clock(8, day=dt.date(2026, 12, 14))
    client.post("/profile/ftp", data={"ftp": "240"})
    db.set_user_ftp_override(uid, None)
    db.add_ftp_entry(uid, DAY.isoformat(), 280, "manual")
    ride_id = _ramp_at(uid, _at(10))
    clock(13)
    before = _snapshot(uid)
    body = _assert_refused(_accept(client, ride_id), uid, before, current_ftp=280)
    # The reset is some other FTP's: it does not date this one.
    assert body["current_set_at"] is None


def test_equal_wattage_does_not_prove_same_ramp_activity(client, clock):
    """Two tests with the same result: the second one's row used to exempt a
    replay of the first."""
    uid = client.uid
    old = _ramp_at(uid, _at(10, day=dt.date(2026, 11, 1)))
    new = _ramp_at(uid, _at(10))
    clock(13)
    accepted = _accept(client, new)
    assert accepted.status_code == 200
    before = _snapshot(uid)
    clock(14)
    refused = _accept(client, old)
    _assert_refused(refused, uid, before, current_ftp=accepted.json()["ftp"])
    assert _confirm(client, old, refused).json()["ftp"] == accepted.json()["ftp"]


def test_refused_ramp_accept_changes_no_persistent_state(client, clock):
    """With a suggestion, an override and a check notice there to disturb."""
    uid = client.uid
    ride_id = _ramp_at(uid, _at(0, 5))
    clock(12)
    client.post("/profile/ftp", data={"ftp": "240"})
    _pending_check(uid)
    clock(13)
    before = _snapshot(uid)
    assert db.pending_ftp_suggestion(uid) is not None
    refused = _accept(client, ride_id)
    _assert_refused(refused, uid, before, current_ftp=240)
    version = refused.json()["ftp_version"]
    for stale in ({}, {"ftp_version": version - 1}, {"ftp_version": 0},
                  {"ftp_version": None}):
        _assert_refused(_accept(client, ride_id, confirm_older=True, **stale),
                        uid, before, current_ftp=240)


# ================================================== R13.6: concurrent changes
def _land_before_write(monkeypatch, uid, winner):
    """Commit ``winner()`` right before the route's own writer runs.

    Returns a dict that holds the winner's committed state once it has."""
    real = db.set_rider_ftp
    won = {}

    def racing(*args, **kwargs):
        if not won:
            won["entered"] = True
            winner()
            won["state"] = _snapshot(uid)
        return real(*args, **kwargs)
    monkeypatch.setattr(db, "set_rider_ftp", racing)
    return won


def _second_connection_manual(uid, watts):
    real = db.set_rider_ftp
    return lambda: real(uid, watts, date_iso=_day())


def test_ramp_accept_loses_race_to_manual_ftp(client, monkeypatch):
    """The review's fixture: a two-day-old test, no FTP yet, and 280 W typed
    between the decision and the write. It used to report success."""
    uid = client.uid
    ride_id = _ramp(uid, 2)
    won = _land_before_write(monkeypatch, uid, _second_connection_manual(uid, 280))
    lost = _accept(client, ride_id)
    assert won["state"]["override"] == won["state"]["training_ftp"] == 280
    _assert_refused(lost, uid, won["state"], current_ftp=280)

    assert _confirm(client, ride_id, lost).status_code == 200
    assert importer.training_ftp(uid) == RAMP_FTP


def test_ramp_accept_loses_race_to_weekly_suggestion(client, monkeypatch):
    uid = client.uid
    db.set_rider_ftp(uid, 240, date_iso=_day(-30),
                     when=dt.datetime.fromisoformat(_day(-30)))
    row = _pending_check(uid)
    ride_id = _ramp(uid, 2)
    won = _land_before_write(monkeypatch, uid, lambda: client.post(
        "/ftp-suggestion",
        data={"suggestion_id": row["suggestion_id"], "decision": "use"}))
    lost = _accept(client, ride_id)
    assert won["state"]["training_ftp"] == 247
    assert db.pending_ftp_suggestion(uid) is None
    _assert_refused(lost, uid, won["state"], current_ftp=247)


def test_ramp_accept_loses_race_to_another_ramp(client, monkeypatch):
    uid = client.uid
    ride_id, other = _ramp(uid, 2), _ramp(uid, 1, ftp=260)
    replies = []
    won = _land_before_write(
        monkeypatch, uid, lambda: replies.append(_accept(client, other)))
    lost = _accept(client, ride_id)
    assert replies[0].status_code == 200
    _assert_refused(lost, uid, won["state"],
                    current_ftp=replies[0].json()["ftp"])


def test_ramp_accept_loses_race_to_a_weekly_check(client, monkeypatch):
    """A check changes no FTP, but the request was decided before it: asked
    again rather than retried."""
    uid = client.uid
    db.set_rider_ftp(uid, 240, date_iso=_day(-30),
                     when=dt.datetime.fromisoformat(_day(-30)))
    ride_id = _ramp(uid, 2)
    won = _land_before_write(monkeypatch, uid, lambda: _pending_check(uid))
    lost = _accept(client, ride_id)
    _assert_refused(lost, uid, won["state"], current_ftp=240)
    assert _confirm(client, ride_id, lost).status_code == 200


def test_ramp_version_is_read_before_the_state_it_guards(client, monkeypatch):
    """An FTP landing after the route has looked, but well before it writes."""
    uid = client.uid
    ride_id = _ramp(uid, 2)
    real = importer.training_ftp
    winner = _second_connection_manual(uid, 280)
    landed = []

    def looked(user_id, **kwargs):
        value = real(user_id, **kwargs)
        if not landed:
            landed.append(value)
            winner()
        return value
    monkeypatch.setattr(importer, "training_ftp", looked)
    lost = _accept(client, ride_id)
    assert landed == [None]
    assert lost.status_code == 409, lost.text
    assert lost.json()["current_ftp"] == 280
    assert importer.training_ftp(uid) == db.get_user_settings(uid)["ftp"] == 280


def test_confirmed_ramp_rejects_changed_ftp_version(client):
    uid = client.uid
    ride_id = _ramp(uid, 2)
    client.post("/profile/ftp", data={"ftp": "245"})
    refused = _accept(client, ride_id)
    assert refused.json()["current_ftp"] == 245
    client.post("/profile/ftp", data={
        "ftp": "280", "ftp_original": "245",
        "ftp_version": str(db.latest_ftp_check_id(uid) or 0)})
    before = _snapshot(uid)
    stale = _confirm(client, ride_id, refused)
    body = _assert_refused(stale, uid, before, current_ftp=280)
    assert body["ftp_version"] != refused.json()["ftp_version"]


def test_stale_ramp_confirmation_requires_second_confirmation(
        client, monkeypatch):
    """The FTP moves after the confirmation was checked: still no retry."""
    uid = client.uid
    ride_id = _ramp(uid, 2)
    client.post("/profile/ftp", data={"ftp": "245"})
    first = _accept(client, ride_id)
    won = _land_before_write(monkeypatch, uid, _second_connection_manual(uid, 280))
    second = _confirm(client, ride_id, first)
    _assert_refused(second, uid, won["state"], current_ftp=280)
    # Repeating the old answer stays refused; the new one is accepted.
    _assert_refused(_confirm(client, ride_id, first), uid, won["state"],
                    current_ftp=280)
    done = _confirm(client, ride_id, second)
    assert done.status_code == 200
    assert done.json()["cleared_override"] == 280
    assert importer.training_ftp(uid) == RAMP_FTP


@pytest.mark.parametrize("failing", sorted(_FAILING_TRIGGERS))
def test_ramp_writer_failure_preserves_override_and_history(client, failing):
    uid = client.uid
    # Not through set_rider_ftp: the confirm prompt must still be unanswered
    # for its trigger to fire.
    db.add_ftp_entry(uid, _day(-30), 240, "manual")
    db.set_user_ftp_override(uid, 240.0)
    assert ftp_check.confirm_prompt(uid) is None
    ride_id = _ramp(uid, 2)
    before = _snapshot(uid)
    _sql(_FAILING_TRIGGERS[failing])
    try:
        with pytest.raises(sqlite3.IntegrityError, match="boom"):
            _accept(client, ride_id)
    finally:
        _sql("DROP TRIGGER boom")
    assert _snapshot(uid) == before
    assert before["override"] == before["training_ftp"] == 240


@pytest.mark.parametrize("confirmed", [False, True])
def test_successful_ramp_response_matches_effective_training_ftp(
        client, confirmed):
    uid = client.uid
    ride_id = _ramp(uid, 2)
    if confirmed:
        client.post("/profile/ftp", data={"ftp": "280"})
        reply = _confirm(client, ride_id, _accept(client, ride_id))
    else:
        reply = _accept(client, ride_id)
    assert reply.status_code == 200
    body = reply.json()
    assert body["ftp"] == body["effective_ftp"] == importer.training_ftp(uid)
    assert db.latest_ftp(uid) == {
        "date": body["date"], "ftp_watts": body["ftp"], "source": "ramp_test"}
    reset = db.latest_ftp_check(uid, kind="reset")
    assert reset["source"] == "ramp_test"
    assert reset["current_ftp"] == body["ftp"]


# ================================================== the ride page's dialog
# Last in the file: playwright's sync API leaves a running event loop in this
# thread for as long as the module-scoped browser is open.
if dom is None:
    @pytest.mark.skip(reason="playwright is not installed")
    def test_ramp_dialog_handles_repeated_409_responses():
        pass
else:
    def _conflict(watts, version, set_since=True):
        return {"status": 409, "body": {
            "error": "x", "needs_confirmation": True, "set_since": set_since,
            "ride_date": "2026-07-01",
            "current_ftp": watts, "current_date": "2026-08-29",
            "current_set_at": "2026-08-29T12:00:00", "ftp_version": version}}

    def _offer(page, activity_id):
        page.evaluate(
            """(id) => window.__rampSocket.__deliver({
                status: 'finished', elapsed: 120, power: 0, target_watts: 0,
                cadence: null, hr: null, progress: 1, segment_index: 0,
                segment_count: 1,
                ramp_test: {offer: true, ftp: 211.5, activity_id: id,
                            completed_ramp: true, disagreement: false,
                            message: 'Ramp test complete.'}
            })""", activity_id)

    def _start_ride(page):
        """Keep the old socket's handler: a new one replaces __rampSocket."""
        page.evaluate("() => { window.__rampSocket = null; }")
        page.click("#simBtn")
        page.wait_for_function(
            "() => window.__rampSocket && window.__rampSocket.onmessage")

    @pytest.mark.browser
    def test_ramp_dialog_handles_repeated_409_responses(
            page, live_server, console_errors):  # noqa: F811
        dom._finish_ramp(page, live_server, [
            _conflict(280, 7), _conflict(265, 9), _conflict(250, 11),
            _conflict(250, 11),
            {"status": 200, "body": {"ftp": 211.5, "date": "2026-08-29",
                                     "ride_date": "2026-07-01"}},
        ])
        status = page.locator("#rampTestStatus")
        accept = page.locator("#rampTestAcceptBtn")
        asked = ("This test is from 2026-07-01; your FTP was set to {} W since. "
                 "Use the older result anyway?")

        accept.click()
        status.filter(has_text="280 W").wait_for()
        assert status.inner_text() == asked.format(280)
        # The confirmation is refused because the FTP moved: ask about the new
        # one, and confirm that one.
        accept.click()
        status.filter(has_text="265 W").wait_for()
        assert status.inner_text() == (
            "Not saved: your FTP record changed. " + asked.format(265))
        assert accept.inner_text() == "Use the older result"
        assert accept.is_enabled()
        assert page.locator("#rampTestNotice").is_hidden()
        accept.click()
        status.filter(has_text="250 W").wait_for()

        # Cancelling forgets the confirmation: the next result starts over.
        page.click("#rampTestDismissBtn")
        page.wait_for_selector("#rampTestDialog:not([open])", state="attached")
        page.wait_for_selector("#simBtn:enabled")
        if page.locator("#rideDoneDialog[open]").count():
            page.evaluate("() => document.getElementById('rideDoneDialog').close()")
        _start_ride(page)
        _offer(page, 42)
        page.wait_for_selector("#rampTestDialog[open]")
        assert accept.inner_text() == "Use this FTP"
        accept.click()
        status.filter(has_text="250 W").wait_for()
        assert status.inner_text() == asked.format(250)
        accept.click()
        page.wait_for_selector("#rampTestDialog:not([open])", state="attached")
        assert page.evaluate("window.__rampAcceptRequests") == [
            {"activity_id": 42},
            {"activity_id": 42, "confirm_older": True, "ftp_version": 7},
            {"activity_id": 42, "confirm_older": True, "ftp_version": 9},
            {"activity_id": 42},
            {"activity_id": 42, "confirm_older": True, "ftp_version": 11},
        ]
        assert page.locator("#rampTestNotice").inner_text().startswith(
            "FTP set to 212 W on 2026-08-29.")
        dom._assert_clean(console_errors, "/ride repeated ramp 409s")

    @pytest.mark.browser
    @pytest.mark.parametrize("watts, ftp", [(280, "Your FTP is 280 W. "), (None, "")])
    def test_ramp_dialog_does_not_claim_an_ftp_was_set_since(
            page, live_server, console_errors, watts, ftp):  # noqa: F811
        """A weekly check landing mid-request moves the record, not the FTP."""
        dom._finish_ramp(page, live_server, [
            _conflict(watts, 7, set_since=False),
            {"status": 200, "body": {"ftp": 211.5, "date": "2026-08-29",
                                     "ride_date": "2026-08-29"}},
        ])
        status = page.locator("#rampTestStatus")
        accept = page.locator("#rampTestAcceptBtn")
        accept.click()
        status.filter(has_text="record changed").wait_for()
        assert status.inner_text() == (
            f"Not saved: your FTP record changed. {ftp}Use this result?")
        assert accept.inner_text() == "Use this FTP"
        accept.click()
        page.wait_for_selector("#rampTestDialog:not([open])", state="attached")
        assert page.evaluate("window.__rampAcceptRequests") == [
            {"activity_id": 42},
            {"activity_id": 42, "confirm_older": True, "ftp_version": 7},
        ]
        dom._assert_clean(console_errors, "/ride ramp 409 without a newer FTP")

    @pytest.mark.browser
    def test_ramp_dialog_ignores_a_409_that_outlives_it(
            page, live_server, console_errors):  # noqa: F811
        """Cancelled while saving: the late answer must not turn the next
        result's first click into a confirmation."""
        dom._finish_ramp(page, live_server, [])
        page.evaluate(
            """(reply) => {
                const requests = window.__rampAcceptRequests;
                const inner = window.fetch;
                window.fetch = (input, init) => {
                    if (input !== '/api/ftp/ramp-test/accept')
                        return inner(input, init);
                    requests.push(JSON.parse(init.body));
                    return new Promise((resolve) => {
                        window.__releaseRamp = () => resolve(new Response(
                            JSON.stringify(reply.body), {status: reply.status}));
                    });
                };
            }""", _conflict(280, 7))
        accept = page.locator("#rampTestAcceptBtn")
        accept.click()
        page.click("#rampTestDismissBtn")
        page.wait_for_selector("#rampTestDialog:not([open])", state="attached")
        if page.locator("#rideDoneDialog[open]").count():
            page.evaluate("() => document.getElementById('rideDoneDialog').close()")
        page.wait_for_selector("#simBtn:enabled")
        _start_ride(page)
        _offer(page, 43)
        page.wait_for_selector("#rampTestDialog[open]")
        page.evaluate("() => window.__releaseRamp()")
        # A macrotask later, everything awaiting that reply has run.
        page.evaluate("() => new Promise((r) => setTimeout(r, 0))")
        assert accept.inner_text() == "Use this FTP"
        assert page.locator("#rampTestStatus").is_hidden()
        accept.click()
        assert page.evaluate("window.__rampAcceptRequests") == [
            {"activity_id": 42}, {"activity_id": 43}]
        dom._assert_clean(console_errors, "/ride late ramp 409")
