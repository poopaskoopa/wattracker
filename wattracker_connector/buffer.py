"""Keep a ride safe when the network is not.

This is why the ride is worth proxying at all rather than just streaming and
hoping. A ride is an hour of the rider's actual effort; a dropped wifi link for
thirty seconds of it must not cost the whole session.

Two halves:

* While a ride is connected, every sample is written to a file on this
  machine as well as sent. Losing the link, the process, or the power does not
  lose what has already been ridden.
* When the link comes back, whatever was buffered is POSTed to
  ``/api/connector/ride``, which runs the identical save chain an in-process
  ride uses. A ride that spanned a reconnect lands as the same row as one that
  did not.

Deliberately plain JSON-lines files rather than a database: they append
cheaply, survive a hard kill mid-write (a torn last line is simply dropped),
and need nothing this package is not already allowed to import.

Each ride has a file of its own, ``ride-<when>-<random>.jsonl``, so that a new
ride cannot touch an earlier one still waiting to be uploaded. The file is
locked for as long as this process may still need it, and the lock goes when
the process does: a file nobody has locked is a ride to upload.
"""
from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import time
import uuid
from typing import Dict, List, Optional, Tuple

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt

from .config import config_dir

log = logging.getLogger(__name__)

# Every ride's file. Also matches ``ride-buffer.jsonl``, the one file of earlier
# versions, so a ride they left behind is uploaded like any other.
_PREFIX, _SUFFIX = "ride-", ".jsonl"
_REJECTED_SUFFIX = ".rejected"

# Matches the server's MAX_BUFFERED_RIDE_SAMPLES. A day of 1 Hz samples, which
# no real ride approaches - a runaway sampler must not fill the disk.
MAX_SAMPLES = 86400

# How many rides may be here, rejected ones included: months of riding, a few
# megabytes in practice and about 130 at worst. None is dropped to make room. A
# ride that starts when there is none goes ahead without this copy, and the
# ride page says so.
MAX_RIDES = 50

# Answers that are about the ride itself, and will be the same next time. Only
# from a wattracker server: a proxy has its own reasons, and may change.
_REJECTED_CODES = (400, 413)
# Answers that any other ride would get now as well.
_TRY_LATER_CODES = (401, 403, 429, 502, 503, 504)

# The byte that is locked. Windows does not let others read what is locked, so
# it is far past the end of any ride.
_LOCK_AT = 1 << 30
# Where files cannot be locked, a ride that has grown this recently may still be
# recorded by another process. It grows by a sample a second, even in a pause.
_QUIET_S = 60.0
# The rides this process recorded, and whether it still holds them.
_ours: Dict[str, bool] = {}

# Ends the file of a ride that is done with but could not be deleted.
_SETTLED = '{"kind": "settled"}'


class TryLater(Exception):
    """The server is not taking rides now, whichever it is offered."""


def _lock(handle) -> Optional[bool]:
    """Lock an open file, without waiting. False if somebody else has it.

    None on a file system without locks.
    """
    try:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            handle.seek(_LOCK_AT)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        return None
    return True


class RideStore:
    """The folder of rides that are being recorded, or wait to be uploaded."""

    def __init__(self, folder: Optional[str] = None) -> None:
        self._folder = folder or config_dir()

    def new_ride(self) -> "RideBuffer":
        """A buffer for one new ride. There is no file until it starts."""
        when = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
        name = f"{_PREFIX}{when}-{uuid.uuid4().hex}{_SUFFIX}"
        return RideBuffer(os.path.join(self._folder, name))

    def has_room(self) -> bool:
        return len(self._paths(_SUFFIX, _REJECTED_SUFFIX)) < MAX_RIDES

    def rides(self) -> "List[RideBuffer]":
        """Every ride here, oldest first, the one being recorded included."""
        found = [RideBuffer(path) for path in self._paths(_SUFFIX)]
        return sorted(found, key=lambda ride: (ride.started_at, ride.path))

    def _paths(self, *suffixes: str) -> List[str]:
        try:
            names = os.listdir(self._folder)
        except OSError:
            log.warning("could not list the buffered rides", exc_info=True)
            return []
        return [os.path.join(self._folder, name) for name in names
                if name.startswith(_PREFIX) and name.endswith(suffixes)]


class RideBuffer:
    """Append-only record of one ride."""

    def __init__(self, path: str) -> None:
        self._path = path
        self._count = 0
        self._open = False
        self._held = None  # the open file that has the lock
        # Why the server will never take this ride, if it said so.
        self.rejected: Optional[str] = None

    @property
    def path(self) -> str:
        return self._path

    @property
    def count(self) -> int:
        """How many samples this ride has recorded.

        Doubles as the sample's index on the wire: sample ``n`` is the
        ``n``-th one appended, and the server quotes the last index it saw
        when asking for what it missed.
        """
        return self._count

    @property
    def recording(self) -> bool:
        """True while a ride is being written into this buffer."""
        return self._open

    @property
    def held(self) -> bool:
        return self._held is not None

    @property
    def started_at(self) -> str:
        """When the ride began, by the server's clock. "" if it is not known."""
        try:
            with open(
                self._path, "r", encoding="utf-8", errors="replace"
            ) as handle:
                header = _header(handle.readline())
        except OSError:
            header = None
        return str((header or {}).get("started_at") or "")

    def hold(self) -> bool:
        """Lock the ride's file. False if it is gone or somebody else has it."""
        if self._held is not None:
            return True
        try:
            handle = open(self._path, "r+b")
        except OSError:
            return False
        locked = _lock(handle)
        if locked is None:
            locked = self._is_quiet()
        # It may have been uploaded and deleted since it was opened.
        if not locked or not os.path.exists(self._path):
            handle.close()
            return False
        self._held = handle
        return True

    def _is_quiet(self) -> bool:
        """Without locks: is nobody using this ride, as far as can be told?"""
        if self._path in _ours:
            return not _ours[self._path]
        with contextlib.suppress(OSError):
            return time.time() - os.path.getmtime(self._path) >= _QUIET_S
        return False

    def let_go(self) -> None:
        """Whoever finds the ride may upload it from here on."""
        held, self._held = self._held, None
        if held is None:
            return
        if self._path in _ours:
            _ours[self._path] = False
        if fcntl is None:
            # Windows takes its time to unlock what was merely closed.
            with contextlib.suppress(OSError):
                held.seek(_LOCK_AT)
                msvcrt.locking(held.fileno(), msvcrt.LK_UNLCK, 1)
        held.close()

    def start(self, started_at: str, name: str, ftp: float,
              workout_id: Optional[int]) -> None:
        """Begin the ride. Never overwrites a file that exists."""
        header = {
            "kind": "start", "started_at": started_at, "name": name,
            "ftp": float(ftp), "workout_id": workout_id,
        }
        self._count = 0
        try:
            os.close(os.open(
                self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except OSError:
            log.warning("could not create the ride buffer at %s", self._path,
                        exc_info=True)
            return
        try:
            _ours[self._path] = False
            self.hold()
            _ours[self._path] = True
            with open(self._path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(header) + "\n")
            self._open = True
        except OSError:
            log.warning("could not write the ride buffer at %s", self._path,
                        exc_info=True)
            self.discard()

    def append(self, power=None, cadence=None, hr=None) -> Optional[int]:
        """Record one sample. Returns its index, or None if it was not stored.

        The index is what makes a reconnect exact rather than approximate: the
        server remembers the last index it received and asks for everything
        after it, so a drop costs no samples and replays none twice.
        """
        if not self._open or self._count >= MAX_SAMPLES:
            return None
        try:
            with open(self._path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps([power, cadence, hr]) + "\n")
        except OSError:
            log.debug("could not append to the ride buffer", exc_info=True)
            return None
        index = self._count
        self._count += 1
        return index

    def finish(self, hold: bool = False) -> None:
        """Stop recording. With ``hold`` the ride is not to be uploaded yet."""
        if self._open:
            self._open = False
            if not hold:
                self.let_go()

    def discard(self) -> None:
        self._open = False
        self._count = 0
        self.let_go()  # first, or Windows would not delete it
        try:
            os.unlink(self._path)
        except FileNotFoundError:
            pass
        except OSError:
            # Windows, and somebody has it open. Mark it, so that it is deleted
            # rather than uploaded when it is next found.
            log.warning("could not delete %s yet", self._path, exc_info=True)
            with contextlib.suppress(OSError):
                with open(self._path, "a", encoding="utf-8") as handle:
                    handle.write("\n" + _SETTLED + "\n")

    def set_aside(self, reason: str) -> None:
        """Keep a ride that can never be uploaded, out of the others' way."""
        self.rejected = reason
        self.let_go()  # first, or Windows would not rename it
        # Its own name can come again: that of earlier versions never changes.
        target = f"{self._path}.{uuid.uuid4().hex[:8]}{_REJECTED_SUFFIX}"
        try:
            os.replace(self._path, target)
            log.error("a buffered ride cannot be uploaded (%s); keeping it "
                      "as %s", reason, target)
        except OSError:
            log.warning("could not set %s aside", self._path, exc_info=True)

    def samples_from(self, index: int) -> List[list]:
        """The ``[power, cadence, hr]`` rows recorded at or after ``index``.

        What the server replays into its RideController after a reconnect, so
        the seconds ridden while the link was down land in the activity in
        order rather than as a hole. Read back off disk rather than kept in
        memory: the file is already the authoritative copy, and a second one
        would only be a chance for the two to disagree.
        """
        try:
            _start, rows = self._read()
        except OSError:
            return []
        return rows[max(0, int(index)):]

    def _read(self) -> "Tuple[Optional[Dict], List[list]]":
        """The header, or None if it is unusable, and every recorded sample.

        Skips torn lines, and bytes that are not text: a power cut can leave
        either, and one bad ride must not keep the others from uploading.
        """
        with open(
            self._path, "r", encoding="utf-8", errors="replace"
        ) as handle:
            lines = handle.read().splitlines()
        rows: List[list] = []
        if _SETTLED in lines:
            return None, rows
        for line in lines[1:]:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, list) and len(row) == 3:
                rows.append(row)
        return _header(lines[0]) if lines else None, rows

    def load(self) -> Optional[Dict]:
        """Read a buffered ride back, or None if there is nothing usable.

        A torn final line - the process was killed mid-write - is dropped
        rather than failing the whole ride: one lost second beats one lost
        hour.
        """
        try:
            header, rows = self._read()
        except OSError:
            return None
        if header is None or not rows:
            return None
        return _payload(header, rows)


def _header(line: str) -> Optional[Dict]:
    """The ride's identity line, or None if that is not what it is."""
    try:
        header = json.loads(line)
    except ValueError:
        return None
    if not isinstance(header, dict) or header.get("kind") != "start":
        return None
    return header


def _payload(header: Dict, rows: List[list]) -> Dict:
    return {
        "started_at": header.get("started_at"),
        "name": header.get("name") or "Ride",
        "ftp": header.get("ftp") or 0.0,
        "workout_id": header.get("workout_id"),
        "duration_s": len(rows),
        "samples": {
            "power": [row[0] or 0 for row in rows],
            "cadence": [row[1] for row in rows],
            "heartrate": [row[2] for row in rows],
        },
    }


def _no_redirect_opener():
    """An opener that refuses to follow redirects, so the token stays put.

    urllib replays every header on a redirect - ``Authorization`` included -
    and does not care whether the new location is even the same host, so a
    server answering this POST with a 302 elsewhere harvests the device token
    in plaintext. The paired server has no legitimate reason to redirect an API
    POST, so a 3xx surfaces as an HTTPError instead: that is a retryable code,
    which means the buffered ride is kept rather than discarded.
    """
    import urllib.request

    class _Refuse(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    return urllib.request.build_opener(_Refuse)


def _is_ours(answer) -> bool:
    """Whether a wattracker server wrote this error, and not a proxy."""
    try:
        body = json.loads(answer.read(4096).decode("utf-8"))
    except Exception:
        return False
    return isinstance(body, dict) and isinstance(body.get("error"), str)


def upload_pending(server_url: str, token: str,
                   buffer: RideBuffer) -> Optional[int]:
    """POST one buffered ride, if nobody is using it. Returns the activity id.

    Synchronous, and called from a thread: it is one blocking urllib request
    for each ride, and stdlib urllib keeps the connector free of a second HTTP
    dependency alongside websockets.

    The buffer is discarded only on a definite answer - a stored ride or a
    recognised duplicate. Anything else (network error, 5xx) leaves it in
    place to be retried on the next reconnect, because the alternative is
    throwing away a ride to tidy up a file. A ride the server will never take
    is set aside. Raises ``TryLater`` if offering another ride is no use.

    Killed before the buffer is discarded, it uploads the ride again. What it
    sends is the same each time, so the server recognises it.
    """
    with contextlib.suppress(OSError):
        about = os.stat(buffer.path)
        if not about.st_size and time.time() - about.st_mtime < _QUIET_S:
            return None  # just created, and about to be locked
    if not buffer.hold():
        return None  # still being recorded, or uploaded by another process
    try:
        return _upload(server_url, token, buffer)
    finally:
        buffer.let_go()


def _upload(server_url: str, token: str, buffer: RideBuffer) -> Optional[int]:
    try:
        header, rows = buffer._read()
    except OSError as exc:
        log.warning("could not read a buffered ride (%s); will retry", exc)
        return None
    if not rows:
        buffer.discard()  # it has no second to keep, or is done with
        return None
    if header is None:
        buffer.set_aside("its first line is damaged")
        return None

    import urllib.error
    import urllib.request

    payload = json.dumps(_payload(header, rows)).encode("utf-8")
    request = urllib.request.Request(
        server_url.rstrip("/") + "/api/connector/ride",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
        method="POST",
    )
    try:
        with _no_redirect_opener().open(request, timeout=60) as response:
            body = json.loads(response.read().decode("utf-8"))
        if not isinstance(body, dict) or "activity_id" not in body:
            raise ValueError("that was not a wattracker server's answer")
    except urllib.error.HTTPError as exc:
        if exc.code in _REJECTED_CODES and _is_ours(exc):
            # A malformed payload will not become valid by being retried.
            buffer.set_aside(f"the server rejected it, HTTP {exc.code}")
            return None
        log.warning("could not upload the buffered ride (%s); will retry",
                    exc.code)
        if exc.code in _TRY_LATER_CODES:
            raise TryLater(f"HTTP {exc.code}") from exc
        return None
    except Exception as exc:
        log.warning("could not upload the buffered ride (%s); will retry", exc)
        return None

    activity_id = body["activity_id"]
    log.info(
        "uploaded buffered ride -> activity %s%s",
        activity_id, " (already stored)" if body.get("duplicate") else "",
    )
    buffer.discard()
    return activity_id
