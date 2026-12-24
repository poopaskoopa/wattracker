"""Issue #55: the no-data FTP fallback must not masquerade as an analysis.

When a rider finished onboarding with no FIT data, the wizard recorded a
fabricated 200 W row as ``source='estimated'`` - a number nobody measured,
stored where every later reader (the dashboard, the exporter, the offline
rescore in #59) sees an analysed FTP. That is the same class of defect as
#44/#54/#60: an invented value made indistinguishable from a real one.

The literal was also repeated - ``importer.DEFAULT_FTP``, two ``200`` in
server.py's setup contexts, and the wizard template - so the displayed
fallback, the stored history and ``current_ftp``'s fallback could drift.

The policy these tests pin:

* one definition, ``wattracker.metrics.power.DEFAULT_FTP``;
* it is NEVER written to ftp_history - it is resolved at read time by
  ``current_ftp`` when there is genuinely nothing to resolve;
* so ftp_history contains only measurements and rider assertions. Since #540
  revision 7 a real ride writes nothing either: only the rider does.
"""
import datetime as dt

import pytest

pytest.importorskip("httpx")
from fastapi.testclient import TestClient

import wattracker.ingest.importer as importer
from wattracker import db
from wattracker.server import create_app
from wattracker.timeutil import utc_today


@pytest.fixture()
def client():
    with TestClient(create_app()) as value:
        yield value


def _register(client, username="rider"):
    assert client.post(
        "/register", data={"username": username, "password": "password123"}
    ).status_code == 200
    return db.get_user_by_username(username)["id"]


def _parsed(start_time, seconds=3600, watts=250.0):
    return {
        "start_time": start_time,
        "duration_s": seconds,
        "streams": {
            "time": [None] * seconds,
            "power": [watts] * seconds,
            "heartrate": [140.0] * seconds,
            "cadence": [90.0] * seconds,
            "distance": list(range(seconds)),
            "altitude": [0.0] * seconds,
        },
    }


# ------------------------------------------------------------- one definition

def test_the_no_data_placeholder_has_exactly_one_definition():
    """FAILS without the fix: power.DEFAULT_FTP did not exist, and the wizard
    context carried its own ``200`` literal alongside importer's."""
    from wattracker.metrics.power import DEFAULT_FTP

    assert importer.DEFAULT_FTP is DEFAULT_FTP
    assert DEFAULT_FTP == 200.0


# ------------------------------------------------- empty-data onboarding (#55)

def test_empty_data_onboarding_records_no_fabricated_history(client):
    """FAILS without the fix: a 200 W source='estimated' row was written for a
    rider who had imported nothing and been analysed for nothing.

    Since #540 the estimate choice is also refused outright here - every rider
    enters an FTP or takes a ramp test before their first ride - and the ramp
    test choice completes setup with nothing recorded until the test is."""
    uid = _register(client)

    refused = client.post("/setup/complete", data={
        "weight_kg": "72", "ftp_choice": "estimated", "zwiftpower": "no",
    })
    assert refused.status_code == 400
    assert "ramp test" in refused.text
    assert db.onboarding_complete(uid) is False

    response = client.post("/setup/complete", data={
        "weight_kg": "72", "ftp_choice": "ramp_test", "zwiftpower": "no",
    })
    assert response.status_code == 200
    assert db.onboarding_complete(uid) is True
    assert db.latest_ftp(uid) is None, "an invented FTP was recorded as history"
    assert db.get_user_settings(uid)["ftp"] is None


def test_the_setup_endpoint_refuses_the_placeholder(client):
    """FAILS without the fix: the reply said source='estimated' and the same
    invented number was persisted. Since #540 the placeholder is not offered
    at all: with nothing analysed and nothing stored, the choice is refused."""
    uid = _register(client)

    response = client.post("/setup/ftp", data={"choice": "estimated"})

    assert response.status_code == 400
    assert "ramp test" in response.json()["error"]
    assert db.latest_ftp(uid) is None


def test_setup_endpoint_does_not_report_a_rejected_history_source(client):
    """A rejected history row is no FTP to fall back on, so it cannot make
    the estimate choice acceptable or lend its provenance to DEFAULT_FTP."""
    uid = _register(client)
    db.add_ftp_entry(uid, utc_today().isoformat(), 0.64, "estimated")

    response = client.post("/setup/ftp", data={"choice": "estimated"})

    assert response.status_code == 400
    assert importer.scoring_ftp(uid) == pytest.approx(importer.DEFAULT_FTP)


def test_a_superseded_manual_row_is_not_replaced_by_an_invention(client):
    """FAILS without the fix: the manual row was replaced by a fabricated
    estimate, so the rider's history showed a measurement they never made.

    That property is the point of #55 and is unchanged. What *did* change:
    this test used to also assert the manual row was deleted, leaving
    ``latest_ftp`` None. Review found that deletion could destroy history the
    wizard never created - the same code path removes a value typed into
    Settings, or a real estimate from a ride logged this morning, because a row
    keyed on (user, today) cannot be told apart by who wrote it.

    So nothing is written and nothing is deleted. The rider keeps their own
    most recent assertion, which is a better answer than a generic placeholder
    when there is genuinely no analysis.

    An earlier version of this docstring claimed the cleared override let "the
    estimate take over the moment one exists". That was wrong: evaluate_ftp
    appends only when ftp_update_due (21 days) and otherwise refreshes in place
    only when the latest row's source is 'estimated', so a manual row dated
    today blocks both branches. Measured - manual 275, choose estimated, import
    a genuine 250 W hour: recent_best_effort_ftp 237.5, ftp_history unchanged,
    current_ftp still 275.0.

    That stickiness is the FTP policy working as intended (#77): while a manual
    FTP is set the training FTP never moves on its own; the app files a
    suggestion instead. The rider changes it in Settings or via that
    suggestion, and nothing here should route around them.
    """
    uid = _register(client)
    assert client.post(
        "/setup/ftp", data={"choice": "manual", "manual_ftp": "275"}
    ).status_code == 200
    assert db.latest_ftp(uid)["ftp_watts"] == pytest.approx(275.0)

    # #540 revision 5: "estimated" is no longer a setup choice at all, so it
    # is refused and touches nothing - the rider's manual FTP stands.
    response = client.post("/setup/ftp", data={"choice": "estimated"})
    assert response.status_code == 400

    # No invention: nothing was written claiming to be an analysis.
    rows = db.ftp_history_list(uid)
    assert [r["source"] for r in rows] == ["manual"]
    assert rows[0]["ftp_watts"] == pytest.approx(275.0)
    assert db.get_user_settings(uid)["ftp"] == pytest.approx(275.0)
    assert importer.scoring_ftp(uid) == pytest.approx(275.0)


def test_the_wizard_offers_no_placeholder_when_there_is_no_data(client):
    """With nothing analysed the wizard used to offer the 200 W placeholder as
    the "FIT-derived estimate". Since #540 it offers nothing to ride on: enter
    an FTP or take a ramp test first."""
    _register(client)

    page = client.get("/setup")

    assert page.status_code == 200
    assert "placeholder" not in page.text
    assert 'value="ramp_test"' in page.text
    assert "enter your FTP or take a ramp test" in page.text


def test_setup_wizard_prefills_the_estimate_from_past_rides(client, monkeypatch):
    """#540 revision 5: the estimate is not a choice of its own - it pre-fills
    the FTP field, labelled, and the "enter FTP" choice starts selected."""
    _register(client, "wizard-rides")
    monkeypatch.setattr(importer, "recent_best_effort_ftp", lambda user_id: 211.6)

    page = client.get("/setup").text

    assert "Based on your past rides: 212 W. Edit or confirm." in page
    assert 'data-prefill="212"' in page and 'value="212"' in page
    assert 'value="estimated"' not in page
    assert "placeholder" not in page


def test_setup_wizard_prefills_a_manual_ftp_already_entered(client):
    """Resuming setup after entering an FTP shows that FTP, not an estimate."""
    uid = _register(client, "wizard-manual")
    db.save_user_settings(uid, {"ftp": 275.0})

    page = client.get("/setup").text

    assert "Your current FTP: 275 W. Edit or confirm." in page
    assert 'value="275"' in page


# ------------------------------------------- and a real ride is still an estimate

def test_new_rider_ramp_choice_does_not_become_estimated(
    client, tmp_path, monkeypatch
):
    """The verifier's ``test_new_rider_ramp_choice_becomes_estimated``, inverted
    (#540 revision 7, owner decision A).

    A rider who chose "ramp test first" and then imported past rides used to
    gain an 'estimated' history row from the import, which unlocked ordinary
    rides without any ramp test. Now nothing writes the estimate: no row, no
    FTP basis, and the ride page still offers only the ramp test - after the
    folder import, the wizard's upload, and the daily sweep alike.
    """
    from wattracker.server import run_daily_maintenance

    uid = _register(client)
    # The wizard's upload step comes before the FTP choice.
    earlier = importer.utc_now() - dt.timedelta(days=2)
    monkeypatch.setattr(
        importer, "parse_fit",
        lambda path: _parsed(earlier.replace(microsecond=0).isoformat(), 3600, 260.0),
    )
    upload = client.post("/setup/upload", files=[
        ("files", ("old.fit", b"old", "application/octet-stream")),
    ])
    assert upload.status_code == 200 and upload.json()["imported"] == 1
    assert client.post("/setup/complete", data={
        "weight_kg": "72", "ftp_choice": "ramp_test", "zwiftpower": "no",
    }).status_code == 200
    assert db.latest_ftp(uid) is None

    activities = tmp_path / "Activities"
    activities.mkdir()
    (activities / "ride.fit").write_bytes(b"fit")
    start = importer.utc_now() - dt.timedelta(days=1)
    monkeypatch.setattr(
        importer, "parse_fit",
        lambda path: _parsed(start.replace(microsecond=0).isoformat(), 3600, 250.0),
    )
    assert importer.scan_activities(uid, str(activities))["imported"] == 1
    monkeypatch.setattr(importer, "scan_activities", lambda *a, **k: {})
    run_daily_maintenance()

    assert db.ftp_history_list(uid) == []
    assert not importer.has_ftp_basis(uid)
    # The estimate is still there to pre-fill a typed FTP - only read, never stored.
    assert importer.recent_best_effort_ftp(uid) > importer.DEFAULT_FTP
    # The imported rides are scored against that estimate, not the 200 W
    # placeholder they landed with (IF 1.3 / 1.25): a scoring basis only.
    assert all(row["if_"] < 1.15 for row in db.list_activities(uid)), [
        row["if_"] for row in db.list_activities(uid)
    ]
    with client.websocket_connect("/ride/ws?type=endurance&minutes=30") as ws:
        first = ws.receive_json()
    assert first["status"] == "error"
    assert "Ramp test" in first["error"]


def test_the_wizard_never_deletes_a_same_day_row_it_did_not_create(client):
    """The wizard must not destroy FTP history the rider produced.

    Choosing "estimated" with no analysis available used to remove *any*
    ftp_history row for today, to stop a superseded value contradicting the
    placeholder the page had just shown. But a row for today is the rider's
    own: a value they typed into Settings, or a real estimate from a ride they
    logged this morning. Deleting it to make room for a placeholder destroys
    data the wizard did not create - and the placeholder is not even written,
    so the deletion bought nothing but the loss.

    Now nothing is deleted, and the response reports what current_ftp will
    actually resolve rather than a number that contradicts it.
    """
    uid = _register(client)
    today = utc_today().isoformat()
    db.add_ftp_entry(uid, today, 275.0, "manual")

    # Refused since #540 revision 5; either way nothing is deleted.
    response = client.post("/setup/ftp", data={"choice": "estimated"})
    assert response.status_code == 400

    rows = db.ftp_history_list(uid)
    assert len(rows) == 1, f"the rider's own row was destroyed: {rows}"
    assert rows[0]["ftp_watts"] == pytest.approx(275.0)
    assert rows[0]["source"] == "manual"
    assert importer.scoring_ftp(uid) == pytest.approx(275.0)


def test_completing_setup_without_an_analysis_keeps_real_history(client, monkeypatch):
    """Same protection on the /setup/complete path, which had the same delete."""
    uid = _register(client)
    today = utc_today().isoformat()
    db.add_ftp_entry(uid, today, 262.0, "estimated")

    response = client.post(
        "/setup/complete",
        data={
            "weight_kg": "72", "ftp_choice": "estimated", "zwiftpower": "no",
        },
    )
    assert response.status_code == 400   # no longer a choice (#540 rev. 5)

    rows = db.ftp_history_list(uid)
    assert len(rows) == 1, f"a measured estimate was destroyed: {rows}"
    assert rows[0]["ftp_watts"] == pytest.approx(262.0)
    assert rows[0]["source"] == "estimated"
