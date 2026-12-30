#!/usr/bin/python3
"""Keep the locally built macOS app up to date with ``main``.

    scripts/macos_auto_update.py install --installed-commit <sha>
    scripts/macos_auto_update.py status
    scripts/macos_auto_update.py run-now
    scripts/macos_auto_update.py uninstall

``install`` copies this file under ``~/Library/Application Support`` and loads
a LaunchAgent that runs the copy at login and every 30 minutes. A run fetches
``main``, and when its desktop code changed and its CI is green, builds and
signs the app from a private clone and exchanges it with the installed one. It
never quits Wattracker: while the app or a server is open it waits.

Trust: whatever is on ``main`` of the pinned repository with green checks runs
on this Mac as this user. Nothing else is trusted: no other remote or branch,
no user git, pip or shell configuration, and no path that another account can
write to. See docs/macos-packaging.md, "Automatic local updates".

Standard library only, and Python 3.9 compatible: the agent runs under
/usr/bin/python3, which does not disappear when a uv interpreter is removed.
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import datetime as dt
import errno
import fcntl
import http.client
import json
import logging
import logging.handlers
import os
from pathlib import Path
import platform
import plistlib
import pwd
import re
import secrets
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import time
import urllib.parse
import urllib.request

REPO_ID = 1306599484
ORIGIN_URL = "https://github.com/poopaskoopa/wattracker.git"
# By repository id, not name: were the account ever renamed and its old name
# taken by someone else, their commits would have no check runs here.
CHECKS_URL = "https://api.github.com/repositories/%d/commits/%s/check-runs"
MAIN_REF = "refs/remotes/origin/main"
SELF_PATH = "scripts/macos_auto_update.py"

BUNDLE_ID = "com.wattracker.wattracker"
LABEL = "com.wattracker.auto-update"
INTERVAL_S = 30 * 60
AGENT_PYTHON = "/usr/bin/python3"
SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"

REQUIRED_CHECKS = ("tests", "package-unsigned")
# Deploy and monitoring jobs. They say nothing about whether the commit is
# sound, and an iOS upload can wait days for an approval.
IGNORED_CHECKS = frozenset({
    "publish", "publish-preview", "plan", "archive-export-upload", "notify",
    "sign", "verify", "release", "check-ranges", "check-drift",
})
GITHUB_ACTIONS_APP_ID = 15368

RELEVANT_PREFIXES = ("wattracker/", "packaging/")
RELEVANT_FILES = ("pyproject.toml",)
# Modules the desktop app never imports, so never freezes. A test recomputes
# the import graph and fails when one of these becomes reachable. Anything new
# counts as desktop code until it is listed.
CLOUD_SERVER_ONLY = frozenset(
    "wattracker/cloud/%s.py" % name for name in (
        "admin", "api", "budget_hook", "build_info", "edits", "limits",
        "runtime", "storage", "wipe",
    )
)

MAX_ATTEMPTS = 3
RETRY_DELAY_S = 3600  # Doubles with each failure.
BUILD_TIMEOUT_S = 90 * 60
BUILD_POLL_S = 2
LATE_START_S = 45
BUILD_FREE_BYTES = 8 << 30
BACKUP_SPARE_BYTES = 2 << 30
BACKUPS_KEPT = 2
STALL_NOTICE_S = 3 * 24 * 3600

_SHA = re.compile(r"[0-9a-f]{40}")
_SCHEMA = re.compile(rb"^SCHEMA_VERSION\s*=\s*(\d+)\s*(?:#.*)?$", re.MULTILINE)
_BACKUP = re.compile(r"auto-update-\d{8}-\d{6}-schema\w+-to-\w+\.db")
_BACKUP_PARTIAL = re.compile(_BACKUP.pattern + r"\.partial(?:-journal)?")
_APP_PROCESS = re.compile(
    r"/wattracker\.app/Contents/MacOS/wattracker(?=\s|$)", re.IGNORECASE)
_SERVER_PROCESS = re.compile(
    r"\s-m\s+wattracker(?=\s|$)"
    r"|python[\d.]*\s+(?:-\S+\s+)*\S*/bin/wattracker(?=\s|$)", re.IGNORECASE)

log = logging.getLogger("wattracker-updater")


class Busy(Exception):
    """Wattracker is in use. Not a failure: the next run tries again."""


class Retry(Exception):
    """Not possible yet (offline, CI still running). The next run tries again."""


class Held(Exception):
    """This commit will not be installed without a person or a newer commit."""


class Failed(Exception):
    """An attempt went wrong. Retried a limited number of times per commit."""


class GitError(Exception):
    pass


class Terminated(BaseException):
    """launchd asked the run to stop (logout, shutdown, uninstall)."""


class Paths:
    def __init__(self, home):
        # Resolved, because the smoke test's processes show their real path.
        home = Path(os.path.realpath(home))
        self.root = home / "Library" / "Application Support" / "wattracker-updater"
        self.script = self.root / "bin" / "macos_auto_update.py"
        self.repo = self.root / "repo"
        self.staging = self.root / "staging"
        self.previous = self.root / "previous"
        self.tmp = self.root / "tmp"
        self.config = self.root / "config.json"
        self.state = self.root / "state.json"
        self.lock = self.root / "lock"
        self.retry = self.root / "retry-requested"
        self.log = self.root / "updater.log"
        self.build_log = self.root / "build.log"
        self.agent_err = self.root / "launchd.log"
        self.built_app = self.repo / "dist" / "wattracker.app"
        self.plist = home / "Library" / "LaunchAgents" / (LABEL + ".plist")
        self.data = home / ".wattracker"

    def created(self):
        """Everything this program creates in ``root``."""
        logs = [Path("%s%s" % (p, s)) for p in (self.log, self.build_log, self.agent_err)
                for s in ("", ".1", ".2")]
        return [self.script.parent, self.repo, self.staging, self.previous, self.tmp,
                self.config, self.state, self.retry, *logs, self.lock]


def home_dir():
    # Not $HOME: the account's own record cannot be redirected by a variable.
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


# --- files --------------------------------------------------------------


def private_dir(path):
    """Create or check an owner-only directory; refuse a planted link."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    found = os.lstat(path)
    if not stat.S_ISDIR(found.st_mode) or found.st_uid != os.getuid():
        raise Held("%s is not a directory owned by this user" % path)
    os.chmod(path, 0o700)


def write_private(path, data):
    """Replace ``path`` in one step, readable only by this user."""
    temp = path.with_name(".%s.%s" % (path.name, secrets.token_hex(4)))
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def write_json(path, value):
    write_private(path, json.dumps(value, indent=2, sort_keys=True).encode() + b"\n")


def read_json(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError("%s does not hold an object" % path)
    return value


def remove(path):
    """Delete a path this program created. Links are unlinked, not followed."""
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()


def not_shared(path):
    """Refuse a path that every account on this Mac can write to."""
    if os.stat(path).st_mode & stat.S_IWOTH:
        raise Held("%s is writable by every account" % path)


def exchange(first, second):
    """Swap two paths in one atomic step, so an app is always installed."""
    libc = ctypes.CDLL(None, use_errno=True)
    swap = 0x2  # RENAME_SWAP
    if libc.renamex_np(os.fsencode(first), os.fsencode(second), ctypes.c_uint(swap)):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(first))


@contextlib.contextmanager
def single_instance(paths, wait=0):
    fd = os.open(paths.lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Busy("another update run is in progress") from None
                time.sleep(0.5)
        yield
    finally:
        os.close(fd)


# --- processes ----------------------------------------------------------


def child_env(paths, **extra):
    """The whole environment of git and of the build. Nothing is inherited, so
    no shell, pip or git setting of the user reaches them."""
    user = pwd.getpwuid(os.getuid()).pw_name
    env = {
        "HOME": str(home_dir()), "USER": user, "LOGNAME": user,
        "PATH": SYSTEM_PATH, "TMPDIR": str(paths.tmp), "LC_ALL": "en_US.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/usr/bin/false",
        "PIP_CONFIG_FILE": os.devnull, "PIP_NO_INPUT": "1", "PYTHONNOUSERSITE": "1",
    }
    env.update(extra)
    return env


def capture(command, **options):
    return subprocess.run(
        [str(part) for part in command], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)


def text(output):
    return output.decode("utf-8", "replace").strip()


def list_processes():
    """[(pid, command line)] for every process on the Mac."""
    try:
        result = capture(["/bin/ps", "-axww", "-o", "pid=,command="], timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        raise Busy("cannot list running processes") from None
    lines = [line.strip().partition(" ") for line in text(result.stdout).splitlines()]
    found = [(int(pid), command.strip()) for pid, _, command in lines if pid.isdigit()]
    if result.returncode or not found:
        raise Busy("cannot list running processes")
    return found


def _own_build(paths, command):
    # The smoke test launches the app it just built. Only that copy, inside
    # the updater's own clone, is not the rider's.
    return command.startswith(str(paths.built_app) + "/")


def running(paths, app_only=False):
    """A description of a running Wattracker, or None."""
    for pid, command in list_processes():
        if pid == os.getpid() or _own_build(paths, command):
            continue
        if _APP_PROCESS.search(command):
            return "Wattracker is open (pid %d)" % pid
        if not app_only and _SERVER_PROCESS.search(command):
            return "a Wattracker server is running (pid %d)" % pid
    return None


def require_idle(paths):
    reason = running(paths)
    if reason:
        raise Busy(reason)


def _stop_build(paths, process):
    """Stop the build this run started, and the smoke-test app it launched."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, sig)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=5)
    # `open` starts the smoke-test app outside the build's process group.
    with contextlib.suppress(Busy):
        for pid, command in list_processes():
            if _own_build(paths, command):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)


def run_build(paths, command, env):
    """Run the build, giving up as soon as Wattracker is opened."""
    if paths.build_log.exists():
        os.replace(paths.build_log, str(paths.build_log) + ".1")
    deadline = time.monotonic() + BUILD_TIMEOUT_S
    with open(paths.build_log, "wb") as output:
        process = subprocess.Popen(
            [str(part) for part in command], cwd=str(paths.repo), env=env,
            stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
            start_new_session=True, umask=0o022)
        try:
            while True:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    code = process.wait(timeout=BUILD_POLL_S)
                    break
                require_idle(paths)
                if time.monotonic() > deadline:
                    raise Failed("the build took longer than %d minutes" % (BUILD_TIMEOUT_S // 60))
        except BaseException:
            _stop_build(paths, process)
            raise
    # Opening the app can also break the smoke test before the poll sees it.
    require_idle(paths)
    if code:
        raise Failed("the build failed (exit %d); see %s" % (code, paths.build_log))


# --- git ----------------------------------------------------------------


def git(paths, *arguments, timeout=600):
    command = [
        "/usr/bin/git", "-C", str(paths.repo),
        "-c", "credential.helper=", "-c", "core.hooksPath=" + os.devnull,
        "-c", "core.fsmonitor=false", "-c", "http.followRedirects=false",
        "-c", "protocol.allow=never", "-c", "protocol.%s.allow=always"
        % urllib.parse.urlsplit(ORIGIN_URL).scheme,
        "-c", "gc.auto=0", *arguments,
    ]
    try:
        result = capture(command, env=child_env(paths), umask=0o022, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise GitError("git %s timed out" % arguments[0]) from None
    if result.returncode:
        raise GitError("git %s: %s" % (arguments[0], text(result.stderr)[-500:]))
    return result.stdout


def fetch_main(paths):
    """Fetch only ``main`` from the pinned URL and return its commit."""
    paths.repo.mkdir(mode=0o700, exist_ok=True)
    try:
        # init is a no-op on an existing repository. No remote is configured:
        # the URL comes from this file each time, not from .git/config.
        git(paths, "init", "--quiet")
        # git also brings the version tags on main, which name the build.
        git(paths, "fetch", "--quiet", "--no-write-fetch-head", ORIGIN_URL,
            "+refs/heads/main:" + MAIN_REF)
        commit = text(git(paths, "rev-parse", "--verify", MAIN_REF + "^{commit}"))
    except GitError as exc:
        if ".lock" in str(exc) or "not a git repository" in str(exc):
            remove(paths.repo)  # Left by a killed run. The next run starts over.
        raise Retry("cannot fetch main: %s" % exc) from None
    if not _SHA.fullmatch(commit):
        raise Retry("git returned an unexpected commit name")
    return commit


def is_ancestor(paths, older, newer):
    try:
        git(paths, "merge-base", "--is-ancestor", older, newer)
        return True
    except GitError:
        return False


def file_at(paths, commit, name):
    try:
        return git(paths, "cat-file", "blob", "%s:%s" % (commit, name))
    except GitError:
        return None


def relevant(names):
    """The changed files that can alter the desktop app."""
    return [name for name in names
            if name in RELEVANT_FILES
            or (name.startswith(RELEVANT_PREFIXES) and name not in CLOUD_SERVER_ONLY)]


def changed_files(paths, older, newer):
    output = git(paths, "diff", "--no-renames", "--name-only", "-z", older, newer, "--")
    return [os.fsdecode(name) for name in output.split(b"\0") if name]


def schema_version(paths, commit):
    found = _SCHEMA.findall(file_at(paths, commit, "wattracker/db.py") or b"")
    return int(found[0]) if len(found) == 1 else None


# --- CI -----------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args):
        return None


def fetch_checks(commit):
    """All latest check runs of a commit, from GitHub's public API."""
    opener = urllib.request.build_opener(_NoRedirect)
    runs = []
    for page in range(1, 11):
        request = urllib.request.Request(
            (CHECKS_URL % (REPO_ID, commit)) + "?filter=latest&per_page=100&page=%d" % page,
            headers={"Accept": "application/vnd.github+json", "User-Agent": "auto-update"})
        try:
            with opener.open(request, timeout=30) as response:
                body = json.loads(response.read(8 << 20))
            found, total = body["check_runs"], body["total_count"]
            runs += found
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as exc:
            raise Retry("cannot read the GitHub checks: %s" % exc) from None
        if len(runs) >= total:
            return runs
        if not found:
            break
    raise Retry("GitHub returned an incomplete list of checks")


def judge_checks(runs, commit):
    """Return if the commit is good; raise Retry or Held otherwise."""
    passed = set()
    unfinished, bad = [], []
    for run in runs:
        name = run.get("name")
        required = name in REQUIRED_CHECKS
        if run.get("head_sha") != commit:
            raise Retry("GitHub returned checks for another commit")
        if (run.get("app") or {}).get("id") != GITHUB_ACTIONS_APP_ID:
            continue  # Another app must not be able to vouch for a commit.
        if name in IGNORED_CHECKS:
            continue
        if run.get("status") != "completed":
            unfinished.append(name)
        elif run.get("conclusion") == "success":
            passed.add(name)
        elif required or run.get("conclusion") not in ("skipped", "neutral", "cancelled"):
            bad.append("%s (%s)" % (name, run.get("conclusion")))
    if bad:
        raise Held("GitHub checks did not pass: " + ", ".join(sorted(bad)))
    missing = [name for name in REQUIRED_CHECKS if name not in passed]
    if unfinished or missing:
        raise Retry("waiting for GitHub checks: "
                    + ", ".join(sorted(set(map(str, unfinished + missing)))))


# --- bundles ------------------------------------------------------------


def codesign(*arguments):
    return capture(["/usr/bin/codesign", *arguments], timeout=600)


def signature(app):
    """(identifier, team, designated requirement) of a certificate-signed app."""
    shown = codesign("--display", "--verbose=4", app)
    fields = dict(line.split("=", 1) for line in text(shown.stderr).splitlines() if "=" in line)
    team = fields.get("TeamIdentifier", "")
    if shown.returncode or fields.get("Signature") == "adhoc" or not re.fullmatch(r"[A-Z0-9]{10}", team):
        raise Held("%s is not signed with a developer certificate" % app)
    shown = codesign("--display", "--requirements", "-", app)
    rule = [line[len("designated => "):] for line in text(shown.stdout).splitlines()
            if line.startswith("designated => ")]
    if shown.returncode or len(rule) != 1:
        raise Held("%s has no single designated requirement" % app)
    return fields.get("Identifier"), team, rule[0]


def check_arm64(binary):
    with open(binary, "rb") as source:
        head = source.read(8)
    # A 64-bit Mach-O for exactly arm64; not Intel, not universal.
    if head != b"\xcf\xfa\xed\xfe\x0c\x00\x00\x01":
        raise Held("%s is not an arm64 executable" % binary)


def check_replacement(new, installed):
    """The new app must be, to macOS, the same app as the installed one."""
    verified = codesign("--verify", "--deep", "--strict", new)
    if verified.returncode:
        raise Failed("the new app's signature is not valid: %s" % text(verified.stderr)[-300:])
    old_id, old_team, old_rule = signature(installed)
    new_id, new_team, _ = signature(new)
    if (new_id, new_team) != (old_id, old_team) or new_id != BUNDLE_ID:
        raise Held("the new app's bundle or Team ID differs from the installed app")
    # Keychain grants are bound to this requirement. An app that fails it would
    # ask for the login password again.
    if codesign("--verify", "-R=" + old_rule, new).returncode:
        raise Held("the new app does not meet the installed app's signing requirement")
    with open(new / "Contents" / "Info.plist", "rb") as source:
        info = plistlib.load(source)
    name = info.get("CFBundleExecutable")
    if info.get("CFBundleIdentifier") != BUNDLE_ID or not isinstance(name, str) or "/" in name:
        raise Held("the new app's Info.plist is not Wattracker's")
    check_arm64(new / "Contents" / "MacOS" / name)


def check_app_path(paths, app):
    """The installed app must be a real bundle that can be exchanged."""
    if not app.is_absolute() or app.name.lower() != "wattracker.app":
        raise Held("%s is not a Wattracker.app path" % app)
    if app.is_symlink() or not app.is_dir():
        raise Held("Wattracker is not installed at %s" % app)
    not_shared(app.parent)
    not_shared(app)
    if os.stat(app).st_dev != os.stat(paths.root).st_dev:
        raise Held("%s is on another volume than %s" % (app, paths.root))


def check_build_python(python):
    """The build interpreter must be a native arm64 Python 3.12 or newer."""
    if not python.is_absolute() or not python.is_file():
        raise Held("the build Python %s does not exist" % python)
    real = python.resolve()
    not_shared(real)
    not_shared(real.parent)
    check_arm64(real)
    probe = capture([python, "-I", "-c", "import sys, platform; "
                     "print(platform.machine(), sys.version_info >= (3, 12))"], timeout=60)
    if probe.returncode or text(probe.stdout) != "arm64 True":
        raise Held("the build Python %s is not arm64 Python 3.12 or newer" % python)


# --- database -----------------------------------------------------------


def database_mark(database):
    """Changes whenever the app writes to the database."""
    mark = []
    for suffix in ("", "-wal"):
        try:
            found = os.stat(str(database) + suffix)
            mark.append((found.st_size, found.st_mtime_ns) if found.st_size or not suffix else None)
        except FileNotFoundError:
            mark.append(None)
    return mark


def open_read_only(path, **options):
    query = urllib.parse.urlencode(dict(mode="ro", **options))
    return contextlib.closing(sqlite3.connect(
        "file:%s?%s" % (urllib.parse.quote(str(path)), query), uri=True, timeout=10))


def _regular_files(folder, pattern):
    """Names in ``folder`` that only this program gives, oldest first."""
    return sorted(name for name in os.listdir(folder) if pattern.fullmatch(name)
                  and stat.S_ISREG(os.lstat(folder / name).st_mode))


def back_up(paths, old_schema, new_schema):
    """Take and verify a copy of the live database, then drop our oldest ones."""
    database = paths.data / "wattracker.db"
    folder = paths.data / "backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    found = os.lstat(folder)
    if not stat.S_ISDIR(found.st_mode) or found.st_uid != os.getuid():
        raise Failed("%s is not a directory owned by this user" % folder)
    for name in _regular_files(folder, _BACKUP_PARTIAL):
        os.unlink(folder / name)  # Left by a killed run; single_instance is held.
    need = sum(size for size, _ in filter(None, database_mark(database))) + BACKUP_SPARE_BYTES
    if shutil.disk_usage(folder).free < need:
        raise Held("not enough free disk space to back up the database")
    name = "auto-update-%s-schema%s-to-%s.db" % (
        time.strftime("%Y%m%d-%H%M%S", time.gmtime()), old_schema, new_schema)
    partial = folder / (name + ".partial")
    os.close(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
    last = [0.0]

    def pause(*_progress):
        if time.monotonic() - last[0] > BUILD_POLL_S:
            last[0] = time.monotonic()
            require_idle(paths)

    try:
        with open_read_only(database) as source:
            facts = [source.execute(query).fetchone() for query in
                     ("PRAGMA user_version", "SELECT count(*) FROM sqlite_master")]
            with contextlib.closing(sqlite3.connect(str(partial))) as target:
                source.backup(target, pages=4096, progress=pause)
        # immutable: no -wal or -shm file appears beside the copy.
        with open_read_only(partial, immutable=1) as copy:
            copied = [copy.execute(query).fetchone() for query in
                      ("PRAGMA user_version", "SELECT count(*) FROM sqlite_master")]
            if copied != facts or copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise Failed("the database backup did not verify")
        require_idle(paths)
        os.rename(partial, folder / name)
    except sqlite3.Error as exc:
        raise Failed("the database backup failed: %s" % exc) from None
    finally:
        remove(partial)
        remove(Path(str(partial) + "-journal"))
    for old in _regular_files(folder, _BACKUP)[:-BACKUPS_KEPT]:
        os.unlink(folder / old)
    log.info("backed up the database to %s", folder / name)


def protect_database(paths, installed, target):
    """Back up the database if needed; return its mark, for a last check."""
    database = paths.data / "wattracker.db"
    if not database.is_file():
        return None
    new = schema_version(paths, target)
    old = schema_version(paths, installed)
    mark = database_mark(database)
    try:
        with open_read_only(database) as source:
            stored = source.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.Error as exc:
        raise Failed("cannot read the database: %s" % exc) from None
    if new is not None and stored > new:
        raise Held("the database is schema v%d but this commit only knows v%d" % (stored, new))
    if new is None or old != new:
        back_up(paths, old, new)
    if database_mark(database) != mark:
        raise Busy("the database changed during the update")
    return mark


# --- the exchange -------------------------------------------------------


@contextlib.contextmanager
def desktop_lock(paths):
    """Hold the app's own desktop.lock (a QLockFile), so that a copy started
    during the exchange stops before it opens the database.

    Qt will not remove a lock whose file another process has flocked, whatever
    the file says. Its contents only matter after a crash: the name matches no
    process, so Qt then treats the file as stale and the app starts normally.
    """
    if not paths.data.is_dir():
        yield
        return
    path = paths.data / "desktop.lock"
    temp = paths.data / (".desktop.lock.%s" % secrets.token_hex(8))
    fd = os.open(temp, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    created = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.write(fd, b"%d\nwattracker-updater\n\n" % os.getpid())
            # Linked into place complete and locked, never empty.
            os.link(temp, path)
            created = True
        except FileExistsError:
            os.close(fd)
            fd = -1
            try:
                fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise Busy("Wattracker holds its desktop lock") from None
            # Left by a crash. Qt cleans it up; holding it is enough here.
            if not _same_file(fd, path):
                raise Busy("the desktop lock changed hands") from None
        finally:
            os.unlink(temp)
        yield
    finally:
        if created and _same_file(fd, path):
            os.unlink(path)
        if fd >= 0:
            os.close(fd)


def _same_file(fd, path):
    try:
        return os.path.samestat(os.fstat(fd), os.lstat(path))
    except FileNotFoundError:
        return False


@contextlib.contextmanager
def uninterrupted():
    """Delay SIGTERM, so a logout cannot land between two halves of a change."""
    before = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, before)


def replace_app(paths, app, staged, database_was):
    """Exchange the staged and the installed app. ``staged`` then holds the old
    one. On any problem the old app is back in place."""
    with desktop_lock(paths):
        require_idle(paths)
        database = paths.data / "wattracker.db"
        if database_was is not None and database_mark(database) != database_was:
            raise Busy("the database changed during the update")
        try:
            exchange(staged, app)
        except OSError as exc:
            if exc.errno in (errno.EPERM, errno.EACCES):
                raise Held(
                    "macOS refused to change %s. Allow python3 under System Settings > "
                    "Privacy & Security > App Management, then use run-now" % app) from None
            raise Failed("could not exchange the apps: %s" % exc) from None
        try:
            if codesign("--verify", "--strict", app).returncode:
                raise Failed("the app did not verify after the exchange")
        except BaseException:
            try:
                exchange(staged, app)
            except OSError as exc:
                rescue = paths.root / ("rescue-" + secrets.token_hex(4))
                os.rename(paths.staging, rescue)
                raise Held("could not put the old app back (%s); it is in %s" % (exc, rescue)) from None
            raise
        # Something may have launched the old copy between the check and the
        # exchange, and be loading a mix of both. It stops at the lock.
        deadline = time.monotonic() + LATE_START_S
        with contextlib.suppress(Busy):
            while running(paths, app_only=True) and time.monotonic() < deadline:
                log.warning("Wattracker was opened during the exchange; holding its lock")
                time.sleep(1)


# --- one run ------------------------------------------------------------


def notify(message):
    script = ["-e", "on run argv",
              "-e", 'display notification (item 1 of argv) with title "Wattracker updates"',
              "-e", "end run"]
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        capture(["/usr/bin/osascript", *script, message], timeout=30)


def notify_once(state, commit, message):
    seen = state.setdefault("notified", [])
    if commit not in seen:
        state["notified"] = (seen + [commit])[-20:]
        notify(message)


def refresh_self(paths, commit):
    """Replace the installed copy of this file with the one from ``commit``."""
    new = file_at(paths, commit, SELF_PATH)
    if new is None or new == paths.script.read_bytes():
        return False
    trial = paths.tmp / "macos_auto_update.py"
    write_private(trial, new)
    # A copy that cannot start could never replace itself again.
    result = capture([AGENT_PYTHON, "-I", "-B", trial, "self-check"], timeout=60)
    if result.returncode or text(result.stdout) != "ok":
        raise Held("the new updater does not start: %s" % text(result.stderr)[-300:])
    write_private(paths.script, new)
    return True


def build(paths, config, commit):
    git(paths, "checkout", "--quiet", "--force", "--detach", commit)
    git(paths, "clean", "-ffdxq")
    env = child_env(
        paths, WATTRACKER_BUILD_PYTHON=config["build_python"],
        WATTRACKER_BUILD_SKIP_TESTS="1", WATTRACKER_BUILD_SKIP_DMG="1")
    run_build(paths, ["/bin/bash", paths.repo / "packaging" / "build-macos.sh"], env)


def update(paths, config, state, commit):
    app = Path(config["app"])
    installed = state["installed_commit"]
    check_app_path(paths, app)
    check_build_python(Path(config["build_python"]))
    signature(app)
    if shutil.disk_usage(paths.root).free < BUILD_FREE_BYTES:
        raise Held("not enough free disk space to build (%d GB needed)" % (BUILD_FREE_BYTES >> 30))
    attempts = state.get("attempts") or {}
    count = attempts.get("count", 0) if attempts.get("commit") == commit else 0
    if count >= MAX_ATTEMPTS:
        raise Held("gave up on this commit: %s" % attempts.get("error", "interrupted"))
    since = time.time() - attempts.get("at", 0)
    if count and 0 <= since < RETRY_DELAY_S * 2 ** (count - 1):
        raise Retry("the last attempt failed: %s" % attempts.get("error", "interrupted"))

    # Counted before it starts, so that a crash is counted too.
    state["attempts"] = {"commit": commit, "count": count + 1, "at": time.time()}
    write_json(paths.state, state)
    try:
        log.info("building %s", commit)
        build(paths, config, commit)
        remove(paths.staging)
        private_dir(paths.staging)
        staged = paths.staging / app.name
        os.rename(paths.built_app, staged)
        check_replacement(staged, app)
        database_was = protect_database(paths, installed, commit)
        with uninterrupted():
            replace_app(paths, app, staged, database_was)
            state.update(installed_commit=commit, attempts={},
                         installed_at=dt.datetime.now().astimezone().isoformat(timespec="seconds"))
            write_json(paths.state, state)
            remove(paths.previous)
            private_dir(paths.previous)
            # Not named .app, so that macOS never offers the old copy to open.
            os.rename(staged, paths.previous / (app.name + ".previous"))
    except BaseException as exc:
        if state["installed_commit"] == commit:
            raise  # Installed; only putting the old copy away went wrong.
        if isinstance(exc, (Busy, Terminated)):
            state["attempts"] = attempts  # Interrupted, not broken.
        else:
            state["attempts"]["error"] = str(exc) or type(exc).__name__
            if isinstance(exc, Held):
                # Another build of the same commit would end the same way.
                state["attempts"]["count"] = MAX_ATTEMPTS
        raise


def cycle(paths, config, state):
    """One pass. Returns what was done; raises why nothing was."""
    commit = fetch_main(paths)
    state["seen_commit"] = commit
    installed = state["installed_commit"]
    if not is_ancestor(paths, installed, commit):
        raise Held("main no longer contains the installed commit %s" % installed[:12])
    changes = relevant(changed_files(paths, installed, commit))
    script = file_at(paths, commit, SELF_PATH)
    if not changes:
        state["current_at"] = time.time()
        if script in (None, paths.script.read_bytes()):
            return "up to date"
    judge_checks(fetch_checks(commit), commit)
    if refresh_self(paths, commit):
        # Let the new copy do the build, in case it is what makes it work.
        return "updated the updater itself" + ("; the app is next" if changes else "")
    require_idle(paths)
    update(paths, config, state, commit)
    state["current_at"] = time.time()
    notify("Updated to %s. The previous version is kept." % commit[:7])
    return "installed %s" % commit


def run(paths):
    """The LaunchAgent's entry point."""
    config, state = read_json(paths.config), read_json(paths.state)
    if not _SHA.fullmatch(str(state.get("installed_commit"))):
        raise Held("not installed: run the install command first")
    if paths.retry.exists():
        paths.retry.unlink()
        state.update(attempts={}, notified=[])
    remove(paths.tmp)
    private_dir(paths.tmp)
    problem = False
    try:
        result = cycle(paths, config, state)
    except Busy as exc:
        result = "waiting: %s" % exc
    except Retry as exc:
        result = "will retry: %s" % exc
    except Terminated:
        result = "stopped by macOS"
        raise
    except Held as exc:
        result = "held: %s" % exc
        problem = True
    except Exception as exc:
        if isinstance(exc, GitError):
            remove(paths.repo)  # Perhaps damaged by a killed run; fetch it again.
        elif not isinstance(exc, Failed):
            log.exception("unexpected error")
        result = "failed: %s" % (exc or type(exc).__name__)
        problem = True
    finally:
        log.info("%s", result)
        commit = state.get("seen_commit", "")
        if problem:
            notify_once(state, commit, "Update to %s %s" % (commit[:7], result))
        # Whatever the cause, silence must not pass for being up to date.
        since = time.time() - max(state.get("current_at", 0), state.get("stall_notice_at", 0))
        if since > STALL_NOTICE_S:
            state["stall_notice_at"] = time.time()
            notify("No update for several days. Last run: %s" % result)
        state["last_run"] = dt.datetime.now().astimezone().isoformat(timespec="seconds")
        state["last_result"] = result
        write_json(paths.state, state)
        # A finished or abandoned build is gigabytes; nothing reuses it.
        with contextlib.suppress(GitError, OSError):
            if (paths.repo / ".git").is_dir():
                git(paths, "clean", "-ffdxq")
        remove(paths.staging)
        remove(paths.tmp)
    return result


# --- commands -----------------------------------------------------------


def launchctl(*arguments):
    return capture(["/bin/launchctl", *arguments], timeout=60)


def _domain():
    return "gui/%d" % os.getuid()


def agent_plist(paths):
    return {
        "Label": LABEL,
        # -I: no PYTHON* variables, no user site-packages, no current directory.
        "ProgramArguments": [AGENT_PYTHON, "-I", "-B", str(paths.script), "run"],
        "RunAtLoad": True,
        "StartInterval": INTERVAL_S,
        "Nice": 10,
        "LowPriorityIO": True,
        "Umask": 0o077,
        "ExitTimeOut": 90,  # Longer than LATE_START_S.
        # Signing needs the login keychain, which only a GUI session unlocks.
        "LimitLoadToSessionType": "Aqua",
        "StandardOutPath": os.devnull,
        "StandardErrorPath": str(paths.agent_err),
    }


def find_app(folder=Path("/Applications")):
    """The installed bundle under its real name, whatever its capitalisation."""
    names = [name for name in os.listdir(folder) if name.lower() == "wattracker.app"]
    if len(names) != 1:
        raise Held("Wattracker.app was not found in %s; use --app" % folder)
    return folder / names[0]


def default_build_python():
    # uv keeps this link pointed at the newest 3.12.x, so it survives upgrades.
    return home_dir() / ".local/share/uv/python/cpython-3.12-macos-aarch64-none/bin/python3.12"


def install(paths, args):
    if sys.platform != "darwin" or platform.machine() != "arm64":
        raise Held("this updater supports Apple silicon Macs only (run it with %s)" % AGENT_PYTHON)
    if os.getuid() == 0:
        raise Held("run this as the user who rides, not as root")
    private_dir(paths.root)
    with single_instance(paths):
        private_dir(paths.tmp)
        config, state = read_json(paths.config), read_json(paths.state)
        app = Path(args.app or config.get("app") or find_app())
        python = Path(args.build_python or config.get("build_python") or default_build_python())
        check_app_path(paths, app)
        check_build_python(python)
        if signature(app)[0] != BUNDLE_ID:
            raise Held("%s is not Wattracker" % app)
        given = (args.installed_commit or state.get("installed_commit") or "").lower()
        if not re.fullmatch(r"[0-9a-f]{7,40}", given):
            raise Held("state the commit the installed app was built from: --installed-commit <sha>")
        print("Fetching main...")
        tip = fetch_main(paths)
        try:
            commit = text(git(paths, "rev-parse", "--verify", given + "^{commit}"))
        except GitError:
            raise Held("%s is not a commit on main" % given) from None
        if not is_ancestor(paths, commit, tip):
            raise Held("%s is not a commit on main" % given)
        private_dir(paths.script.parent)
        write_private(paths.script, Path(__file__).resolve().read_bytes())
        check = capture([AGENT_PYTHON, "-I", "-B", paths.script, "self-check"], timeout=60)
        if check.returncode or text(check.stdout) != "ok":
            raise Held("the updater does not start under %s: %s" % (AGENT_PYTHON, text(check.stderr)))
        write_json(paths.config, {"app": str(app), "build_python": str(python)})
        state.update(installed_commit=commit, attempts={}, notified=[], current_at=time.time())
        write_json(paths.state, state)
        paths.plist.parent.mkdir(mode=0o700, exist_ok=True)
        write_private(paths.plist, plistlib.dumps(agent_plist(paths)))
    launchctl("bootout", "%s/%s" % (_domain(), LABEL))
    for _ in range(10):  # bootout finishes in the background.
        loaded = launchctl("bootstrap", _domain(), str(paths.plist))
        if not loaded.returncode:
            break
        time.sleep(1)
    else:
        raise Held("launchctl could not load the agent: %s" % text(loaded.stderr))
    print("Installed. %s is at %s; updates run at login and every %d minutes."
          % (app, commit[:12], INTERVAL_S // 60))


def uninstall(paths, _args):
    launchctl("bootout", "%s/%s" % (_domain(), LABEL))
    with contextlib.suppress(FileNotFoundError):
        paths.plist.unlink()
    if not paths.root.exists():
        print("Not installed.")
        return
    private_dir(paths.root)
    commit = read_json(paths.state).get("installed_commit")
    with single_instance(paths, wait=60):
        for path in paths.created():
            remove(path)
    with contextlib.suppress(OSError):
        paths.root.rmdir()
    print("Removed the updater. The app and the database backups are unchanged.")
    print("Installed commit, for a later install: %s" % commit)
    if paths.root.exists():
        print("Left in place, because it holds other files: %s" % paths.root)


def run_now(paths, _args):
    if not paths.script.exists():
        raise Held("not installed: run the install command first")
    # Through launchd, so that macOS applies the same permissions as to a
    # scheduled run. Without -k a run in progress is left alone.
    write_private(paths.retry, b"")
    started = launchctl("kickstart", "%s/%s" % (_domain(), LABEL))
    if started.returncode:
        raise Held("launchctl could not start the agent: %s" % text(started.stderr))
    print("Started. Follow it with: tail -f '%s'" % paths.log)


def status(paths, _args):
    config, state = read_json(paths.config), read_json(paths.state)
    if not state:
        print("Not installed.")
        return 1
    loaded = not launchctl("print", "%s/%s" % (_domain(), LABEL)).returncode
    attempts = state.get("attempts") or {}
    rows = [
        ("Agent", "loaded" if loaded else "NOT loaded; run install again"),
        ("App", config.get("app")),
        ("Installed commit", state.get("installed_commit")),
        ("Installed at", state.get("installed_at", "before the updater")),
        ("Latest main seen", state.get("seen_commit", "none yet")),
        ("Last run", state.get("last_run", "none yet")),
        ("Last result", state.get("last_result", "none yet")),
        ("Wattracker now", running(paths) or "not running"),
        ("Log", paths.log),
    ]
    if attempts.get("count"):
        rows.insert(7, ("Failed attempts", "%s for %s: %s" % (
            attempts["count"], attempts["commit"][:12], attempts.get("error", "interrupted"))))
    kept = paths.previous / (Path(str(config.get("app"))).name + ".previous")
    rows.append(("Previous app", kept if kept.exists() else "none"))
    for label, value in rows:
        print("%-17s %s" % (label + ":", value))
    return 0 if loaded else 1


def agent_run(paths, _args):
    def stop(_signal, _frame):
        # Once is enough: a second one must not interrupt the clean-up.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise Terminated()

    signal.signal(signal.SIGTERM, stop)
    private_dir(paths.root)
    handler = logging.handlers.RotatingFileHandler(
        paths.log, maxBytes=1 << 20, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        with contextlib.suppress(FileNotFoundError):
            if paths.agent_err.stat().st_size > 1 << 20:
                os.truncate(paths.agent_err, 0)
        with single_instance(paths):
            run(paths)
    finally:
        log.removeHandler(handler)
        handler.close()


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="macos_auto_update.py", description="Automatic local updates of Wattracker.app.")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("install", help="install or reconfigure the updater")
    add.add_argument("--installed-commit", metavar="SHA",
                     help="commit of main that the installed app was built from")
    add.add_argument("--app", help="installed app (default: the one in /Applications)")
    add.add_argument("--build-python", help="arm64 Python 3.12+ (default: uv's 3.12)")
    commands.add_parser("status", help="show what is installed and the last result")
    commands.add_parser("run-now", help="check now, and retry a commit that was given up")
    commands.add_parser("uninstall", help="remove the updater; keeps the app and backups")
    commands.add_parser("run", help="one pass; used by the LaunchAgent")
    commands.add_parser("self-check", help="used before the updater replaces itself")
    args = parser.parse_args(argv)
    if args.command == "self-check":
        print("ok")
        return 0
    os.umask(0o077)
    action = {"install": install, "status": status, "run-now": run_now,
              "uninstall": uninstall, "run": agent_run}[args.command]
    try:
        return action(Paths(home_dir()), args) or 0
    except (Busy, Retry, Held, Failed) as exc:
        print("%s" % exc, file=sys.stderr)
        return 1
    except Terminated:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
