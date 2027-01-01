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
import hashlib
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
_SCHEMA = re.compile(
    rb"^SCHEMA_VERSION[ \t]*(?::[^=\n]+)?=[ \t]*(\d+)[ \t]*(?:#.*)?$", re.MULTILINE)
_BACKUP = re.compile(r"auto-update-\d{8}-\d{6}-schema\w+-to-\w+\.db")
_BACKUP_PARTIAL = re.compile(_BACKUP.pattern + r"\.partial(?:-journal)?")
# Any bundle holding this executable, because a copy can be renamed.
_APP_PROCESS = re.compile(r"\.app/Contents/MacOS/wattracker(?=\s|$)", re.IGNORECASE)
_SERVER_PROCESS = re.compile(
    # python -m wattracker, -mwattracker, and its offline database tools.
    r"\s-\w*m\s*wattracker(?:\.[\w.]+)?(?=\s|$)"
    r"|\swattracker\.server(?::\w+)?(?=\s|$)"  # uvicorn wattracker.server:app
    r"|python[\d.]*\s+(?:-\S+\s+)*\S*/bin/wattracker(?:-restore|-ftp-rescore)?(?=\s|$)"
    # The frozen app without its bundle, as the program and not as an argument.
    r"|^(?:/(?:(?! [-/])[^/])+)*/wattracker/wattracker(?=\s|$)", re.IGNORECASE)

log = logging.getLogger("wattracker-updater")


class Busy(Exception):
    """Wattracker is in use. Not a failure: the next run tries again."""


class Retry(Exception):
    """Not possible yet (offline, CI still running). The next run tries again."""


class Held(Exception):
    """This commit will not be installed without a person or a newer commit."""


class Damaged(Held):
    """A file of the updater's own cannot be used."""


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
        self.swap = self.root / "swap.json"
        self.notice = self.root / "last-notice"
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
                self.config, self.state, self.swap, self.retry, self.notice, *logs, self.lock]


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


def full_sync(fd):
    """Flush to the disk itself; on macOS fsync stops at the drive's cache."""
    try:
        fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
    except (AttributeError, OSError):
        os.fsync(fd)


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        full_sync(fd)
    finally:
        os.close(fd)


def flush_tree(top):
    """Make a bundle survive a power loss: each file to the drive, then the
    drive's cache once, which is what costs time."""
    for folder, _folders, names in os.walk(top):
        for path in [os.path.join(folder, name) for name in names] + [folder]:
            if not os.path.islink(path):
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
    sync_directory(top)


def write_private(path, data):
    """Replace ``path`` in one durable step, readable only by this user."""
    temp = path.with_name(".%s.%s" % (path.name, secrets.token_hex(4)))
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            full_sync(out.fileno())
        os.replace(temp, path)
        sync_directory(path.parent)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def write_json(path, value):
    write_private(path, json.dumps(value, indent=2, sort_keys=True).encode() + b"\n")


def _is_text(value):
    try:
        return isinstance(value, str) and b"\0" not in value.encode()
    except UnicodeEncodeError:
        return False


def _is_path(value):
    return _is_text(value) and os.path.isabs(value)


def _is_commit(value):
    return _is_text(value) and bool(_SHA.fullmatch(value))


def _is_number(value):
    # The range also refuses NaN and infinity, which json accepts.
    return type(value) in (int, float) and 0 <= value < 1e12


def _is_inode(value):
    return type(value) is int and value > 0


def _is_attempts(value):
    return value == {} or _has_shape(value, _ATTEMPTS, ("commit", "count", "at"))


def _has_shape(value, shape, required):
    return (isinstance(value, dict) and all(key in value for key in required)
            and all(check(value[key]) for key, check in shape.items() if key in value))


_ATTEMPTS = {"commit": _is_commit, "count": lambda n: type(n) is int and n >= 0,
             "at": _is_number, "error": _is_text}
_BUILT = {"commit": _is_commit, "inode": _is_inode}
_CONFIG = {"app": _is_path, "build_python": _is_path}
_STATE = {
    "installed_commit": _is_commit, "installed_at": _is_text, "seen_commit": _is_commit,
    "last_run": _is_text, "last_result": _is_text, "current_at": _is_number,
    "attempts": _is_attempts, "built": lambda value: _has_shape(value, _BUILT, _BUILT),
    "notified": lambda value: isinstance(value, list) and all(map(_is_text, value)),
    "updater_outdated": lambda value: type(value) is bool,
}
_SWAP = {"app": _is_path, "commit": _is_commit, "old": _is_inode, "new": _is_inode}


def _load(path, shape, required):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        usable = _has_shape(value, shape, required)
    except (OSError, ValueError, RecursionError):
        usable = False
    if not usable:
        raise Damaged("%s is missing or damaged; run install again with --installed-commit"
                      % path.name)
    return value


def load_config(paths):
    return _load(paths.config, _CONFIG, _CONFIG)


def load_state(paths):
    return _load(paths.state, _STATE, ("installed_commit",))


def remove(path):
    """Delete a path this program created. Links are unlinked, not followed."""
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()


def remove_temporaries(folder, pattern):
    """Delete the temporary files that a killed run left in ``folder``."""
    for name in os.listdir(folder):
        if re.fullmatch(pattern, name) and not (folder / name).is_dir():
            os.unlink(folder / name)


def inode(path):
    """What tells one bundle from another, wherever it was renamed to."""
    try:
        return os.lstat(path).st_ino
    except FileNotFoundError:
        return None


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


def check_database(paths, target):
    """Refuse a commit that cannot open the database as it is now."""
    new = schema_version(paths, target)
    if new is None:
        raise Held("cannot tell which database schema this commit needs")
    database = paths.data / "wattracker.db"
    if not database.is_file():
        return
    try:
        with open_read_only(database) as source:
            stored = source.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.Error as exc:
        raise Failed("cannot read the database: %s" % exc) from None
    if stored > new:
        raise Held("the database is schema v%d but this commit only knows v%d" % (stored, new))


def protect_database(paths, installed, target):
    """Back up the database if needed; return its mark, for a last check."""
    database = paths.data / "wattracker.db"
    if not database.is_file():
        return None
    mark = database_mark(database)
    check_database(paths, target)
    old, new = schema_version(paths, installed), schema_version(paths, target)
    if old != new:
        back_up(paths, old, new)
    if database_mark(database) != mark:
        raise Busy("the database changed during the update")
    return mark


# --- the exchange -------------------------------------------------------


def require_unlocked(paths):
    """Raise Busy if the app holds its desktop.lock. Creates and keeps nothing."""
    try:
        fd = os.open(paths.data / "desktop.lock", os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return
    except OSError:
        raise Busy("cannot check Wattracker's desktop lock") from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise Busy("Wattracker holds its desktop lock") from None
    finally:
        os.close(fd)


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
    remove_temporaries(paths.data, r"\.desktop\.lock\.[0-9a-f]{16}")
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


def replace_app(paths, state, staged, commit, database_was, app):
    """Exchange the staged and the installed app, and settle the result."""
    with desktop_lock(paths):
        require_idle(paths)
        database = paths.data / "wattracker.db"
        if database_was is not None and database_mark(database) != database_was:
            raise Busy("the database changed during the update")
        # On disk before anything moves, so that a power loss at any point
        # leaves enough to tell the two bundles apart.
        write_json(paths.swap, {
            "app": str(app), "commit": commit, "old": inode(app), "new": inode(staged)})
        try:
            exchange(staged, app)
        except OSError as exc:
            settle_swap(paths, state, locked=True)  # Nothing moved.
            if exc.errno in (errno.EPERM, errno.EACCES):
                raise Held(
                    "macOS refused to change %s. Allow python3 under System Settings > "
                    "Privacy & Security > App Management, then use run-now" % app) from None
            raise Failed("could not exchange the apps: %s" % exc) from None
        try:
            settle_swap(paths, state, locked=True)
        finally:
            # Something may have launched a copy between the check and the
            # exchange, and be loading a mix of both. It stops at the lock.
            deadline = time.monotonic() + LATE_START_S
            with contextlib.suppress(Busy):
                while running(paths, app_only=True) and time.monotonic() < deadline:
                    log.warning("Wattracker was opened during the exchange; holding its lock")
                    time.sleep(1)


def settle_swap(paths, state, locked=False):
    """Bring the record of an exchange to its end, from wherever it stopped.

    Every exchange ends here, in the run that made it or, after a crash, in the
    next one. Each step can be repeated, and the record goes last. Returns the
    commit if the new app is installed.
    """
    if not os.path.lexists(paths.swap):
        return None
    try:
        swap = _load(paths.swap, _SWAP, _SWAP)
    except Damaged:
        # Which bundle is which is unknown, so neither may be deleted.
        if paths.staging.exists():
            kept = paths.root / ("kept-" + secrets.token_hex(4))
            os.rename(paths.staging, kept)
            nag(paths, "An update was interrupted and its record is damaged. "
                       "The app it set aside is in %s" % kept)
        remove(paths.swap)
        return None
    app = Path(swap["app"])
    staged = paths.staging / app.name
    here, aside = inode(app), inode(staged)
    installed = here == swap["new"]
    if installed and aside == swap["old"]:
        if codesign("--verify", "--strict", app).returncode:
            undo_swap(paths, app, staged, locked)
            remove(paths.swap)
            raise Failed("the new app did not verify once installed; the old one is back")
        sync_directory(app.parent)
    if aside == swap["old"]:
        # The new app is in place, or someone replaced it by hand since. The
        # staged copy is the only one of the old app until this rename.
        remove(paths.previous)
        private_dir(paths.previous)
        # Not named .app, so that macOS never offers the old copy to open.
        os.rename(staged, paths.previous / (app.name + ".previous"))
        sync_directory(paths.previous)
    if installed:
        state.pop("built", None)
        state.update(installed_commit=swap["commit"], attempts={}, current_at=time.time(),
                     installed_at=dt.datetime.now().astimezone().isoformat(timespec="seconds"))
        write_json(paths.state, state)
    remove(paths.swap)
    return swap["commit"] if installed else None


def undo_swap(paths, app, staged, locked):
    # After a crash the app may be open by now; then this waits, too.
    with contextlib.nullcontext() if locked else desktop_lock(paths):
        if not locked:
            require_idle(paths)
        try:
            exchange(staged, app)
        except OSError as exc:
            raise Held("could not put the old app back (%s); it is in %s"
                       % (exc, paths.staging)) from None
        sync_directory(app.parent)


# --- one run ------------------------------------------------------------


def notify(message):
    script = ["-e", "on run argv",
              "-e", 'display notification (item 1 of argv) with title "Wattracker updates"',
              "-e", "end run"]
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        capture(["/usr/bin/osascript", *script, message], timeout=30)


def notify_once(state, key, message):
    seen = state.setdefault("notified", [])
    if key not in seen:
        state["notified"] = (seen + [key])[-20:]
        notify(message)


def nag(paths, message):
    """Notify about a lasting problem, at most once every few days.

    The time is that of a file rather than in state.json, which may be the
    problem. Setting it needs no disk space, since install creates the file.
    """
    log.warning("%s", message)
    with contextlib.suppress(OSError):
        if 0 <= time.time() - os.stat(paths.notice).st_mtime < STALL_NOTICE_S:
            return
    with contextlib.suppress(OSError):
        paths.notice.touch()
    notify(message)


def updater_version(paths, commit):
    """A name for the updater on ``commit`` if it is not the installed one."""
    new = file_at(paths, commit, SELF_PATH)
    if new is None or (paths.script.is_file() and new == paths.script.read_bytes()):
        return None
    return "updater:" + hashlib.sha256(new).hexdigest()[:16]


def report_new_updater(state, version):
    # Never replaced automatically: a bad copy could not be replaced by a good
    # one, and nothing would say so.
    notify_once(state, version, "The updater itself has a new version. Run its install command "
                                "again from an up-to-date checkout; app updates continue.")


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
    staged = paths.staging / app.name
    # Everything that can be known to stop the exchange, before a build.
    require_idle(paths)
    require_unlocked(paths)
    check_app_path(paths, app)
    check_build_python(Path(config["build_python"]))
    signature(app)
    check_database(paths, commit)
    # A finished build that had to wait for Wattracker is used again.
    ready = state.get("built") == {"commit": commit, "inode": inode(staged)}
    if not ready and shutil.disk_usage(paths.root).free < BUILD_FREE_BYTES:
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
        if not ready:
            log.info("building %s", commit)
            state.pop("built", None)
            build(paths, config, commit)
            remove(paths.staging)
            private_dir(paths.staging)
            os.rename(paths.built_app, staged)
        check_replacement(staged, app)
        if not ready:
            flush_tree(staged)
            state["built"] = {"commit": commit, "inode": inode(staged)}
            write_json(paths.state, state)
        database_was = protect_database(paths, installed, commit)
        with uninterrupted():
            replace_app(paths, state, staged, commit, database_was, app)
    except BaseException as exc:
        if state["installed_commit"] == commit:
            raise  # Installed; only recording it went wrong. settle_swap will.
        if isinstance(exc, (Busy, Terminated)):
            state["attempts"] = attempts  # Interrupted, not broken.
        else:
            state.pop("built", None)
            state["attempts"]["error"] = printable(exc)
            if isinstance(exc, Held):
                # Another build of the same commit would end the same way.
                state["attempts"]["count"] = MAX_ATTEMPTS
        raise


def printable(exc):
    """Text that can be stored and shown whatever bytes it was made from."""
    return (str(exc) or type(exc).__name__).encode("utf-8", "replace").decode()


def cycle(paths, config, state):
    """One pass. Returns what was done; raises why nothing was."""
    commit = fetch_main(paths)
    state["seen_commit"] = commit
    installed = state["installed_commit"]
    if not is_ancestor(paths, installed, commit):
        raise Held("main no longer contains the installed commit %s" % installed[:12])
    version = updater_version(paths, commit)
    state["updater_outdated"] = version is not None
    if not relevant(changed_files(paths, installed, commit)):
        state["current_at"] = time.time()
        state.pop("built", None)
        if version and version not in state.get("notified", []):
            with contextlib.suppress(Retry, Held):  # Asked again on the next run.
                judge_checks(fetch_checks(commit), commit)
                report_new_updater(state, version)
        return "up to date"
    judge_checks(fetch_checks(commit), commit)
    if version:
        report_new_updater(state, version)
    update(paths, config, state, commit)
    report_installed(commit)
    return "installed %s" % commit


def report_installed(commit):
    notify("Updated to %s. The previous version is kept." % commit[:7])


def clean_up(paths, state):
    """Free what a run used. One step failing must not stop the others."""
    steps = [lambda: remove(paths.tmp),
             lambda: remove_temporaries(paths.root, r"\.[\w.-]+\.[0-9a-f]{8}")]
    if (paths.repo / ".git").is_dir():
        # A finished or abandoned build is gigabytes; nothing reuses it there.
        steps.insert(0, lambda: git(paths, "clean", "-ffdxq"))
    # While an exchange is on record, staging may hold the only old app.
    if not os.path.lexists(paths.swap) and "built" not in state:
        steps.append(lambda: remove(paths.staging))
    for step in steps:
        try:
            step()
        except (GitError, OSError) as exc:
            log.warning("cleaning up: %s", printable(exc))


def run(paths):
    """The LaunchAgent's entry point."""
    config, state = load_config(paths), load_state(paths)
    problem = False
    try:
        if paths.retry.exists():
            paths.retry.unlink()
            state.update(attempts={}, notified=[
                key for key in state.get("notified", []) if key.startswith("updater:")])
        remove(paths.tmp)
        private_dir(paths.tmp)
        recovered = settle_swap(paths, state)
        if recovered:
            log.info("finished the interrupted update to %s", recovered)
            report_installed(recovered)
        result = cycle(paths, config, state)
    except Busy as exc:
        result = "waiting: %s" % printable(exc)
    except Retry as exc:
        result = "will retry: %s" % printable(exc)
    except Terminated:
        result = "stopped by macOS"
        raise
    except Held as exc:
        result = "held: %s" % printable(exc)
        problem = True
    except Exception as exc:
        # Set first: the finally below needs it whatever happens here.
        result = "failed: %s" % printable(exc)
        problem = True
        if isinstance(exc, GitError):
            # Perhaps damaged by a killed run; fetch it again.
            shutil.rmtree(paths.repo, ignore_errors=True)
        elif not isinstance(exc, Failed):
            log.exception("unexpected error")
    finally:
        log.info("%s", result)
        # First, because on a full disk it makes room for the state.
        clean_up(paths, state)
        if problem:
            commit = state.get("seen_commit", state["installed_commit"])
            notify_once(state, commit, "Update to %s %s" % (commit[:7], result))
        # Whatever the cause, silence must not pass for being up to date.
        if not 0 <= time.time() - state.get("current_at", 0) < STALL_NOTICE_S:
            nag(paths, "No update for several days. Last run: %s" % result)
        state["last_run"] = dt.datetime.now().astimezone().isoformat(timespec="seconds")
        state["last_result"] = result
        try:
            write_json(paths.state, state)
        except OSError as exc:
            nag(paths, "Cannot save the updater's state: %s" % printable(exc))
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
        config, state = {}, {}
        for path, load, target in ((paths.config, load_config, config),
                                   (paths.state, load_state, state)):
            try:
                target.update(load(paths))
            except Damaged:
                if os.path.lexists(path):
                    print("%s was damaged and is replaced." % path.name)
                    remove(path)
        settle_swap(paths, state)  # Before anything here can touch the old app.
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
        state.pop("built", None)
        state.update(installed_commit=commit, attempts={}, notified=[], current_at=time.time(),
                     updater_outdated=False)
        remove(paths.staging)
        write_private(paths.notice, b"")
        os.utime(paths.notice, (0, 0))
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
    try:
        commit = load_state(paths)["installed_commit"]
    except Damaged:
        commit = "unknown, because state.json is missing or damaged"
    kept = None
    with single_instance(paths, wait=60):
        if os.path.lexists(paths.swap) and paths.staging.exists():
            # An exchange never settled: this may be the only good copy.
            kept = paths.root / ("kept-" + secrets.token_hex(4))
            os.rename(paths.staging, kept)
        for path in paths.created():
            remove(path)
        remove_temporaries(paths.root, r"\.[\w.-]+\.[0-9a-f]{8}")
    with contextlib.suppress(OSError):
        paths.root.rmdir()
    print("Removed the updater. The app and the database backups are unchanged.")
    print("Installed commit, for a later install: %s" % commit)
    if kept:
        print("An update was interrupted. If the app does not open, its other copy is in %s" % kept)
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
    if not any(map(os.path.lexists, (paths.config, paths.state, paths.script, paths.plist))):
        print("Not installed.")
        return 1
    config, state, problems = {}, {}, []
    for load, target in ((load_config, config), (load_state, state)):
        try:
            target.update(load(paths))
        except Damaged as exc:
            problems.append(("PROBLEM", exc))
    loaded = not launchctl("print", "%s/%s" % (_domain(), LABEL)).returncode
    attempts = state.get("attempts") or {}
    try:
        now = running(paths) or "not running"
    except Busy as exc:
        now = exc
    rows = problems + [
        ("Agent", "loaded" if loaded else "NOT loaded; run install again"),
        ("App", config.get("app", "unknown")),
        ("Installed commit", state.get("installed_commit", "unknown")),
        ("Installed at", state.get("installed_at", "before the updater" if state else "unknown")),
        ("Latest main seen", state.get("seen_commit", "none yet")),
        ("Last run", state.get("last_run", "none yet")),
        ("Last result", state.get("last_result", "none yet")),
        ("Wattracker now", now),
        ("Updater", "outdated; run install again from an up-to-date checkout"
         if state.get("updater_outdated") else "current" if state else "unknown"),
        ("Log", paths.log),
    ]
    if attempts.get("count"):
        rows.append(("Failed attempts", "%s for %s: %s" % (
            attempts["count"], attempts["commit"][:12], attempts.get("error", "interrupted"))))
    if state.get("built"):
        rows.append(("Ready to install", state["built"]["commit"]))
    kept = sorted(paths.previous.glob("*.previous"))
    rows.append(("Previous app", kept[0] if kept else "none"))
    for label, value in rows:
        print("%-17s %s" % (label + ":", value))
    return 0 if loaded and not problems else 1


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
    except (Held, OSError) as exc:
        # run reports its own results. This is what kept it from starting.
        nag(paths, "Updates are not running: %s" % printable(exc))
        return 1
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
    commands.add_parser("self-check", help="used by install")
    args = parser.parse_args(argv)
    if args.command == "self-check":
        print("ok")
        return 0
    os.umask(0o077)
    action = {"install": install, "status": status, "run-now": run_now,
              "uninstall": uninstall, "run": agent_run}[args.command]
    try:
        return action(Paths(home_dir()), args) or 0
    except (Busy, Retry, Held, Failed, GitError, OSError) as exc:
        print(printable(exc), file=sys.stderr)
        return 1
    except Terminated:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
