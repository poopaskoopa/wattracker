"""Tests: Zwift player-folder detection, export-target resolution, auto-export."""
import datetime as _dt
import os
import re

import pytest

pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from wattracker import db, exporter, paths  # noqa: E402
from wattracker.server import create_app  # noqa: E402
from wattracker.timeutil import utc_today  # noqa: E402

# Plan mechanics, not FTP: every rider has a training FTP (#540 rev 8).
pytestmark = pytest.mark.usefixtures("rider_has_ftp")


def _zwift_root() -> str:
    return os.environ["WATTRACKER_ZWIFT_WORKOUTS_ROOT"]


def _mk_player_folder(zwift_id: str) -> str:
    p = os.path.join(_zwift_root(), zwift_id)
    os.makedirs(p, exist_ok=True)
    return p


@pytest.fixture()
def client():
    app = create_app()
    with TestClient(app) as c:
        yield c


def _register(client, username="rider"):
    client.post("/register", data={"username": username, "password": "password123"})


def _zwo_name(entry: dict) -> str:
    """The .zwo filename an ExportManifest write entry will land in."""
    from wattracker.prescribe import zwo as zwomod

    return zwomod.plan_filename(entry["date"], entry["name"])


def _upcoming_monday() -> _dt.date:
    """The next Monday on or after today (UTC).

    Plans in this file must start in the FUTURE: the export manifest now prunes
    uncompleted workouts more than ``EXPORT_GRACE_DAYS`` days old, so a
    hardcoded start date silently stops exporting anything once that date ages
    past the grace window.
    """
    today = utc_today()
    return today + _dt.timedelta(days=(0 - today.weekday()) % 7)


PLAN_FORM = {
    "name": "Base Plan",
    "weeks": "2",
    "hours_per_week": "6",
    "hit_days_per_week": "1",
    "start_date": _upcoming_monday().isoformat(),
    "days": ["0", "2", "4"],
}


# ------------------------------------------------------------- detection
def test_candidate_zwift_ids_numeric_only_most_recent_first(tmp_path):
    root = tmp_path / "W"
    root.mkdir()
    for name in ("7654321", "1234567", "Downloaded", "-42", "notes.txt"):
        (root / name).mkdir() if name != "notes.txt" else (root / name).write_text("x")
    os.utime(root / "1234567", (2_000_000_000, 2_000_000_000))  # most recent
    cands = paths.candidate_zwift_ids(root=str(root))
    assert [c["zwift_id"] for c in cands] == ["1234567", "7654321"]


def test_resolve_export_dir_branches(tmp_path, home_dir, monkeypatch):
    # missing: empty root (conftest default)
    assert paths.resolve_export_dir(None, None) == (None, "missing")
    # a confined override always wins
    assert paths.resolve_export_dir("123", str(home_dir / "o")) == (
        str(home_dir / "o"), "override")
    # ...but an override outside the trusted roots is refused, not obeyed.
    assert paths.resolve_export_dir("123", str(tmp_path / "outside")) == (
        None, "blocked")
    # single candidate -> detected
    only = _mk_player_folder("1234567")
    d, reason = paths.resolve_export_dir(None, None)
    assert (d, reason) == (only, "detected")
    # matching zwift_id folder -> zwift_id (even with several candidates)
    other = _mk_player_folder("7654321")
    d, reason = paths.resolve_export_dir("7654321", None)
    assert (d, reason) == (other, "zwift_id")
    # several candidates, no id -> user must choose
    assert paths.resolve_export_dir(None, None) == (None, "choose")
    assert paths.resolve_export_dir("999", None) == (None, "choose")  # id folder absent


# ------------------------------------------------------------ auto-export
def test_plan_creation_auto_exports_to_single_player_folder(client):
    _register(client)
    folder = _mk_player_folder("1234567")
    r = client.post("/generate/plan", data=PLAN_FORM)
    assert r.status_code == 200
    assert "Auto-exported" in r.text
    files = sorted(os.listdir(folder))
    assert len(files) == 2 * 3  # weeks * days
    assert all(f.endswith(".zwo") for f in files)
    assert all(re.match(r"\d{4}-\d{2}-\d{2}", f) for f in files)  # date-named


def test_plan_creation_with_multiple_folders_asks_user_to_choose(client):
    _register(client)
    a = _mk_player_folder("1234567")
    b = _mk_player_folder("7654321")
    r = client.post("/generate/plan", data=PLAN_FORM)
    assert r.status_code == 200
    assert "Pick yours" in r.text and "/settings" in r.text
    assert os.listdir(a) == [] and os.listdir(b) == []  # never guesses


def test_plan_creation_uses_saved_zwift_id(client):
    _register(client)
    _mk_player_folder("1234567")
    mine = _mk_player_folder("7654321")
    uid = db.get_user_by_username("rider")["id"]
    db.save_user_settings(uid, {"zwift_id": "7654321"})
    r = client.post("/generate/plan", data=PLAN_FORM)
    assert "Auto-exported" in r.text
    assert len(os.listdir(mine)) == 6


def test_plan_creation_without_zwift_folders_hints_settings(client):
    _register(client)
    r = client.post("/generate/plan", data=PLAN_FORM)
    assert r.status_code == 200
    assert "No Zwift Workouts folder" in r.text


# ------------------------------------------------------- settings picker
def test_settings_page_lists_detected_player_folders(client):
    _register(client)
    _mk_player_folder("1234567")
    _mk_player_folder("7654321")
    text = client.get("/settings").text
    assert 'name="zwift_id_choice"' in text
    assert "1234567" in text and "7654321" in text


def test_settings_radio_choice_persists_zwift_id(client):
    _register(client)
    _mk_player_folder("1234567")
    r = client.post("/settings", data={"zwift_id_choice": "1234567"})
    assert r.status_code == 200
    uid = db.get_user_by_username("rider")["id"]
    assert db.get_user_settings(uid)["zwift_id"] == "1234567"


def test_settings_free_text_still_works_without_choice(client):
    _register(client)
    client.post("/settings", data={"zwift_id": "424242"})
    uid = db.get_user_by_username("rider")["id"]
    assert db.get_user_settings(uid)["zwift_id"] == "424242"


def _checked_player_radios(html: str) -> "list[str]":
    """The zwift_id values whose picker radio renders as checked."""
    out = []
    for tag in re.findall(r"<input[^>]*name=\"zwift_id_choice\"[^>]*>", html, re.S):
        if "checked" in tag:
            out.append(re.search(r"value=\"([^\"]*)\"", tag).group(1))
    return out


def test_single_detected_folder_is_preselected_in_the_form(client):
    """With nothing saved, the one detected folder must show as CHECKED.

    resolve_export_dir() already exports to it ("detected"), so an unchecked
    radio next to an empty text field told the user the opposite of what the
    exporter was doing - and the id was never written back, so the day a
    second folder appeared the export turned into "choose" with nothing saved.
    """
    _register(client)
    _mk_player_folder("1234567")
    assert _checked_player_radios(client.get("/settings").text) == ["1234567"]


def test_several_detected_folders_preselect_nothing(client):
    """Pre-selecting only works because there is nothing to guess between."""
    _register(client)
    _mk_player_folder("1234567")
    _mk_player_folder("7654321")
    assert _checked_player_radios(client.get("/settings").text) == []


def test_saved_zwift_id_still_wins_over_the_detected_one(client):
    _register(client)
    _mk_player_folder("1234567")
    _mk_player_folder("7654321")
    uid = db.get_user_by_username("rider")["id"]
    db.save_user_settings(uid, {"zwift_id": "7654321"})
    assert _checked_player_radios(client.get("/settings").text) == ["7654321"]


# ------------------------------------------- explicit export buttons (#44)
#
# The three explicit export routes used to pass `zwift_id or "me"` into a
# resolver that fell back to a literal "me" folder, so with no zwift_id set
# they reported success while writing where Zwift never looks. They now share
# the auto-export sweep's resolver, which means they can also FAIL - and a
# failure has to reach the page instead of escaping as a 500.

def _seed_plan(client):
    """A one-workout plan, created before any player folder exists.

    Creating it first keeps the auto-export sweep out of the way, so what the
    assertions see is what the explicit button did.
    """
    _register(client)
    client.post("/generate/plan", data=dict(PLAN_FORM, weeks="1", days=["0"]))
    uid = db.get_user_by_username("rider")["id"]
    plan_id = db.list_plans(uid)[0]["id"]
    return uid, plan_id


def test_plan_export_button_without_any_folder_says_so(client):
    uid, plan_id = _seed_plan(client)
    r = client.post(f"/plan/{plan_id}/export")
    assert r.status_code == 200
    assert "No Zwift Workouts folder" in r.text and "/settings" in r.text
    assert "Exported" not in r.text
    assert os.listdir(_zwift_root()) == []


def test_plan_export_button_with_two_folders_asks_user_to_choose(client):
    uid, plan_id = _seed_plan(client)
    a = _mk_player_folder("1234567")
    b = _mk_player_folder("7654321")
    r = client.post(f"/plan/{plan_id}/export")
    assert r.status_code == 200
    assert "Pick yours" in r.text and "/settings" in r.text
    assert os.listdir(a) == [] and os.listdir(b) == []


def test_plan_export_button_reports_a_refused_folder_with_the_reason(client, tmp_path):
    """`blocked` is the one case where a folder WAS configured: say which."""
    uid, plan_id = _seed_plan(client)
    outside = tmp_path / "outside"
    outside.mkdir()
    # Written straight to the row: /settings would have refused it, but a
    # restored backup or an older release would not have.
    db.save_user_settings(uid, {})
    conn = db.connect()
    try:
        conn.execute(
            "UPDATE user_settings SET workouts_dir = ? WHERE user_id = ?",
            (str(outside), uid),
        )
        conn.commit()
    finally:
        conn.close()
    assert db.get_user_settings(uid)["workouts_dir"] == str(outside)
    r = client.post(f"/plan/{plan_id}/export")
    assert r.status_code == 200
    assert "will not write to that folder" in r.text and "/settings" in r.text
    assert os.listdir(outside) == []


def test_workout_export_button_without_any_folder_says_so(client):
    uid, plan_id = _seed_plan(client)
    w = db.plan_workouts_for_plan(uid, plan_id, include_zwo=True)[0]
    r = client.post(f"/plan/workout/{w['id']}/export")
    assert r.status_code == 200
    assert "No Zwift Workouts folder" in r.text
    assert os.listdir(_zwift_root()) == []


def test_generate_export_with_two_folders_asks_user_to_choose(client):
    _register(client)
    a = _mk_player_folder("1234567")
    b = _mk_player_folder("7654321")
    assert client.post("/generate", data={"duration_min": "60"}).status_code == 200
    r = client.post("/generate/export", data={"scheduled_date": "2026-08-05"})
    assert r.status_code == 200
    assert "Pick yours" in r.text and "/settings" in r.text
    assert "Exported to Zwift" not in r.text
    assert os.listdir(a) == [] and os.listdir(b) == []
    uid = db.get_user_by_username("rider")["id"]
    # Nothing was written, so nothing may be recorded as exported either.
    assert not db.standalone_workouts_on_date(uid, "2026-08-05")


def test_export_buttons_ignore_a_leftover_me_folder(client):
    """The regression from issue #44, through HTTP.

    A user bitten by the old fallback already has a stale ...\\Workouts\\me\\.
    While the routes passed the literal "me", the resolver found that folder
    and exported into it again - the bug reproducing for exactly the people who
    already had it.
    """
    uid, plan_id = _seed_plan(client)
    stale = _mk_player_folder("me")
    real = _mk_player_folder("1234567")
    assert db.get_user_settings(uid)["zwift_id"] in (None, "")

    r = client.post(f"/plan/{plan_id}/export")
    assert r.status_code == 200
    assert "Exported" in r.text
    assert os.listdir(stale) == []
    assert len(os.listdir(real)) == 1


# ------------------------------- relocated Zwift folder, end to end (#44)
#
# A rider who moved ~/Documents/Zwift/Workouts/<id> to another drive with
# `mklink /J` (Windows) or a symlink (macOS/Linux). The player folder entry is
# still inside the trusted Workouts root; its contents are not. Detection finds
# it, so every export route reaches the writer with it - and while the writer
# applied a stricter rule than the resolver, two of those routes turned into
# 500s with no handler in sight.

posix_only = pytest.mark.skipif(
    os.name != "posix", reason="symlink/junction semantics exercised on POSIX"
)


def _relocate_player_folder(tmp_path, zwift_id="1234567"):
    """<Workouts root>/<id>  ->  <another drive>/ZwiftWorkouts."""
    other_drive = tmp_path / "D_drive" / "ZwiftWorkouts"
    other_drive.mkdir(parents=True)
    os.symlink(other_drive, os.path.join(_zwift_root(), zwift_id),
               target_is_directory=True)
    return other_drive


@posix_only
def test_plan_creation_exports_into_a_relocated_player_folder(client, tmp_path):
    """POST /generate/plan: 200 with a real export, not a 500 after commit.

    The plan rows are written before the auto-export runs, so an unhandled
    refusal here left the user with a plan they could not see.
    """
    _register(client)
    other_drive = _relocate_player_folder(tmp_path)
    r = client.post("/generate/plan", data=PLAN_FORM)
    assert r.status_code == 200
    assert "Auto-exported" in r.text
    assert len(os.listdir(other_drive)) == 2 * 3


@posix_only
def test_export_all_route_exports_into_a_relocated_player_folder(client, tmp_path):
    """POST /plan/export-all: 303 back to the calendar, files on the drive."""
    _register(client)
    other_drive = _relocate_player_folder(tmp_path)
    client.post("/generate/plan", data=PLAN_FORM)
    r = client.post("/plan/export-all", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/calendar?exported=ok"
    assert len(os.listdir(other_drive)) == 2 * 3


@posix_only
def test_explicit_export_button_uses_a_relocated_player_folder(client, tmp_path):
    _register(client)
    other_drive = _relocate_player_folder(tmp_path)
    client.post("/generate/plan", data=dict(PLAN_FORM, weeks="1", days=["0"]))
    uid = db.get_user_by_username("rider")["id"]
    plan_id = db.list_plans(uid)[0]["id"]
    r = client.post(f"/plan/{plan_id}/export")
    assert r.status_code == 200
    assert "Exported" in r.text
    assert len(os.listdir(other_drive)) == 1


# --------------------------- no export route may 500 on a refusal (#44)
#
# ExportTargetUnavailable is a RuntimeError on purpose - "not writable" is not
# an I/O error, and no `except OSError` should swallow it. That makes every
# call site that does NOT handle it a 500. The refusal is injected here rather
# than provoked through a resolver/writer disagreement precisely because those
# two now agree: the handlers exist to keep a future disagreement (or a folder
# that changes underneath us between resolve and write) off the error page.

@pytest.fixture()
def refusing_writer(monkeypatch):
    """Make zwo.write_plan_to_zwift refuse the way paths.workouts_dir does."""
    from wattracker.prescribe import zwo as zwomod

    def _refuse(*a, **kw):
        raise paths.ExportTargetUnavailable("blocked", "injected refusal")

    monkeypatch.setattr(zwomod, "write_plan_to_zwift", _refuse)


def test_export_all_route_reports_a_refusal_instead_of_500(
    client, tmp_path, refusing_writer
):
    _register(client)
    _mk_player_folder("1234567")
    client.post("/generate/plan", data=dict(PLAN_FORM, weeks="1", days=["0"]))
    r = client.post("/plan/export-all", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/calendar?exported=blocked"


def test_sync_plan_exports_returns_a_status_instead_of_raising(client, tmp_path,
                                                               refusing_writer):
    from wattracker import exporter

    _register(client)
    _mk_player_folder("1234567")
    client.post("/generate/plan", data=dict(PLAN_FORM, weeks="1", days=["0"]))
    uid = db.get_user_by_username("rider")["id"]
    result = exporter.sync_plan_exports(uid)
    assert result["status"] == "blocked"
    assert result["exported"] == 0


def test_plan_creation_reports_a_refusal_instead_of_500(client, refusing_writer):
    """And the plan itself still exists - the rows are committed before this."""
    _register(client)
    _mk_player_folder("1234567")
    r = client.post("/generate/plan", data=PLAN_FORM)
    assert r.status_code == 200
    assert "Auto-exported" not in r.text
    assert "will not write to that folder" in r.text  # the 'blocked' wording
    uid = db.get_user_by_username("rider")["id"]
    assert len(db.list_plans(uid)) == 1


def test_plan_creation_reports_an_oserror_instead_of_rendering_nothing(
    client, monkeypatch
):
    """The dead-reason bug: `auto_export_reason = "error: ..."` matched no
    branch, so a failed auto-export rendered an empty gap on the plan card and
    the user was told nothing at all."""
    from wattracker.prescribe import zwo as zwomod

    def _boom(*a, **kw):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(zwomod, "write_plan_to_zwift", _boom)
    _register(client)
    _mk_player_folder("1234567")
    r = client.post("/generate/plan", data=PLAN_FORM)
    assert r.status_code == 200
    assert "Auto-exported" not in r.text
    assert "Not exported" in r.text
    assert "Permission denied" in r.text


def test_reexport_workout_is_best_effort_when_the_writer_refuses(
    client, refusing_writer
):
    """adapt.reexport_workout documents itself as best effort; a refusal must
    not escape it (reflow calls it while rewriting a plan)."""
    from wattracker.prescribe import adapt

    _register(client)
    _mk_player_folder("1234567")
    client.post("/generate/plan", data=dict(PLAN_FORM, weeks="1", days=["0"]))
    uid = db.get_user_by_username("rider")["id"]
    w = db.plan_workouts_for_plan(uid, plan_id=db.list_plans(uid)[0]["id"],
                                  include_zwo=True)[0]
    adapt.reexport_workout(uid, w["date"], w["name"], w["name"] + " v2",
                           zwo_str=w["zwo_or_segments"])


@posix_only
def test_a_resolved_directory_must_not_be_laundered_through_the_override(
    client, tmp_path
):
    """workouts_override is the SUBMITTED-path input, and only that.

    Callers used to resolve a target and hand it straight back as
    workouts_override. That re-labels a folder the app DISCOVERED under a
    trusted root as one the user typed, so the writer judged it by the stricter
    submitted-path rule and refused a legitimate relocated folder - the second,
    subtler half of the same disagreement. This pins the rule (the resolved
    path IS refused as an override) and, with it, why every caller now passes
    the stored setting instead.
    """
    from wattracker.prescribe import zwo as zwomod

    other_drive = _relocate_player_folder(tmp_path)
    resolved, reason = paths.resolve_export_dir(None, None)
    assert reason == "detected"

    workout = [{"date": "2026-08-05", "name": "Test", "zwo": "<workout_file/>"}]
    with pytest.raises(paths.ExportTargetUnavailable) as excinfo:
        zwomod.write_plan_to_zwift(workout, None, workouts_override=resolved)
    assert excinfo.value.reason == "blocked"
    assert os.listdir(other_drive) == []

    # Letting the writer resolve for itself is the supported way, and lands in
    # the same folder the caller's own resolve() named.
    result = zwomod.write_plan_to_zwift(workout, None, workouts_override=None)
    assert result["directory"] == resolved
    assert len(os.listdir(other_drive)) == 1


# ---------------------------------------- no export path manufactures an id
#
# The three ExportManifest call sites - the plan-export sweep, the plan-delete
# prune, and the adapt/reflow re-export - each defaulted the rider's stored
# zwift_id to the literal "me". That is not a harmless placeholder: it is a
# valid bare folder name, so safe_zwift_id() passes it, resolve_export_dir()
# takes its zwift_id branch, and <Workouts>/me comes back as a real directory
# whenever it exists - which is every install upgraded from the version that
# created it. The export then reports status 'ok' with a directory, so the UI
# says success while Zwift never reads the folder. That is issue #44, and it
# is the DEFAULT local path.


def test_the_plan_export_sweep_never_falls_back_to_a_me_folder(client):
    from wattracker import exporter

    uid, _plan_id = _seed_plan(client)
    stale = _mk_player_folder("me")
    real = _mk_player_folder("1234567")
    assert db.get_user_settings(uid)["zwift_id"] in (None, "")

    manifest = exporter.plan_export_manifest(uid)
    assert manifest.zwift_id != "me"

    result = exporter.sync_plan_exports(uid)
    assert result["status"] == "ok"
    assert result["directory"] == real
    assert os.listdir(stale) == []
    assert len(os.listdir(real)) == 1


def test_the_plan_delete_prune_never_falls_back_to_a_me_folder(client):
    from wattracker import exporter

    uid, plan_id = _seed_plan(client)
    stale = _mk_player_folder("me")
    real = _mk_player_folder("1234567")
    exporter.sync_plan_exports(uid)
    assert len(os.listdir(real)) == 1

    result = exporter.remove_plan_exports(uid, plan_id)
    assert result["directory"] == real
    assert os.listdir(real) == []
    assert os.listdir(stale) == []


def test_the_adapt_reexport_never_falls_back_to_a_me_folder(client):
    from wattracker.prescribe import adapt

    uid, plan_id = _seed_plan(client)
    stale = _mk_player_folder("me")
    real = _mk_player_folder("1234567")
    workout = db.plan_workouts_for_plan(uid, plan_id)[0]

    adapt.reexport_workout(
        uid, workout["date"], workout["name"], "Renamed", "<workout_file/>"
    )
    assert os.listdir(stale) == []
    assert [n for n in os.listdir(real)] == [
        f"{workout['date']} Renamed.zwo"
    ]


# ------------------------------ stale uncompleted workouts are pruned (grace)
#
# A skipped session never becomes 'completed', so with no cut-off its .zwo sat
# in Zwift's custom-workout list forever. But riders often ride a scheduled
# workout a day or several days late, so the file must not vanish at midnight
# either. exporter.EXPORT_GRACE_DAYS is the compromise; these pin both edges of
# it, relative to utc_today() so they cannot rot.

def _add_workout(uid, plan_id, day, name):
    """One extra plan workout on an arbitrary date; returns its filename."""
    date = day.isoformat()
    db.add_plan_workout(
        plan_id, uid, date, name, "endurance", 3600, 50.0, "<workout_file/>"
    )
    return f"{date} {name}.zwo"


def test_a_long_past_uncompleted_workout_is_pruned_not_exported(client):
    uid, plan_id = _seed_plan(client)
    fname = _add_workout(
        uid, plan_id, utc_today() - _dt.timedelta(days=exporter.EXPORT_GRACE_DAYS + 1),
        "Stale Endurance",
    )

    manifest = exporter.plan_export_manifest(uid)
    assert fname in manifest.remove
    assert fname not in [_zwo_name(w) for w in manifest.write]


def test_a_workout_exactly_at_the_grace_boundary_still_exports(client):
    """Ridden a week late is still ridden: the boundary day must survive."""
    uid, plan_id = _seed_plan(client)
    fname = _add_workout(
        uid, plan_id, utc_today() - _dt.timedelta(days=exporter.EXPORT_GRACE_DAYS),
        "Boundary Endurance",
    )

    manifest = exporter.plan_export_manifest(uid)
    assert fname in [_zwo_name(w) for w in manifest.write]
    assert fname not in manifest.remove


def test_todays_and_future_workouts_always_export(client):
    uid, plan_id = _seed_plan(client)
    today_f = _add_workout(uid, plan_id, utc_today(), "Today Endurance")
    future_f = _add_workout(
        uid, plan_id, utc_today() + _dt.timedelta(days=30), "Future Endurance"
    )

    manifest = exporter.plan_export_manifest(uid)
    written = [_zwo_name(w) for w in manifest.write]
    assert today_f in written and future_f in written
    assert today_f not in manifest.remove and future_f not in manifest.remove


def test_a_long_past_completed_workout_is_still_pruned(client):
    """Unchanged behaviour: completion already pruned it, and still does."""
    uid, plan_id = _seed_plan(client)
    day = utc_today() - _dt.timedelta(days=exporter.EXPORT_GRACE_DAYS + 10)
    fname = _add_workout(uid, plan_id, day, "Done Endurance")
    workout = [w for w in db.plan_workouts_for_plan(uid, plan_id)
               if w["date"] == day.isoformat()][0]
    assert db.mark_plan_workout_completed(uid, workout["id"], 4242, day.isoformat())

    manifest = exporter.plan_export_manifest(uid)
    assert fname in manifest.remove
    assert fname not in [_zwo_name(w) for w in manifest.write]


# ------------------------------------- one-off ("standalone") exports are pruned
#
# A one-off workout is written straight into the Zwift folder at generate time
# and recorded in standalone_workouts; before this, nothing ever removed one, so
# a rider's custom-workout list accumulated every one-off they had ever made.
# The manifest now prunes them on the same two rules as plan workouts - ridden,
# or never ridden and past the grace window - but never re-writes them.

def _add_standalone(uid, day, name, completed=False):
    """One exported one-off workout; returns the filename it landed in."""
    date = day.isoformat()
    db.add_standalone_workout(
        uid, f"key-{name}-{date}", date, name, "endurance", 3600, 50.0,
        "<workout_file/>", 250.0,
    )
    if completed:
        wid = db.standalone_workouts_on_date(uid, date)[0]["id"]
        db.mark_standalone_completed(uid, wid, 4242, date, None, None)
    return f"{date} {name}.zwo"


def test_a_long_past_one_off_is_pruned(client):
    uid, _plan_id = _seed_plan(client)
    fname = _add_standalone(
        uid, utc_today() - _dt.timedelta(days=exporter.EXPORT_GRACE_DAYS + 1),
        "Old One Off",
    )

    manifest = exporter.plan_export_manifest(uid)
    assert fname in manifest.remove
    # Never re-written: the manifest cleans up after one-offs, it does not own
    # them.
    assert fname not in [_zwo_name(w) for w in manifest.write]


def test_a_completed_one_off_is_pruned_even_inside_the_grace_window(client):
    uid, _plan_id = _seed_plan(client)
    fname = _add_standalone(uid, utc_today(), "Ridden One Off", completed=True)

    assert fname in exporter.plan_export_manifest(uid).remove


def test_a_recent_unridden_one_off_is_left_alone(client):
    """Inside the grace window it is still worth riding - do not touch it."""
    uid, _plan_id = _seed_plan(client)
    fname = _add_standalone(
        uid, utc_today() - _dt.timedelta(days=exporter.EXPORT_GRACE_DAYS),
        "Fresh One Off",
    )

    manifest = exporter.plan_export_manifest(uid)
    assert fname not in manifest.remove
    assert fname not in [_zwo_name(w) for w in manifest.write]


def test_a_one_off_is_never_removed_from_under_a_plan_workout(client):
    """Same date and name as a workout the plan is about to write: keep it.

    plan_filename() is derived from (date, name), so a one-off can collide with
    a live plan workout. The write always wins.
    """
    uid, plan_id = _seed_plan(client)
    day = utc_today() + _dt.timedelta(days=1)
    _add_workout(uid, plan_id, day, "Shared Name")
    fname = _add_standalone(uid, day, "Shared Name")

    manifest = exporter.plan_export_manifest(uid)
    assert fname in [_zwo_name(w) for w in manifest.write]
    assert fname not in manifest.remove


def test_a_rider_with_no_plan_still_gets_one_offs_pruned(user_id, home_dir):
    """No plan at all is only 'empty' if there is nothing to clean up either."""
    out = home_dir / "zwo"
    out.mkdir()
    db.save_user_settings(user_id, {"workouts_dir": str(out), "zwift_id": "123"})
    stale = utc_today() - _dt.timedelta(days=exporter.EXPORT_GRACE_DAYS + 1)
    fname = _add_standalone(user_id, stale, "Orphan One Off")
    (out / fname).write_text("<workout_file/>")

    res = exporter.sync_plan_exports(user_id)
    assert res["status"] == "ok", res
    assert res["removed"] == 1
    assert not (out / fname).exists()
