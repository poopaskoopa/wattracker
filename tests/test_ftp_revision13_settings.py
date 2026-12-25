"""#540 R13.7: a stale Settings form must not revert a newer FTP.

The Settings form pre-fills FTP. The server used to compare what came back
with the FTP stored NOW, so a tab left open while FTP changed elsewhere looked
like the rider typing the old number: saving a time zone restored 250 W over
265 W. The form now carries the value and the FTP state it was rendered from.

``_form`` reads the fields out of the page the server actually rendered, so
these submit what a browser with JavaScript off would.
"""
import socket
import sqlite3
import threading
import time
from html.parser import HTMLParser

import pytest

pytest.importorskip("httpx")

from wattracker import config, db, ftp_check  # noqa: E402
from wattracker.ingest import importer  # noqa: E402
from wattracker.server import create_app  # noqa: E402

from test_ftp_revision10 import _day, _history, _ramp, client  # noqa: E402,F401


# ---------------------------------------------------------------- helpers
class _SettingsForm(HTMLParser):
    """The successful controls of ``#settings-form``, as a browser sends them."""

    def __init__(self):
        super().__init__()
        self.fields = {}
        self._inside = False
        self._select = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self._inside = a.get("id") == "settings-form"
        elif not self._inside:
            return
        elif tag == "input" and a.get("name"):
            if a.get("type") in ("checkbox", "radio") and "checked" not in a:
                return
            self.fields[a["name"]] = a.get("value", "")
        elif tag == "select":
            self._select = a.get("name")
        elif tag == "option" and self._select:
            if "selected" in a or self._select not in self.fields:
                self.fields[self._select] = a.get("value", "")

    def handle_endtag(self, tag):
        if tag == "form":
            self._inside = False
        elif tag == "select":
            self._select = None


def _form(html):
    parser = _SettingsForm()
    parser.feed(html)
    assert {"ftp", "ftp_original", "ftp_version", "timezone"} <= set(parser.fields)
    return parser.fields


def _open(client):
    return _form(client.get("/settings").text)


def _save(client, form, **changes):
    response = client.post("/settings", data={**form, **changes})
    assert response.status_code == 200
    return response.text


def _state(uid):
    """Everything a refused or untouched FTP must leave exactly as it was."""
    conn = sqlite3.connect(config.db_path())
    try:
        suggestions = conn.execute(
            "SELECT id, status, resolved FROM ftp_suggestions WHERE user_id=? "
            "ORDER BY id", (uid,)).fetchall()
    finally:
        conn.close()
    return {
        "training_ftp": importer.training_ftp(uid),
        "override": db.get_user_settings(uid).get("ftp"),
        "history": _history(uid),
        "latest_check_id": db.latest_ftp_check_id(uid),
        "latest_reset": db.latest_ftp_check(uid, kind="reset"),
        "suggestions": suggestions,
        "confirm_answered": db.ftp_confirm_answered(uid),
        "next_check": ftp_check.next_check_at(uid),
    }


def _set(client, watts):
    client.post("/profile/ftp", data={
        "ftp": str(watts),
        "ftp_original": str(db.get_user_settings(client.uid).get("ftp") or ""),
        "ftp_version": str(db.latest_ftp_check_id(client.uid) or 0)})
    assert importer.training_ftp(client.uid) == watts


def _weekly_check(uid, current, proposed, direction):
    return db.record_ftp_check(
        uid, expected_latest_id=db.latest_ftp_check_id(uid),
        current_ftp=current, estimate_ftp=proposed, proposed_ftp=proposed,
        direction=direction, confidence=0.7, low_confidence=False,
        reasons=[], signals=[])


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
def test_settings_ftp_behaviour_table(client, original, submitted, current,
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
    assert ("FTP not saved" in text) is conflict


# ---------------------------------------------------- stale, field untouched
def test_stale_settings_unchanged_ftp_preserves_manual_update(client):
    """The review's repro: tab A shows 250, tab B sets 265, tab A changes the
    time zone only."""
    uid = client.uid
    _set(client, 250)
    tab_a = _open(client)
    _save(client, _open(client), ftp="265")
    before = _state(uid)
    assert before["training_ftp"] == 265

    text = _save(client, tab_a, timezone="Europe/Paris")

    assert db.get_user_settings(uid)["timezone"] == "Europe/Paris"
    assert _state(uid) == before
    assert "FTP not saved" not in text
    assert _form(text)["ftp"] == "265"


def test_stale_settings_unchanged_ftp_preserves_weekly_accept(client):
    uid = client.uid
    _set(client, 240)
    row = _weekly_check(uid, 240, 247, "up")
    tab_a = _open(client)
    client.post("/ftp-suggestion", data={
        "suggestion_id": row["suggestion_id"], "decision": "use"})
    before = _state(uid)
    assert before["training_ftp"] == 247
    assert before["suggestions"][-1][1] == "accepted"

    text = _save(client, tab_a, timezone="Europe/Paris")
    assert "FTP not saved" not in text

    assert _state(uid) == before


def test_stale_settings_unchanged_ftp_preserves_ramp_accept(client):
    uid = client.uid
    _set(client, 250)
    ride_id = _ramp(uid, 0)
    tab_a = _open(client)
    reply = client.post("/api/ftp/ramp-test/accept",
                        json={"activity_id": ride_id, "confirm_older": True})
    if reply.status_code == 409:
        # A confirmation bound to the displayed FTP state (R13.6).
        reply = client.post("/api/ftp/ramp-test/accept", json={
            "activity_id": ride_id, "confirm_older": True,
            "ftp_version": reply.json()["ftp_version"]})
    assert reply.status_code == 200
    before = _state(uid)
    assert before["override"] is None
    assert db.latest_ftp(uid)["source"] == "ramp_test"

    text = _save(client, tab_a, timezone="Europe/Paris")
    assert "FTP not saved" not in text

    assert _state(uid) == before
    assert db.latest_ftp(uid)["source"] == "ramp_test"


def test_unchanged_settings_does_not_reset_weekly_clock(client):
    uid = client.uid
    _set(client, 250)
    _weekly_check(uid, 250, 250, "unchanged")
    before = _state(uid)
    _save(client, _open(client), timezone="Europe/Paris")
    assert _state(uid) == before


def test_settings_blank_ftp_never_clears_training_ftp(client):
    uid = client.uid
    _set(client, 250)
    form = _open(client)
    before = _state(uid)
    _save(client, form, ftp="")               # cleared, current form
    assert _state(uid) == before
    _set(client, 265)
    before = _state(uid)
    _save(client, form, ftp="")               # cleared, stale form
    assert _state(uid) == before


@pytest.mark.parametrize("submitted", ["219.4", "219.40", " 219.4 ", "2.194e2"])
def test_equivalent_fractional_ftp_is_not_an_edit(client, submitted):
    uid = client.uid
    _set(client, 219.4)
    form = _open(client)
    assert form["ftp"] == form["ftp_original"] == "219.4"
    before = _state(uid)
    _save(client, form, ftp=submitted)
    assert _state(uid) == before
    _set(client, 231.5)
    before = _state(uid)
    assert "FTP not saved" not in _save(client, form, ftp=submitted)
    assert _state(uid) == before


def test_a_fractional_edit_is_saved_as_typed(client):
    _set(client, 219.4)
    _save(client, _open(client), ftp="219.6")
    assert importer.training_ftp(client.uid) == pytest.approx(219.6)


def test_an_untouched_low_ftp_is_not_challenged_again(client):
    """A confirmed 40 W pre-fills the field; saving something else is not the
    rider entering 40 W again."""
    uid = client.uid
    client.post("/profile/ftp", data={"ftp": "40", "confirm_low_ftp": "on"})
    before = _state(uid)
    assert before["training_ftp"] == 40
    text = _save(client, _open(client), timezone="Europe/Paris")
    assert "FTP not saved" not in text and "confirm_low_ftp" not in text
    assert _state(uid) == before


# ------------------------------------------------------ stale, field edited
def test_stale_settings_intentional_ftp_edit_reports_conflict(client):
    uid = client.uid
    _set(client, 250)
    tab_a = _open(client)
    _set(client, 265)
    before = _state(uid)

    text = _save(client, tab_a, ftp="255")

    assert _state(uid) == before
    assert "FTP not saved" in text
    assert "now 265 W" in text and "255 W" in text
    # The page now stands on the current FTP, so saving it again as it is
    # changes nothing; entering 255 again is what applies it.
    again = _form(text)
    assert again["ftp"] == again["ftp_original"] == "265"
    _save(client, again, timezone="Europe/Paris")
    assert _state(uid) == before
    assert "FTP not saved" not in _save(client, again, ftp="255")
    assert importer.training_ftp(uid) == 255


def test_stale_settings_still_saves_unrelated_fields(client):
    uid = client.uid
    _set(client, 250)
    tab_a = _open(client)
    _set(client, 265)
    text = _save(client, tab_a, ftp="255", timezone="Europe/Paris",
                 zwift_id="424242", weight_kg="71.5",
                 history_start_date=_day(-30))
    assert "FTP not saved" in text
    assert importer.training_ftp(uid) == 265
    settings = db.get_user_settings(uid)
    assert settings["timezone"] == "Europe/Paris"
    assert settings["zwift_id"] == "424242"
    assert settings["weight_kg"] == 71.5
    assert settings["history_start_date"] == _day(-30)


def test_typing_the_current_ftp_into_a_stale_form_is_not_a_conflict(client):
    uid = client.uid
    _set(client, 250)
    tab_a = _open(client)
    _set(client, 265)
    before = _state(uid)
    assert "FTP not saved" not in _save(client, tab_a, ftp="265")
    assert _state(uid) == before


def test_settings_ftp_write_uses_expected_version(client, monkeypatch):
    """The write is a compare-and-set against the version the FORM carried,
    so a change committed after every read in the route still wins."""
    uid = client.uid
    _set(client, 250)
    form = _open(client)
    assert form["ftp_version"] == str(db.latest_ftp_check_id(uid))
    real, seen, after_race = db.set_rider_ftp, [], []

    def racing(user_id, watts, **kwargs):
        seen.append(kwargs.get("expected_latest_check_id", "not passed"))
        real(uid, 265, date_iso=_day())
        after_race.append(_state(uid))
        return real(user_id, watts, **kwargs)
    monkeypatch.setattr(db, "set_rider_ftp", racing)

    text = _save(client, form, ftp="255")

    assert seen == [int(form["ftp_version"])]
    assert _state(uid) == after_race[0]
    assert importer.training_ftp(uid) == 265
    assert "now 265 W" in text


def test_first_ftp_from_a_stale_blank_form_does_not_replace_a_new_one(client):
    """The "no FTP state yet" version is a version too."""
    uid = client.uid
    blank = _open(client)
    assert blank["ftp"] == "" and blank["ftp_version"] == "0"
    _set(client, 265)
    before = _state(uid)
    assert "now 265 W" in _save(client, blank, ftp="250")
    assert _state(uid) == before


def test_a_weekly_check_since_the_page_opened_asks_again(client):
    """A check moves the version without moving FTP. Refusing is conservative:
    the notice it raised is something the rider had not seen."""
    uid = client.uid
    _set(client, 250)
    form = _open(client)
    _weekly_check(uid, 250, 250, "unchanged")
    text = _save(client, form, ftp="255")
    assert "re-checked" in text and "now 250 W" in text
    assert importer.training_ftp(uid) == 250
    _save(client, _form(text), ftp="255")
    assert importer.training_ftp(uid) == 255


# ------------------------------------------- rejected input, re-rendered
def test_rejected_ftp_keeps_the_original_value_and_version(client):
    """The low-FTP challenge answers the form the rider started from. Handing
    it the current version would let the tick overwrite an FTP set meanwhile."""
    uid = client.uid
    _set(client, 250)
    tab_a = _open(client)
    _set(client, 265)
    before = _state(uid)

    challenged = _save(client, tab_a, ftp="40")
    form = _form(challenged)
    assert "confirm_low_ftp" in challenged
    assert form["ftp"] == "40"
    assert form["ftp_original"] == tab_a["ftp_original"] == "250"
    assert form["ftp_version"] == tab_a["ftp_version"]
    assert _state(uid) == before

    assert "now 265 W" in _save(client, form, confirm_low_ftp="on")
    assert _state(uid) == before


def test_low_ftp_confirmation_still_works_from_the_rendered_form(client):
    uid = client.uid
    _set(client, 250)
    form = _form(_save(client, _open(client), ftp="40"))
    assert importer.training_ftp(uid) == 250
    _save(client, form, confirm_low_ftp="on")
    assert importer.training_ftp(uid) == 40


def test_typing_a_legacy_estimate_into_the_form_still_confirms_it(client):
    uid = client.uid
    db.add_ftp_entry(uid, _day(-5), 232, "estimated")
    form = _open(client)
    assert form["ftp"] == form["ftp_original"] == ""   # never pre-filled
    _save(client, form, ftp="232")
    assert db.get_user_settings(uid)["ftp"] == 232
    assert ftp_check.confirm_prompt(uid) is None


# --------------------------------------------- a form without the new fields
@pytest.mark.parametrize("extra", [
    {}, {"ftp_original": "250"}, {"ftp_version": "junk", "ftp_original": "250"},
])
def test_a_form_without_a_version_cannot_replace_the_riders_ftp(client, extra):
    """A tab opened before the fields existed cannot say whether its FTP was
    typed or pre-filled, so it may not overwrite one the rider set."""
    uid = client.uid
    _set(client, 265)
    before = _state(uid)
    text = _save(client, {"ftp": "250", "timezone": "Europe/Paris", **extra})
    assert _state(uid) == before
    assert "now 265 W" in text
    assert db.get_user_settings(uid)["timezone"] == "Europe/Paris"
    # The page it gets back does carry them, so entering it again works.
    _save(client, _form(text), ftp="250")
    assert importer.training_ftp(uid) == 250


def test_a_form_without_a_version_can_set_a_first_ftp(client):
    _save(client, {"ftp": "250"})
    assert importer.training_ftp(client.uid) == 250


# ------------------------------------ another FTP landing inside a settings save
def _land_inside_save(monkeypatch, rival):
    """Commit ``rival()`` at the last moment ``save_user_settings`` lets it.

    That is just before its connection first takes the write lock, by BEGIN
    IMMEDIATE or by the first write statement. Whatever it read before then is
    out of date by the time it writes. Not tied to how it reads the row.
    """
    real_save, real_connect = db.save_user_settings, db.connect
    inside, landed = [], []

    class Racing:
        def __init__(self, conn):
            self._conn = conn

        def __getattr__(self, name):
            return getattr(self._conn, name)

        def execute(self, sql, *args):
            takes_lock = sql.split()[0].upper() in (
                "BEGIN", "INSERT", "UPDATE", "DELETE")
            if takes_lock and not landed:
                assert not self._conn.in_transaction
                landed.append(None)
                inside.clear()              # the rival's own connections are plain
                landed[0] = rival()
            return self._conn.execute(sql, *args)

    def connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        return Racing(conn) if inside else conn

    def save(*args, **kwargs):
        if not landed:
            inside.append(1)
        try:
            return real_save(*args, **kwargs)
        finally:
            inside.clear()
    monkeypatch.setattr(db, "connect", connect)
    monkeypatch.setattr(db, "save_user_settings", save)
    return landed


def _rival(client, kind):
    """An FTP change by another request, ready to commit; returns its state."""
    uid = client.uid
    suggestion = _weekly_check(uid, 250, 257, "up")["suggestion_id"]
    ride_id = _ramp(uid, 0)

    def commit():
        if kind == "weekly":
            client.post("/ftp-suggestion", data={
                "suggestion_id": suggestion, "decision": "use"})
        elif kind == "ramp":
            asked = client.post("/api/ftp/ramp-test/accept",
                                json={"activity_id": ride_id})
            assert asked.status_code == 409
            assert client.post("/api/ftp/ramp-test/accept", json={
                "activity_id": ride_id, "confirm_older": True,
                "ftp_version": asked.json()["ftp_version"],
            }).status_code == 200
        else:
            client.post("/profile/ftp", data={
                "ftp": "265", "ftp_original": "250",
                "ftp_version": str(db.latest_ftp_check_id(uid) or 0)})
        return _state(uid)
    return commit


_RIVALS = [("weekly", 257, 257), ("ramp", 172.5, None), ("profile", 265, 265)]


@pytest.mark.parametrize("kind,watts,override", _RIVALS)
def test_timezone_only_save_keeps_an_ftp_committed_during_it(
        client, monkeypatch, kind, watts, override):
    uid = client.uid
    _set(client, 250)
    rival = _rival(client, kind)
    form = _open(client)
    landed = _land_inside_save(monkeypatch, rival)

    text = _save(client, form, timezone="Europe/Paris")

    won = landed[0]
    assert (won["training_ftp"], won["override"]) == (watts, override)
    assert _state(uid) == won
    assert db.get_user_settings(uid)["timezone"] == "Europe/Paris"
    assert "FTP not saved" not in text


@pytest.mark.parametrize("kind,watts,override", _RIVALS)
def test_direct_settings_save_keeps_an_ftp_committed_during_it(
        client, monkeypatch, kind, watts, override):
    """The call races.py makes when it detects the rider's Zwift id."""
    uid = client.uid
    _set(client, 250)
    landed = _land_inside_save(monkeypatch, _rival(client, kind))

    merged = db.save_user_settings(uid, {"zwift_id": "4242"})

    assert landed[0]["training_ftp"] == watts
    assert _state(uid) == landed[0]
    assert merged == db.get_user_settings(uid)
    assert (merged["zwift_id"], merged["ftp"]) == ("4242", override)


def test_a_refused_value_writes_nothing_over_a_concurrent_ftp(
        client, monkeypatch):
    uid = client.uid
    _set(client, 250)
    landed = _land_inside_save(monkeypatch, _rival(client, "profile"))
    merged = db.save_user_settings(
        uid, {"ftp": "abc", "zwift_id": "../up", "timezone": "Not/AZone"})
    assert _state(uid) == landed[0]
    assert merged == db.get_user_settings(uid)
    assert merged["ftp"] == 265 and merged["zwift_id"] is None


def test_cutoff_change_is_judged_against_the_row_it_replaces(
        client, monkeypatch):
    """A cutoff set during the save and then cleared by it is a change: files
    cached as rejected under that cutoff must be scanned again."""
    uid = client.uid

    def rows():
        conn = sqlite3.connect(config.db_path())
        try:
            return conn.execute("SELECT count(*) FROM scanned_files "
                                "WHERE user_id=?", (uid,)).fetchone()[0]
        finally:
            conn.close()

    def rival():
        db.save_user_settings(uid, {"history_start_date": _day(-5)})
        db.record_scanned_file(uid, "old.fit", 1.0, 1)
        return rows()
    landed = _land_inside_save(monkeypatch, rival)
    merged = db.save_user_settings(uid, {"history_start_date": ""})
    assert landed == [1]
    assert merged["history_start_date"] is None
    assert db.get_user_settings(uid)["history_start_date"] is None
    assert rows() == 0


# --------------------------------------------------------- two real tabs
@pytest.fixture()
def live(client):
    """The same app and signed-in rider, served over a real socket."""
    import uvicorn

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(
        create_app(), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 20
    while not server.started:
        assert time.time() < deadline, "uvicorn did not start"
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.mark.browser
@pytest.mark.parametrize("javascript", [True, False], ids=["js", "no-js"])
def test_two_tabs_a_stale_settings_save_keeps_the_newer_ftp(client, live,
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

        def save(tab):
            with tab.expect_response(
                    lambda r: r.request.method == "POST"
                    and r.url.endswith("/settings")) as info:
                tab.locator("#settings-save").click()
            assert info.value.status == 200
            tab.locator("#settings-alerts .ok", has_text="Settings saved").wait_for()

        ftp_field = "#settings-form input[name=ftp]"
        tab_a.goto(f"{live}/settings")
        tab_b.goto(f"{live}/settings")
        assert tab_a.input_value(ftp_field) == "250"

        tab_b.fill(ftp_field, "265")
        save(tab_b)
        before = _state(uid)
        assert before["training_ftp"] == 265

        # Tab A never touches FTP: its time zone saves, 265 W stays.
        tab_a.select_option("#settings-form select[name=timezone]", "Europe/Paris")
        assert tab_a.input_value(ftp_field) == "250"
        save(tab_a)
        assert db.get_user_settings(uid)["timezone"] == "Europe/Paris"
        assert _state(uid) == before
        assert tab_a.input_value(ftp_field) == "265"

        # Tab B is current and moves on; tab A, stale again, edits FTP.
        tab_b.fill(ftp_field, "270")
        save(tab_b)
        before = _state(uid)
        assert before["training_ftp"] == 270
        tab_a.fill(ftp_field, "255")
        save(tab_a)
        assert _state(uid) == before
        alert = tab_a.locator("#settings-alerts .alert").inner_text()
        assert "now 270 W" in alert
        assert tab_a.input_value(ftp_field) == "270"

        # Entering it again, on the page showing 270 W, applies it.
        tab_a.fill(ftp_field, "255")
        save(tab_a)
        assert importer.training_ftp(uid) == 255
        browser.close()
