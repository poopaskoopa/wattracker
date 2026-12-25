"""#540 revision 13, R13.8: a suggestion is resolved once.

A dismissal used to read the pending row and then update it unconditionally,
so an acceptance committed in between was overwritten: FTP 247, suggestion
"dismissed". Each test here commits the rival at the exact point the loser is
about to write, through a second connection. No threads and no sleeps.
"""
import datetime as dt

import pytest

from wattracker import db
from wattracker.ingest import importer

from test_ftp_revision10 import _day, client  # noqa: F401
from test_ftp_revision13_migrations import _rows, _state, _suggestion, _weekly_check

WON_AT = dt.datetime(2026, 12, 20, 9, 30)


class _Interleaved:
    """A connection that runs ``rival`` just before its own first write."""

    def __init__(self, conn, rival):
        self._conn, self._rival = conn, rival

    def execute(self, sql, *args):
        if self._rival and sql.lstrip().upper().startswith(("BEGIN", "UPDATE")):
            rival, self._rival = self._rival, None
            rival()
        return self._conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _race(monkeypatch, loser, rival):
    """Make the first call of ``db.<loser>`` lose to ``rival``.

    Returns the list the winner's committed state is appended to; the rider it
    describes is whoever ``rival`` returns.
    """
    real, connect, won = getattr(db, loser), db.connect, []

    def run():
        monkeypatch.setattr(db, "connect", connect)
        won.append(_state(rival()))

    def wrapped(*args, **kwargs):
        monkeypatch.setattr(db, loser, real)
        monkeypatch.setattr(
            db, "connect", lambda *a, **k: _Interleaved(connect(*a, **k), run))
        try:
            return real(*args, **kwargs)
        finally:
            monkeypatch.setattr(db, "connect", connect)

    monkeypatch.setattr(db, loser, wrapped)
    return won


def _after_read(monkeypatch, rival):
    """Commit ``rival`` right after the route has read the pending row."""
    real, won = db.pending_ftp_suggestion_by_id, []

    def wrapped(*args, **kwargs):
        monkeypatch.setattr(db, "pending_ftp_suggestion_by_id", real)
        row = real(*args, **kwargs)
        won.append(_state(rival()))
        return row

    monkeypatch.setattr(db, "pending_ftp_suggestion_by_id", wrapped)
    return won


def _accept(uid, suggestion_id, when=WON_AT):
    assert db.set_rider_ftp(uid, 247.0, date_iso=_day(), when=when,
                            reset_source="suggestion",
                            accept_suggestion_id=suggestion_id) is not None
    return uid


def _resolve(uid, suggestion_id, status):
    assert db.resolve_ftp_suggestion(uid, suggestion_id, status) is not None
    return uid


def _post(client, suggestion_id, decision):
    r = client.post("/ftp-suggestion", data={
        "suggestion_id": suggestion_id, "decision": decision, "next_path": "/"},
        follow_redirects=False)
    assert r.status_code == 303
    return r.headers["location"]


@pytest.fixture()
def pending(client):  # noqa: F811
    """The review's fixture: 240 W, with 247 W suggested by a weekly check."""
    db.set_rider_ftp(client.uid, 240.0, date_iso=_day(-10))
    return _weekly_check(client.uid)["suggestion_id"]


def test_accept_wins_against_concurrent_dismiss(client, pending, monkeypatch):
    uid = client.uid
    won = _race(monkeypatch, "resolve_ftp_suggestion",
                lambda: _accept(uid, pending))
    location = _post(client, pending, "dismiss")
    assert len(won) == 1
    assert _suggestion(pending)["status"] == "accepted"
    assert importer.training_ftp(uid) == 247.0
    assert _state(uid) == won[0]
    assert location == "/"          # does not claim it was dismissed


def test_dismiss_wins_against_concurrent_accept(client, pending, monkeypatch):
    uid = client.uid
    won = _race(monkeypatch, "set_rider_ftp",
                lambda: _resolve(uid, pending, "dismissed"))
    location = _post(client, pending, "use")
    assert len(won) == 1
    assert _suggestion(pending)["status"] == "dismissed"
    assert importer.training_ftp(uid) == 240.0
    assert _state(uid) == won[0]
    assert location == "/"          # does not claim it was used


def test_supersede_cannot_overwrite_accepted_suggestion(client, pending, monkeypatch):
    """The accept moves FTP off the base the second click was judged against,
    so that click takes the route's "stale" branch."""
    uid = client.uid
    won = _after_read(monkeypatch, lambda: _accept(uid, pending))
    location = _post(client, pending, "use")
    assert len(won) == 1
    assert _suggestion(pending)["status"] == "accepted"
    assert _state(uid) == won[0]
    assert location == "/"          # the suggestion was applied, not stale


def test_reject_cannot_overwrite_dismissed_suggestion(client, pending, monkeypatch):
    uid = client.uid
    with db.connect() as conn:      # a value the input policy refuses
        conn.execute("UPDATE ftp_suggestions SET suggested_ftp=1.0 WHERE id=?",
                     (pending,))
        conn.commit()
    real = db.resolve_ftp_suggestion
    won = _race(monkeypatch, "resolve_ftp_suggestion",
                lambda: real(uid, pending, "dismissed") and uid)
    location = _post(client, pending, "use")
    assert len(won) == 1
    assert _suggestion(pending)["status"] == "dismissed"
    assert _state(uid) == won[0]
    assert location == "/"


def test_double_accept_applies_ftp_once(client, pending, monkeypatch):
    uid = client.uid
    real = db.set_rider_ftp

    def rival():
        assert real(uid, 247.0, date_iso=_day(), when=WON_AT,
                    reset_source="suggestion",
                    accept_suggestion_id=pending) is not None
        return uid

    won = _race(monkeypatch, "set_rider_ftp", rival)
    assert _post(client, pending, "use") == "/"
    assert len(won) == 1
    assert _state(uid) == won[0]
    assert _post(client, pending, "use") == "/"     # and once more, later
    assert _state(uid) == won[0]
    assert [r["ftp_watts"] for r in db.ftp_history_all(uid)] == [240.0, 247.0]
    assert len(_rows("SELECT id FROM ftp_checks WHERE user_id=? AND "
                     "source='suggestion'", (uid,))) == 1


def test_double_dismiss_resolves_once(client, pending, monkeypatch):
    uid = client.uid
    real = db.resolve_ftp_suggestion
    won = _race(monkeypatch, "resolve_ftp_suggestion",
                lambda: real(uid, pending, "dismissed") and uid)
    assert _post(client, pending, "dismiss") == "/"
    assert len(won) == 1
    assert _state(uid) == won[0]
    assert _suggestion(pending)["status"] == "dismissed"
    assert importer.training_ftp(uid) == 240.0


@pytest.mark.parametrize("interleaved", (True, False))
@pytest.mark.parametrize("losing", ("dismissed", "rejected", "superseded"))
def test_losing_resolution_preserves_resolved_timestamp(
        client, pending, monkeypatch, losing, interleaved):
    uid = client.uid
    if interleaved:
        won = _race(monkeypatch, "resolve_ftp_suggestion",
                    lambda: _accept(uid, pending))
    else:
        won = [_state(_accept(uid, pending))]
    assert db.resolve_ftp_suggestion(uid, pending, losing) is None
    row = _suggestion(pending)
    assert (row["status"], row["resolved"]) == ("accepted", WON_AT.isoformat())
    assert _state(uid) == won[0]


@pytest.mark.parametrize("decision, loser", [
    ("dismiss", "resolve_ftp_suggestion"), ("use", "set_rider_ftp")])
def test_losing_resolution_does_not_hide_newer_notice(
        client, pending, monkeypatch, decision, loser):
    """A new weekly check lands while an old notice is being answered."""
    uid = client.uid

    def rival():
        assert _weekly_check(uid, proposed=245.0)["suggestion_id"] != pending
        return uid

    won = _race(monkeypatch, loser, rival)
    assert _post(client, pending, decision) == "/"
    assert len(won) == 1
    assert _state(uid) == won[0]
    assert _suggestion(pending)["status"] == "superseded"
    newer = db.latest_ftp_check(uid)
    assert newer["dismissed"] is False
    assert db.pending_ftp_suggestion(uid)["id"] == newer["suggestion_id"]
    assert "Use 245 W" in client.get("/").text


def test_only_the_ftp_writer_can_mark_a_suggestion_accepted(client, pending):
    before = _state(client.uid)
    assert db.resolve_ftp_suggestion(client.uid, pending, "accepted") is None
    assert _state(client.uid) == before
    assert _suggestion(pending)["status"] == "pending"
