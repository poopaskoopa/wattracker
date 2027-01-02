"""#540 R13.7, on Profile: a stale FTP form must not revert a newer FTP.

The Profile page pre-fills FTP like Settings does, and Save sends it back. A
tab left open while FTP changed elsewhere (typed, a weekly suggestion, a ramp
test) used to restore the old number. The form now carries the value and the
FTP state it was rendered from, under the rules Settings already follows.

``_form`` reads the fields out of the page the server actually rendered, so
these submit what a browser with JavaScript off would.
"""
from html.parser import HTMLParser

import pytest

pytest.importorskip("httpx")

from wattracker import db, ftp_check  # noqa: E402
from wattracker.ingest import importer  # noqa: E402

from test_ftp_revision10 import _day, _history, _ramp, client  # noqa: E402,F401
from test_ftp_revision13_settings import (  # noqa: E402,F401
    _state, _weekly_check, live)

NEWER_KEPT = "the newer one was kept"
SAVED = "Training FTP setting saved."


# ---------------------------------------------------------------- helpers
class _FtpForm(HTMLParser):
    """The successful controls of the FTP form, as a browser sends them."""

    def __init__(self):
        super().__init__()
        self.fields = {}
        self._inside = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self._inside = a.get("action") == "/profile/ftp"
        elif self._inside and tag == "input" and a.get("name"):
            if a.get("type") == "checkbox" and "checked" not in a:
                return
            self.fields[a["name"]] = a.get("value", "")

    def handle_endtag(self, tag):
        if tag == "form":
            self._inside = False


def _form(html):
    parser = _FtpForm()
    parser.feed(html)
    assert set(parser.fields) == {"ftp", "ftp_original", "ftp_version"}
    return parser.fields


def _open(client):
    return _form(client.get("/profile").text)


def _save(client, form, **changes):
    """Submit, following the redirect a save answers with."""
    response = client.post("/profile/ftp", data={**form, **changes})
    assert response.status_code == 200
    return response.text


def _set(client, watts):
    """The rider sets FTP in another, current tab."""
    _save(client, _open(client), ftp=str(watts))
    assert importer.training_ftp(client.uid) == watts


# ------------------------------------------------------- the behaviour table
@pytest.mark.parametrize("original,submitted,current,stored,conflict", [
    (250, "250", 250, 250, False),
    (250, "250", 265, 265, False),
    (250, "255", 250, 255, False),
    (250, "255", 265, 265, True),
    (None, "", 265, 265, False),
    (None, "250", None, 250, False),
    (250, "250.0", 265, 265, False),
])
def test_profile_ftp_behaviour_table(client, original, submitted, current,
                                     stored, conflict):
    uid = client.uid
    if original is not None:
        _set(client, original)
    form = _open(client)
    assert form["ftp"] == form["ftp_original"] == (
        "" if original is None else str(original))
    if current != original:
        _set(client, current)
    before = _state(uid)

    text = _save(client, form, ftp=submitted)

    assert importer.training_ftp(uid) == stored
    if stored == current:
        assert _state(uid) == before
    else:
        assert _history(uid)[-1] == (_day(), float(stored), "manual")
        assert db.latest_ftp_check(uid, kind="reset")["source"] == "manual"
        assert SAVED in text
    assert ("FTP not saved" in text) is conflict


# ---------------------------------------------- stale against each FTP change
def _change(client, kind):
    """Another tab's FTP change, ready to run; returns the state it leaves."""
    uid = client.uid
    if kind == "weekly":
        suggestion = _weekly_check(uid, 250, 257, "up")["suggestion_id"]
    elif kind == "ramp":
        ride_id = _ramp(uid, 0)

    def run():
        if kind == "weekly":
            client.post("/ftp-suggestion", data={
                "suggestion_id": suggestion, "decision": "use",
                "next_path": "/profile"})
        elif kind == "ramp":
            asked = client.post("/api/ftp/ramp-test/accept",
                                json={"activity_id": ride_id})
            assert asked.status_code == 409
            assert client.post("/api/ftp/ramp-test/accept", json={
                "activity_id": ride_id, "confirm_older": True,
                "ftp_version": asked.json()["ftp_version"],
            }).status_code == 200
        else:
            _set(client, 265)
        return _state(uid)
    return run


_CHANGES = [("manual", 265, 265), ("weekly", 257, 257), ("ramp", 172.5, None)]


@pytest.mark.parametrize("kind,watts,override", _CHANGES)
def test_a_stale_untouched_save_keeps_the_newer_ftp(client, kind, watts,
                                                    override):
    uid = client.uid
    _set(client, 250)
    change = _change(client, kind)
    tab_a = _open(client)
    before = change()
    assert (before["training_ftp"], before["override"]) == (watts, override)

    text = _save(client, tab_a)

    assert _state(uid) == before
    assert NEWER_KEPT in text and SAVED not in text
    assert f"Training FTP: {watts:.1f} W" in text


@pytest.mark.parametrize("kind,watts,override", _CHANGES)
def test_a_stale_edit_is_refused_and_applies_when_entered_again(
        client, kind, watts, override):
    uid = client.uid
    _set(client, 250)
    change = _change(client, kind)
    tab_a = _open(client)
    before = change()

    text = _save(client, tab_a, ftp="255")

    assert _state(uid) == before
    assert "FTP not saved" in text and SAVED not in text
    assert f"now {watts:g} W" in text and "255 W" in text
    assert f"Training FTP: {watts:.1f} W" in text
    again = _form(text)
    assert again["ftp"] == again["ftp_original"] == (
        "" if override is None else f"{override:g}")
    assert again["ftp_version"] == str(before["latest_check_id"])
    assert SAVED in _save(client, again, ftp="255")
    assert importer.training_ftp(uid) == 255


def test_typing_the_current_ftp_into_a_stale_form_is_not_a_conflict(client):
    uid = client.uid
    _set(client, 250)
    tab_a = _open(client)
    _set(client, 265)
    before = _state(uid)
    assert SAVED in _save(client, tab_a, ftp="265")
    assert _state(uid) == before


def test_a_weekly_check_since_the_page_opened_asks_again(client):
    uid = client.uid
    _set(client, 250)
    form = _open(client)
    _weekly_check(uid, 250, 250, "unchanged")
    text = _save(client, form, ftp="255")
    assert "re-checked" in text and "now 250 W" in text
    assert importer.training_ftp(uid) == 250


def test_first_ftp_from_a_stale_blank_form_does_not_replace_a_new_one(client):
    """The "no FTP state yet" version is a version too."""
    uid = client.uid
    blank = _open(client)
    assert blank == {"ftp": "", "ftp_original": "", "ftp_version": "0"}
    _set(client, 265)
    before = _state(uid)
    assert "now 265 W" in _save(client, blank, ftp="250")
    assert _state(uid) == before


# ------------------------------------------------------------ mid-request
@pytest.mark.parametrize("versioned", [True, False])
def test_an_ftp_landing_just_before_the_write_wins(client, monkeypatch,
                                                   versioned):
    """The write is a compare-and-set, so a change committed after every read
    in the route still wins - also over a form that carries no version."""
    uid = client.uid
    if versioned:
        _set(client, 250)
        form = _open(client)
        expected = int(form["ftp_version"])
    else:
        form, expected = {}, None               # setting a first FTP
    real, seen, after_race = db.set_rider_ftp, [], []

    def racing(user_id, watts, **kwargs):
        seen.append(kwargs.get("expected_latest_check_id", "not passed"))
        real(uid, 265, date_iso=_day())
        after_race.append(_state(uid))
        return real(user_id, watts, **kwargs)
    monkeypatch.setattr(db, "set_rider_ftp", racing)

    text = _save(client, form, ftp="255")

    assert seen == [expected]
    assert _state(uid) == after_race[0]
    assert importer.training_ftp(uid) == 265
    assert "now 265 W" in text


def test_an_ftp_landing_while_the_page_renders_leaves_the_form_stale(
        client, monkeypatch):
    """The version is read before the FTP it describes: a page caught by a
    change shows the newer FTP with an older version, never the reverse."""
    uid = client.uid
    _set(client, 250)
    real, landed = db.get_user_settings, []

    def racing(*args, **kwargs):
        # Only once the page has read its version, so not auth or middleware.
        if version_read and not landed:
            landed.append(None)
            db.set_rider_ftp(uid, 265, date_iso=_day())
        return real(*args, **kwargs)
    real_id, version_read = db.latest_ftp_check_id, []

    def latest(*args, **kwargs):
        version_read.append(real_id(*args, **kwargs))
        return version_read[-1]
    # A context, not monkeypatch.undo(): that would also undo the suite's
    # isolation and point the rest of this test at the real database.
    with monkeypatch.context() as patch:
        patch.setattr(db, "get_user_settings", racing)
        patch.setattr(db, "latest_ftp_check_id", latest)
        form = _open(client)

    assert landed and form["ftp"] == "265"
    assert int(form["ftp_version"]) < db.latest_ftp_check_id(uid)
    assert "now 265 W" in _save(client, form, ftp="255")


# ------------------------------------------------------------ unchanged saves
@pytest.mark.parametrize("submitted", ["219.4", "219.40", " 219.4 ", "2.194e2"])
def test_an_unchanged_save_leaves_the_weekly_clock_and_history(client,
                                                               submitted):
    uid = client.uid
    _set(client, 219.4)
    _weekly_check(uid, 219.4, 225.0, "up")       # a suggestion to retire, too
    form = _open(client)
    assert form["ftp"] == form["ftp_original"] == "219.4"
    before = _state(uid)
    assert SAVED in _save(client, form, ftp=submitted)
    assert _state(uid) == before


def test_an_untouched_low_ftp_is_not_challenged_again(client):
    uid = client.uid
    _save(client, _open(client), ftp="40", confirm_low_ftp="on")
    before = _state(uid)
    assert before["training_ftp"] == 40
    text = _save(client, _open(client))
    assert SAVED in text and "confirm_low_ftp" not in text
    assert _state(uid) == before


def test_blank_ftp_is_still_refused_and_clears_nothing(client):
    uid = client.uid
    _set(client, 250)
    before = _state(uid)
    assert "from 20 to 700" in _save(client, _open(client), ftp="")
    assert _state(uid) == before


# ------------------------------------------------ rejected input, re-rendered
@pytest.mark.parametrize("typed", ["40", "2001"])
def test_rejected_ftp_keeps_the_original_value_and_version(client, typed):
    """Handing the rejected form the current version would let its next save
    overwrite an FTP set meanwhile."""
    uid = client.uid
    _set(client, 250)
    tab_a = _open(client)
    _set(client, 265)
    before = _state(uid)

    rejected = _save(client, tab_a, ftp=typed)
    form = _form(rejected)
    assert ("confirm_low_ftp" in rejected) is (typed == "40")
    assert form == {**tab_a, "ftp": typed}
    assert form["ftp_original"] == "250"
    assert _state(uid) == before

    corrected = {"confirm_low_ftp": "on"} if typed == "40" else {"ftp": "201"}
    assert "now 265 W" in _save(client, form, **corrected)
    assert _state(uid) == before


def test_low_ftp_confirmation_still_works_from_the_rendered_form(client):
    uid = client.uid
    _set(client, 250)
    form = _form(_save(client, _open(client), ftp="40"))
    assert importer.training_ftp(uid) == 250
    assert SAVED in _save(client, form, confirm_low_ftp="on")
    assert importer.training_ftp(uid) == 40


# --------------------------------------------- a form without the new fields
@pytest.mark.parametrize("extra", [
    {}, {"ftp_original": "250"}, {"ftp_version": "junk", "ftp_original": "250"},
])
def test_a_form_without_a_version_cannot_replace_the_riders_ftp(client, extra):
    uid = client.uid
    _set(client, 265)
    before = _state(uid)
    text = _save(client, {"ftp": "250", **extra})
    assert _state(uid) == before
    assert "now 265 W" in text
    # The page it gets back does carry them, so entering it again works.
    _save(client, _form(text), ftp="250")
    assert importer.training_ftp(uid) == 250


def test_a_form_without_a_version_can_repeat_the_riders_ftp(client):
    uid = client.uid
    _set(client, 265)
    before = _state(uid)
    assert SAVED in _save(client, {"ftp": "265"})
    assert _state(uid) == before


def test_a_form_without_a_version_can_set_a_first_ftp(client):
    assert SAVED in _save(client, {"ftp": "250"})
    assert importer.training_ftp(client.uid) == 250


@pytest.mark.parametrize("versioned", [True, False])
def test_typing_a_legacy_estimate_still_confirms_it(client, versioned):
    uid = client.uid
    db.add_ftp_entry(uid, _day(-5), 232, "estimated")
    form = _open(client)
    assert form["ftp"] == form["ftp_original"] == ""   # never pre-filled
    assert SAVED in _save(client, form if versioned else {}, ftp="232")
    assert db.get_user_settings(uid)["ftp"] == 232
    assert ftp_check.confirm_prompt(uid) is None


# --------------------------------------------------------- two real tabs
@pytest.mark.browser
@pytest.mark.parametrize("javascript", [True, False], ids=["js", "no-js"])
def test_two_tabs_a_stale_profile_save_keeps_the_newer_ftp(client, live,
                                                           javascript):
    playwright_api = pytest.importorskip("playwright.sync_api")
    uid = client.uid
    _set(client, 250)
    with playwright_api.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - any launch failure = skip
            pytest.skip(f"chromium unavailable for playwright: {exc}")
        context = browser.new_context(java_script_enabled=javascript)
        context.add_cookies([{
            "name": "wattracker_session",
            "value": client.cookies["wattracker_session"], "url": live}])
        tab_a, tab_b = context.new_page(), context.new_page()

        def save(tab, message):
            with tab.expect_response(
                    lambda r: r.request.method == "POST"
                    and r.url.endswith("/profile/ftp")):
                tab.locator("form.ftp-form button").click()
            tab.locator("p.ok, p.alert", has_text=message).wait_for()

        ftp_field = "#manual-ftp"
        tab_a.goto(f"{live}/profile")
        tab_b.goto(f"{live}/profile")
        assert tab_a.input_value(ftp_field) == "250"

        tab_b.fill(ftp_field, "265")
        save(tab_b, SAVED)
        before = _state(uid)
        assert before["training_ftp"] == 265

        # Tab A presses Save without touching its 250: 265 W stays.
        assert tab_a.input_value(ftp_field) == "250"
        save(tab_a, NEWER_KEPT)
        assert _state(uid) == before
        assert tab_a.input_value(ftp_field) == "265"

        # Tab B is current and moves on; tab A, stale again, edits FTP.
        tab_b.fill(ftp_field, "270")
        save(tab_b, SAVED)
        before = _state(uid)
        assert before["training_ftp"] == 270
        tab_a.fill(ftp_field, "255")
        save(tab_a, "now 270 W")
        assert _state(uid) == before
        assert tab_a.input_value(ftp_field) == "270"

        # Entering it again, on the page showing 270 W, applies it.
        tab_a.fill(ftp_field, "255")
        save(tab_a, SAVED)
        assert importer.training_ftp(uid) == 255
        browser.close()
