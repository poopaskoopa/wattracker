"""The macOS auto-updater, against temporary directories and fakes.

Nothing here may reach the real app, ``~/.wattracker``, launchd or the Keychain:
the ``world`` fixture replaces every function that would. git, the file locks,
SQLite and the build's process group are real.
"""
import ast
import errno
import fcntl
import http.server
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

if sys.platform == "win32":
    pytest.skip("macOS updater", allow_module_level=True)

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "scripts" / "macos_auto_update.py"
ARM64 = b"\xcf\xfa\xed\xfe\x0c\x00\x00\x01"
RULE = 'identifier "com.wattracker.wattracker" and anchor apple generic'
APP_COMMAND = "/Applications/Wattracker.app/Contents/MacOS/wattracker"


@pytest.fixture
def mod():
    spec = importlib.util.spec_from_file_location("macos_auto_update", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_app(path, label, **sig):
    """A bundle whose fake signature is the JSON in Contents/sig."""
    macos = path / "Contents" / "MacOS"
    macos.mkdir(parents=True)
    (macos / "wattracker").write_bytes(ARM64)
    (path / "Contents" / "Info.plist").write_bytes(plistlib.dumps(
        {"CFBundleIdentifier": "com.wattracker.wattracker", "CFBundleExecutable": "wattracker"}))
    signature = {"id": "com.wattracker.wattracker", "team": "ABCDE12345", "rule": RULE,
                 "valid": True, "meets": [RULE], "label": label, **sig}
    (path / "Contents" / "sig").write_text(json.dumps(signature))


def label(app):
    return json.loads((app / "Contents" / "sig").read_text())["label"]


def fake_codesign(*arguments):
    sig = json.loads((Path(arguments[-1]) / "Contents" / "sig").read_text())
    ok = subprocess.CompletedProcess(arguments, 0, b"", b"")
    bad = subprocess.CompletedProcess(arguments, 1, b"", b"invalid signature")
    if "--requirements" in arguments:
        return subprocess.CompletedProcess(arguments, 0, ("designated => %s\n" % sig["rule"]).encode(), b"")
    if "--display" in arguments:
        kind = "Signature=adhoc\n" if sig["team"] == "not set" else "Signature size=4785\n"
        shown = "Identifier=%s\n%sTeamIdentifier=%s\n" % (sig["id"], kind, sig["team"])
        return subprocess.CompletedProcess(arguments, 0, b"", shown.encode())
    rules = [a[3:] for a in arguments if str(a).startswith("-R=")]
    if rules:
        return ok if rules[0] in sig["meets"] else bad
    return ok if sig["valid"] else bad


GOOD = [("tests", "success"), ("package-unsigned", "success"), ("macos-preview", "cancelled")]


def checks(commit, runs=GOOD):
    return [{"name": n, "status": "completed" if c else "in_progress", "conclusion": c,
             "head_sha": commit, "app": {"id": 15368}} for n, c in runs]


class World:
    """An origin repository, an installed app, a data folder and an updater."""

    def __init__(self, mod, tmp_path, monkeypatch):
        self.mod, self.patch = mod, monkeypatch
        self.home = tmp_path / "home"
        (self.home / "Library" / "Application Support").mkdir(parents=True)
        self.paths = mod.Paths(self.home)
        self.app = tmp_path / "Applications" / "Wattracker.app"
        make_app(self.app, "original")
        self.data = self.home / ".wattracker"
        self.data.mkdir()
        self.origin = tmp_path / "origin"
        self.origin.mkdir()
        self.git("init", "-q", "-b", "main")
        self.notices, self.processes, self.launched = [], [(1, "/sbin/launchd")], []
        self.checked = []
        self.runs = GOOD
        for name, value in {
            "ORIGIN_URL": self.origin.as_uri(), "BUILD_FREE_BYTES": 0, "BACKUP_SPARE_BYTES": 0,
            "BUILD_POLL_S": 0.05, "LATE_START_S": 0, "codesign": fake_codesign,
            "home_dir": lambda: self.home, "notify": self.notices.append,
            "check_build_python": lambda python: None, "launchctl": self.launchctl,
            "list_processes": lambda: list(self.processes), "fetch_checks": self.fetch_checks,
            "AGENT_PYTHON": sys.executable,
        }.items():
            monkeypatch.setattr(mod, name, value)
        if sys.platform != "darwin":
            monkeypatch.setattr(mod, "exchange", self.exchange)
        self.first = self.commit({
            "wattracker/db.py": "SCHEMA_VERSION = 39\n", "README.md": "one",
            "packaging/build-macos.sh": self.build_script("built-1"),
            "scripts/macos_auto_update.py": SCRIPT.read_text(),
        })

    @staticmethod
    def exchange(first, second):
        spare = Path(str(first) + ".swap")
        os.rename(first, spare)
        os.rename(second, first)
        os.rename(spare, second)

    def launchctl(self, *arguments):
        self.launched.append(arguments)
        return subprocess.CompletedProcess(arguments, 0, b"", b"")

    def fetch_checks(self, commit):
        self.checked.append(commit)
        return checks(commit, self.runs)

    def git(self, *arguments):
        return subprocess.run(
            ["git", "-C", str(self.origin), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
             "-c", "commit.gpgsign=false", *arguments],
            check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, files):
        for name, content in files.items():
            path = self.origin / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        self.git("add", "-A", "-f")
        self.git("commit", "-q", "--allow-empty", "-m", "change")
        return self.git("rev-parse", "HEAD")

    @staticmethod
    def build_script(name, extra="", **sig):
        code = (
            "import sys; sys.path.insert(0, %r)\n"
            "from pathlib import Path\n"
            "from test_macos_auto_update import make_app\n"
            "make_app(Path('dist/wattracker.app'), %r, **%r)\n" % (str(Path(__file__).parent), name, sig))
        return "set -e\nenv > '%s'\n%s\n%s - <<'PY'\n%sPY\n" % (
            "../../../../build-env", extra, sys.executable, code)

    def install(self, commit=None):
        self.mod.private_dir(self.paths.root)
        self.mod.private_dir(self.paths.script.parent)
        self.paths.script.write_bytes(SCRIPT.read_bytes())
        self.mod.write_json(self.paths.config, {"app": str(self.app), "build_python": "/python"})
        self.mod.write_json(self.paths.state, {
            "installed_commit": commit or self.first, "current_at": time.time()})

    def run(self):
        return self.mod.run(self.paths)

    @property
    def state(self):
        return json.loads(self.paths.state.read_text())

    def builds(self):
        """How often the build marked by ``counted`` ran."""
        tries = self.home / "tries"
        return len(tries.read_text().split()) if tries.exists() else 0

    @property
    def counted(self):
        return "echo x >> '%s'" % (self.home / "tries")

    def ship(self, name="built-2", files=None, extra="", **sig):
        """Merge a desktop change whose build produces ``name``."""
        return self.commit({"packaging/build-macos.sh": self.build_script(name, extra, **sig),
                            **(files or {})})


@pytest.fixture
def world(mod, tmp_path, monkeypatch):
    world = World(mod, tmp_path, monkeypatch)
    world.install()
    return world


def write_db(world, schema=39, rows=3):
    path = world.data / "wattracker.db"
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA journal_mode=wal")
        db.execute("CREATE TABLE IF NOT EXISTS rides (id INTEGER)")
        db.executemany("INSERT INTO rides VALUES (?)", [(n,) for n in range(rows)])
        db.execute("PRAGMA user_version = %d" % schema)
    db.close()
    return path


# --- a normal update ----------------------------------------------------


def test_installs_a_green_desktop_change_and_keeps_one_previous_app(world):
    second = world.ship("built-2")
    assert world.run() == "installed " + second
    assert label(world.app) == "built-2"
    assert world.app.name in os.listdir(world.app.parent)  # Its own capitalisation.
    assert world.state["installed_commit"] == second
    assert [label(p) for p in world.paths.previous.iterdir()] == ["original"]
    assert len(world.notices) == 1 and second[:7] in world.notices[0]

    third = world.ship("built-3")
    assert world.run() == "installed " + third
    assert [label(p) for p in world.paths.previous.iterdir()] == ["built-2"]
    assert world.run() == "up to date"
    # Build leftovers are gone, and nothing was put beside the app.
    assert not world.paths.built_app.exists() and not world.paths.staging.exists()
    assert os.listdir(world.app.parent) == ["Wattracker.app"]


def test_build_gets_a_fixed_environment(world, monkeypatch):
    monkeypatch.setenv("WATTRACKER_MACOS_SIGNING_IDENTITY", "-")
    monkeypatch.setenv("PIP_INDEX_URL", "https://attacker.invalid")
    monkeypatch.setenv("CI", "1")
    monkeypatch.setenv("PATH", "/opt/evil:" + os.environ["PATH"])
    world.ship()
    world.run()
    env = dict(line.split("=", 1) for line in (world.home / "build-env").read_text().splitlines()
               if "=" in line)
    assert env["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin"
    assert env["WATTRACKER_BUILD_PYTHON"] == "/python"
    assert env["WATTRACKER_BUILD_SKIP_TESTS"] == env["WATTRACKER_BUILD_SKIP_DMG"] == "1"
    assert env["PIP_CONFIG_FILE"] == "/dev/null"
    assert not {"WATTRACKER_MACOS_SIGNING_IDENTITY", "PIP_INDEX_URL", "CI"} & set(env)


def test_fetch_ignores_the_users_git_configuration(world, tmp_path):
    other = tmp_path / "other"
    subprocess.run(["git", "init", "-q", "-b", "main", str(other)], check=True)
    (world.home / ".gitconfig").write_text(
        '[url "%s"]\n\tinsteadOf = %s\n' % (other.as_uri(), world.origin.as_uri()))
    assert world.mod.fetch_main(world.paths) == world.first


def test_fetch_takes_only_main_and_its_version_tags(world):
    world.git("tag", "v1.2.3")
    world.git("checkout", "-q", "-b", "other")
    world.commit({"wattracker/x.py": "x"})
    world.git("tag", "v9.9.9")
    world.git("checkout", "-q", "main")
    world.mod.fetch_main(world.paths)
    refs = subprocess.run(["git", "-C", str(world.paths.repo), "for-each-ref", "--format=%(refname)"],
                          capture_output=True, text=True, check=True).stdout.split()
    assert refs == ["refs/remotes/origin/main", "refs/tags/v1.2.3"]


def test_a_killed_fetch_does_not_block_updates_for_good(world):
    world.mod.fetch_main(world.paths)
    tip = world.commit({"README.md": "two"})
    lock = world.paths.repo / ".git" / "refs" / "remotes" / "origin" / "main.lock"
    lock.touch()
    with pytest.raises(world.mod.Retry):
        world.mod.fetch_main(world.paths)
    assert world.mod.fetch_main(world.paths) == tip


def test_a_damaged_clone_is_fetched_again(world):
    tip = world.ship()
    world.mod.fetch_main(world.paths)
    (world.paths.repo / ".git" / "index.lock").touch()
    assert "index.lock" in world.run()
    world.paths.retry.touch()
    assert world.run() == "installed " + tip


# --- which commits ------------------------------------------------------


@pytest.mark.parametrize("name", [
    "ios/App.swift", "android/app/build.gradle", "docs/x.md", "tests/test_x.py", "infra/main.bicep",
    "README.md", "wattracker/cloud/api.py", "wattracker_connector/tray.py", ".github/workflows/x.yml",
])
def test_ignores_changes_outside_the_desktop_app(world, name):
    world.commit({name: "changed"})
    assert world.run() == "up to date"
    assert world.checked == [] and label(world.app) == "original"
    # The next desktop change is still measured from the installed build.
    assert world.state["installed_commit"] == world.first


@pytest.mark.parametrize("name", [
    "wattracker/server.py", "wattracker/web/static/ride.js", "wattracker/cloud/client.py",
    "wattracker/cloud/new_module.py", "packaging/wattracker.spec", "pyproject.toml",
])
def test_builds_for_desktop_changes(world, name):
    tip = world.commit({name: "changed"})
    assert world.run() == "installed " + tip


def test_a_deleted_desktop_file_counts(world):
    world.install(world.commit({"wattracker/old.py": "x"}))
    (world.origin / "wattracker/old.py").unlink()
    tip = world.commit({})
    assert world.run() == "installed " + tip


def test_ignored_cloud_modules_are_unreachable_from_the_desktop_app(mod):
    """Recompute what the frozen app can import, function-level imports too."""
    def locate(name):
        base = ROOT / name.replace(".", "/")
        return next((p for p in (base / "__init__.py", base.with_suffix(".py")) if p.exists()), None)

    entry = ast.parse((ROOT / "packaging/wattracker_entry.py").read_text())
    todo, seen = ["wattracker.server"], {}

    def imports(tree, package):
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                yield from (alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    parts = package.split(".")
                    parts = parts[:len(parts) - node.level + 1]
                    base = ".".join(parts + ([node.module] if node.module else []))
                yield base
                yield from (base + "." + alias.name for alias in node.names)

    todo += imports(entry, "")
    while todo:
        name = todo.pop()
        path = locate(name) if name.split(".")[0] == "wattracker" else None
        if path is None or name in seen:
            continue
        seen[name] = str(path.relative_to(ROOT))
        todo.append(name.rpartition(".")[0])
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        todo += imports(ast.parse(path.read_text()), package)
    reachable = set(seen.values())
    assert "wattracker/cloud/client.py" in reachable
    assert not mod.CLOUD_SERVER_ONLY & reachable
    assert all((ROOT / name).exists() for name in mod.CLOUD_SERVER_ONLY)


def test_refuses_a_main_that_dropped_the_installed_commit(world):
    world.ship("built-2")
    world.run()
    world.git("reset", "-q", "--hard", world.first)
    world.ship("rewritten")
    assert "no longer contains" in world.run()
    assert label(world.app) == "built-2"


# --- CI -----------------------------------------------------------------


@pytest.mark.parametrize("runs, outcome", [
    (GOOD, None),
    (GOOD + [("ios-tests", "skipped"), ("publish", "failure"), ("archive-export-upload", None)], None),
    ([("tests", "success")], "Retry"),
    ([], "Retry"),
    ([("tests", "success"), ("package-unsigned", None)], "Retry"),
    (GOOD + [("macos-preview", None)], "Retry"),
    (GOOD + [("tests", None)], "Retry"),
    ([("tests", "failure"), ("package-unsigned", "success")], "Held"),
    ([("tests", "cancelled"), ("package-unsigned", "success")], "Held"),
    ([("tests", "skipped"), ("package-unsigned", "success")], "Held"),
    (GOOD + [("tests", "failure")], "Held"),
    (GOOD + [("windows-real", "failure")], "Held"),
    (GOOD + [("windows-real", "timed_out")], "Held"),
])
def test_requires_complete_green_checks(world, runs, outcome):
    world.runs = runs
    world.ship()
    result = world.run()
    assert label(world.app) == ("original" if outcome else "built-2")
    assert result.startswith({None: "installed", "Retry": "will retry", "Held": "held"}[outcome])


def test_checks_must_be_from_actions_and_for_this_commit(mod):
    runs = checks("a" * 40)
    mod.judge_checks(runs, "a" * 40)
    with pytest.raises(mod.Retry, match="another commit"):
        mod.judge_checks(runs, "b" * 40)
    runs[0]["app"]["id"] = 1
    with pytest.raises(mod.Retry, match="waiting.*tests"):
        mod.judge_checks(runs, "a" * 40)


@pytest.fixture
def github(mod, monkeypatch):
    """A local HTTP server in place of api.github.com."""
    pages, seen = {}, []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, dict(self.headers)))
            code, body = pages.get(self.path.rpartition("page=")[2], (404, {}))
            self.send_response(code)
            if code == 301:
                self.send_header("Location", "/moved?page=ok")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    assert mod.CHECKS_URL.startswith("https://api.github.com/repositories/%d/")
    monkeypatch.setattr(mod, "CHECKS_URL", "http://127.0.0.1:%d/%%d/%%s" % server.server_port)
    yield SimpleNamespace(pages=pages, seen=seen)
    server.shutdown()
    server.server_close()


def test_reads_every_page_of_checks_anonymously(mod, github):
    github.pages["1"] = 200, {"total_count": 2, "check_runs": [{"name": "a"}]}
    github.pages["2"] = 200, {"total_count": 2, "check_runs": [{"name": "b"}]}
    assert [run["name"] for run in mod.fetch_checks("c" * 40)] == ["a", "b"]
    for _path, headers in github.seen:
        assert "Authorization" not in headers and headers["User-Agent"] == "auto-update"


@pytest.mark.parametrize("answer", [
    (403, {}), (500, {}), (200, {}), (200, []), (301, {}),
    (200, {"total_count": 5, "check_runs": []}),
])
def test_unreadable_checks_fail_closed(mod, github, answer):
    github.pages["1"] = answer
    github.pages["ok"] = 200, {"total_count": 0, "check_runs": []}
    with pytest.raises(mod.Retry):
        mod.fetch_checks("c" * 40)


# --- never while Wattracker is in use -----------------------------------


@pytest.mark.parametrize("command, matched", [
    (APP_COMMAND, True),
    ("/Users/x/Applications/wattracker.app/Contents/MacOS/wattracker --headless", True),
    ("/repo/.venv/bin/python -m wattracker", True),
    ("/opt/Python.app/Contents/MacOS/Python -u -m wattracker --headless", True),
    ("/repo/.venv/bin/python3.12 /repo/.venv/bin/wattracker", True),
    ("/Applications/Wattracker 2.app/Contents/MacOS/wattracker", True),
    ("/Applications/My Rides.app/Contents/MacOS/wattracker", True),
    ("/repo/dist/wattracker/wattracker --headless", True),
    ("/My Files/dist/wattracker/wattracker", True),
    ("/repo/.venv/bin/python -mwattracker", True),
    ("/repo/.venv/bin/python -Im wattracker", True),
    ("/repo/.venv/bin/python -m wattracker.__main__", True),
    ("/repo/.venv/bin/python -m wattracker.restore_backup x.db", True),
    ("/repo/.venv/bin/python -m uvicorn wattracker.server:app --port 1", True),
    ("/repo/.venv/bin/python /repo/.venv/bin/uvicorn wattracker.server:app", True),
    ("/repo/.venv/bin/python /repo/.venv/bin/wattracker-restore x.db", True),
    ("/repo/.venv/bin/python /repo/.venv/bin/wattracker-connector", False),
    ("/usr/bin/git -C /_work/wattracker/wattracker fetch", False),
    ("/bin/bash /_work/wattracker/wattracker/run.sh", False),
    ("/repo/.venv/bin/python -m wattracker_connector", False),
    ("/repo/.venv/bin/python -m pytest wattracker", False),
    ("vim /repo/wattracker/server.py", False),
])
def test_recognises_the_app_and_servers(world, command, matched):
    world.processes.append((77, command))
    assert bool(world.mod.running(world.paths)) is matched


def test_only_its_own_smoke_test_copy_is_not_the_riders_app(world):
    inside = str(world.paths.built_app) + "/Contents/MacOS/wattracker"
    world.processes.append((77, inside))
    assert world.mod.running(world.paths) is None
    world.processes.append((78, "/x" + inside))
    assert world.mod.running(world.paths)


def test_lists_real_processes(mod):
    found = dict(mod.list_processes())
    assert found.get(os.getpid())


@pytest.mark.parametrize("command", [APP_COMMAND, "python -m wattracker"])
def test_does_not_build_while_in_use(world, command):
    world.ship()
    world.processes.append((77, command))
    assert world.run().startswith("waiting")
    assert not (world.home / "build-env").exists()
    assert not world.state.get("attempts") and world.notices == []


def test_an_unreadable_process_list_counts_as_in_use(world, monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(world.mod, "capture",
                        lambda *a, **k: subprocess.CompletedProcess(a, 1, b"", b"denied"))
    with pytest.raises(world.mod.Busy):
        world.mod.require_idle(world.paths)


def test_opening_the_app_stops_a_build_in_progress(world):
    pids = world.home / "pids"
    # A child that ignores SIGTERM must not keep burning CPU either.
    world.ship(extra="(trap '' TERM; for i in {1..300}; do sleep 0.1; done) & "
                     "echo $! $$ > '%s'; wait" % pids)
    world.patch.setattr(world.mod, "list_processes", lambda: (
        [(77, APP_COMMAND)] if pids.exists() and pids.read_text().strip() else [(1, "launchd")]))
    start = time.monotonic()
    result = world.run()
    assert result.startswith("waiting: Wattracker is open")
    assert time.monotonic() - start < 20
    for pid in pids.read_text().split():
        for _ in range(50):
            alive = subprocess.run(["ps", "-o", "stat=", "-p", pid], capture_output=True, text=True).stdout
            if not alive.strip() or alive.startswith("Z"):
                break
            time.sleep(0.1)
        else:
            pytest.fail("build process %s survived" % pid)
    assert label(world.app) == "original"
    assert world.state["attempts"] == {}  # The rider's doing, not a failure.


def test_opening_the_app_after_the_build_stops_the_exchange(world):
    world.ship()
    real = world.mod.protect_database

    def then_open(*arguments):
        world.processes.append((77, APP_COMMAND))
        return real(*arguments)

    world.patch.setattr(world.mod, "protect_database", then_open)
    assert world.run().startswith("waiting")
    assert label(world.app) == "original" and world.state["attempts"] == {}


def test_a_held_desktop_lock_stops_the_exchange(world):
    world.ship(extra=world.counted)
    with open(world.data / "desktop.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert "desktop lock" in world.run()
        assert world.builds() == 0  # Known before the build, not after it.
        world.patch.setattr(world.mod, "require_unlocked", lambda paths: None)
        assert "desktop lock" in world.run()
    assert label(world.app) == "original"
    # A crash leaves the file behind unlocked. That is not the app running, and
    # the file is Qt's to remove.
    assert world.run().startswith("installed")
    assert (world.data / "desktop.lock").exists()


def test_a_build_that_had_to_wait_is_kept_and_not_repeated(world):
    tip = world.ship(extra=world.counted)
    real = world.mod.replace_app

    def busy(*_arguments):
        raise world.mod.Busy("Wattracker is open")

    world.patch.setattr(world.mod, "replace_app", busy)
    for _ in range(5):
        assert world.run().startswith("waiting")
    assert world.builds() == 1 and world.state["attempts"] == {}
    world.patch.setattr(world.mod, "replace_app", real)
    assert world.run() == "installed " + tip
    assert world.builds() == 1 and label(world.app) == "built-2"
    assert "built" not in world.state and not world.paths.staging.exists()


@pytest.mark.parametrize("change", ["tampered", "replaced", "new commit"])
def test_a_kept_build_is_checked_again_before_use(world, change):
    world.ship(extra=world.counted)
    real = world.mod.replace_app
    world.patch.setattr(world.mod, "replace_app", lambda *_: (_ for _ in ()).throw(world.mod.Busy("x")))
    world.run()
    world.patch.setattr(world.mod, "replace_app", real)
    staged = world.paths.staging / world.app.name
    if change == "tampered":
        sig = json.loads((staged / "Contents/sig").read_text())
        (staged / "Contents/sig").write_text(json.dumps({**sig, "valid": False}))
        assert "signature is not valid" in world.run()
        assert label(world.app) == "original" and "built" not in world.state
        return
    if change == "replaced":
        staged.rename(world.home / "old")
        make_app(staged, "planted")
    else:
        world.ship("built-3", extra=world.counted)
    assert world.run().startswith("installed")
    assert world.builds() == 2
    assert label(world.app) == ("built-2" if change == "replaced" else "built-3")


def test_the_desktop_lock_is_held_during_the_exchange_and_then_gone(world):
    world.ship()
    real, seen = world.mod.exchange, []

    def exchange(first, second):
        with open(world.data / "desktop.lock") as other:
            with pytest.raises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            seen.append(other.read())
        real(first, second)

    world.patch.setattr(world.mod, "exchange", exchange)
    assert world.run().startswith("installed")
    assert seen == ["%d\nwattracker-updater\n\n" % os.getpid()]
    assert not [name for name in os.listdir(world.data) if "lock" in name]


def test_qt_respects_the_lock_and_recovers_after_a_crash(world):
    """The app's own lock class, against ours."""
    core = pytest.importorskip("PySide6.QtCore")
    path = str(world.data / "desktop.lock")

    def app_can_lock():
        lock = core.QLockFile(path)
        lock.setStaleLockTime(0)
        taken = lock.tryLock(0)
        if taken:
            lock.unlock()
        return taken

    with world.mod.desktop_lock(world.paths):
        assert not app_can_lock()
        assert Path(path).exists()
    assert app_can_lock()
    # An updater that was killed: its file stays, its flock does not.
    with world.mod.desktop_lock(world.paths):
        left = Path(path).read_text()
    Path(path).write_text(left)
    assert app_can_lock()
    # And the other way round.
    lock = core.QLockFile(path)
    lock.setStaleLockTime(0)
    assert lock.tryLock(0)
    with pytest.raises(world.mod.Busy):
        with world.mod.desktop_lock(world.paths):
            pass
    lock.unlock()


def test_an_app_opened_during_the_exchange_finds_the_lock_held(world):
    world.patch.setattr(world.mod, "LATE_START_S", 30)
    world.ship()
    real, polls = world.mod.exchange, []

    def exchange(first, second):
        real(first, second)
        world.processes.append((77, APP_COMMAND))

    def sleep(_seconds):
        polls.append((world.data / "desktop.lock").exists())
        world.processes.pop()

    world.patch.setattr(world.mod, "exchange", exchange)
    world.patch.setattr(world.mod, "time", SimpleNamespace(
        time=time.time, monotonic=time.monotonic, sleep=sleep))
    assert world.run().startswith("installed")
    assert polls == [True]


# --- what may be installed ----------------------------------------------


@pytest.mark.parametrize("sig, reason", [
    ({"team": "not set"}, "developer certificate"),
    ({"team": "ZZZZZ99999"}, "Team ID differs"),
    ({"id": "com.example.other"}, "bundle or Team ID differs"),
    ({"meets": []}, "signing requirement"),
])
def test_refuses_an_app_macos_would_treat_as_another(world, sig, reason):
    world.ship("bad", **sig)
    result = world.run()
    assert result.startswith("held") and reason in result
    assert label(world.app) == "original"
    # The same commit would build the same app: no second build.
    (world.home / "build-env").unlink()
    assert "gave up" in world.run()
    assert not (world.home / "build-env").exists()
    assert len(world.notices) == 1


def test_refuses_an_invalid_signature(world):
    world.ship("bad", valid=False)
    assert "signature is not valid" in world.run()
    assert label(world.app) == "original"


@pytest.mark.parametrize("head", [
    b"\xcf\xfa\xed\xfe\x07\x00\x00\x01",  # x86_64
    b"\xca\xfe\xba\xbe\x00\x00\x00\x02",  # universal
    b"#!/bin/sh",
])
def test_requires_an_arm64_executable(mod, tmp_path, head):
    binary = tmp_path / "x"
    binary.write_bytes(head + bytes(8))
    with pytest.raises(mod.Held):
        mod.check_arm64(binary)
    with pytest.raises(mod.Held):
        mod.check_build_python(binary)


@pytest.mark.skipif(sys.platform != "darwin", reason="needs codesign")
def test_the_real_codesign_output_is_understood(mod, tmp_path):
    system = Path("/System/Applications/Calculator.app")
    shown = mod.codesign("--display", "--requirements", "-", system)
    rule = mod.text(shown.stdout)[len("designated => "):]
    assert rule.startswith("identifier")
    assert mod.codesign("--verify", "-R=" + rule, system).returncode == 0
    assert mod.codesign("--verify", '-R=identifier "com.example.other"', system).returncode != 0
    # Ad-hoc needs no key, so no Keychain.
    app = tmp_path / "wattracker.app"
    make_app(app, "x")
    (app / "Contents/sig").unlink()
    shutil.copy("/usr/bin/true", app / "Contents/MacOS/wattracker")
    signed = mod.codesign("--force", "--sign", "-", "--timestamp=none", app)
    assert signed.returncode == 0, signed.stderr
    with pytest.raises(mod.Held, match="developer certificate"):
        mod.signature(app)


@pytest.mark.skipif(sys.platform != "darwin", reason="renamex_np is Apple's")
def test_exchange_swaps_directories_in_one_step(mod, tmp_path):
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
        (tmp_path / name / name).touch()
    mod.exchange(tmp_path / "a", tmp_path / "b")
    assert os.listdir(tmp_path / "a") == ["b"] and os.listdir(tmp_path / "b") == ["a"]
    with pytest.raises(FileNotFoundError):
        mod.exchange(tmp_path / "a", tmp_path / "missing")


def test_puts_the_old_app_back_when_the_new_one_does_not_verify(world):
    world.ship()
    real = fake_codesign

    def codesign(*arguments):
        if arguments == ("--verify", "--strict", world.app) and label(world.app) == "built-2":
            return subprocess.CompletedProcess(arguments, 1, b"", b"")
        return real(*arguments)

    world.patch.setattr(world.mod, "codesign", codesign)
    assert world.run().startswith("failed")
    assert label(world.app) == "original"
    assert world.state["installed_commit"] == world.first
    assert not world.paths.previous.exists()


def test_a_refusal_by_macos_is_explained_and_not_repeated(world):
    world.ship()

    def refuse(_first, _second):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    world.patch.setattr(world.mod, "exchange", refuse)
    assert "App Management" in world.run()
    assert label(world.app) == "original"
    assert "gave up" in world.run()


@pytest.mark.parametrize("breakage", ["link", "world-writable", "missing"])
def test_refuses_an_unsafe_app_path(world, breakage):
    world.ship()
    if breakage == "world-writable":
        world.app.parent.chmod(0o777)
    else:
        real = world.app.with_name("real")
        world.app.rename(real)
        if breakage == "link":
            world.app.symlink_to(real)
    assert world.run().startswith("held")
    assert not (world.home / "build-env").exists()


def test_refuses_a_planted_updater_directory(world, tmp_path):
    shutil.rmtree(world.paths.root)
    world.paths.root.symlink_to(tmp_path)
    with pytest.raises(world.mod.Held):
        world.mod.private_dir(world.paths.root)


# --- the database -------------------------------------------------------


def backups(world):
    folder = world.data / "backups"
    return sorted(os.listdir(folder)) if folder.exists() else []


def test_no_backup_without_a_schema_change(world):
    write_db(world)
    world.ship()
    assert world.run().startswith("installed")
    assert backups(world) == []


def test_backs_up_before_a_schema_change_and_keeps_two_of_its_own(world):
    database = write_db(world)
    folder = world.data / "backups"
    folder.mkdir()
    ours = ["auto-update-20260101-000000-schema37-to-38.db",
            "auto-update-20260201-000000-schema38-to-39.db"]
    others = ["wattracker-20260101-000000-daily.db", "auto-update-notes.db",
              "auto-update-20260101-000000-schema1-to-2.db.bak"]
    for name in ours + others:
        (folder / name).write_text("x")
    (folder / "auto-update-20250101-000000-schema1-to-2.db").mkdir()
    (folder / "auto-update-20260301-000000-schema1-to-2.db.partial").write_text("killed run")
    before = database.read_bytes()

    world.ship(files={"wattracker/db.py": "SCHEMA_VERSION = 40\n"})
    assert world.run().startswith("installed")
    left = backups(world)
    new = [n for n in left if n.endswith("schema39-to-40.db")]
    assert len(new) == 1
    assert set(left) == {*others, ours[1], new[0], "auto-update-20250101-000000-schema1-to-2.db"}
    copy = sqlite3.connect(folder / new[0])
    assert copy.execute("SELECT count(*) FROM rides").fetchone() == (3,)
    assert copy.execute("PRAGMA user_version").fetchone() == (39,)
    copy.close()
    assert (folder / new[0]).stat().st_mode & 0o777 == 0o600
    assert database.read_bytes() == before


def test_the_backup_includes_rows_still_in_the_wal(world):
    database = write_db(world)
    writer = sqlite3.connect(database)
    writer.execute("INSERT INTO rides VALUES (99)")
    writer.commit()
    world.mod.back_up(world.paths, 39, 40)
    copy = sqlite3.connect(world.data / "backups" / backups(world)[0])
    assert copy.execute("SELECT count(*) FROM rides").fetchone() == (4,)
    copy.close()
    writer.close()


def test_no_exchange_when_the_backup_fails(world):
    write_db(world)
    (world.data / "backups").symlink_to(world.home)
    world.ship(files={"wattracker/db.py": "SCHEMA_VERSION = 40\n"})
    assert world.run().startswith("failed")
    assert label(world.app) == "original"


def test_no_backup_without_enough_disk_space(world):
    write_db(world)
    world.patch.setattr(world.mod, "BACKUP_SPARE_BYTES", 1 << 60)
    world.ship(files={"wattracker/db.py": "SCHEMA_VERSION = 40\n"})
    assert "disk space" in world.run()
    assert label(world.app) == "original" and backups(world) == []


def test_a_corrupt_database_is_not_a_verified_backup(world):
    database = write_db(world, rows=5000)
    connection = sqlite3.connect(database)
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    connection.close()
    with open(database, "r+b") as raw:
        raw.seek(3 * 4096)
        raw.write(b"\xff" * 4096)
    with pytest.raises(world.mod.Failed):
        world.mod.back_up(world.paths, 39, 40)
    assert backups(world) == []


def test_never_installs_an_app_older_than_the_database(world):
    write_db(world, schema=41)
    world.ship(files={"wattracker/db.py": "SCHEMA_VERSION = 40\n"})
    assert "schema v41" in world.run()
    assert label(world.app) == "original"


@pytest.mark.parametrize("line", ["SCHEMA_VERSION: int = 40", "SCHEMA_VERSION:Final[int]=40  # note"])
def test_reads_an_annotated_schema_version(world, line):
    write_db(world, schema=41)
    world.ship(files={"wattracker/db.py": line + "\n"})
    assert "schema v41 but this commit only knows v40" in world.run()


@pytest.mark.parametrize("line", [
    "SCHEMA_VERSION = BASE + 1", "SCHEMA_VERSION = 40\nSCHEMA_VERSION = 41", "", "SCHEMA_VERSION = '40'"])
def test_holds_a_commit_whose_schema_cannot_be_read(world, line):
    write_db(world, schema=41)
    world.ship(files={"wattracker/db.py": line + "\n"}, extra=world.counted)
    assert "which database schema" in world.run()
    assert label(world.app) == "original" and world.builds() == 0


def test_a_ride_saved_after_the_backup_stops_the_exchange(world):
    database = write_db(world)
    world.ship(files={"wattracker/db.py": "SCHEMA_VERSION = 40\n"})
    real = world.mod.protect_database

    def then_ride(*arguments):
        mark = real(*arguments)
        with sqlite3.connect(database) as db:
            db.execute("INSERT INTO rides VALUES (99)")
        db.close()
        return mark

    world.patch.setattr(world.mod, "protect_database", then_ride)
    assert "database changed" in world.run()
    assert label(world.app) == "original" and world.state["attempts"] == {}


# --- failures -----------------------------------------------------------


def test_failed_builds_are_spaced_out_capped_and_reported_once(world):
    world.ship(extra="echo x >> '%s'; exit 7" % (world.home / "tries"))
    clock = [time.time()]
    world.patch.setattr(world.mod, "time", SimpleNamespace(
        time=lambda: clock[0], monotonic=time.monotonic, sleep=time.sleep,
        strftime=time.strftime, gmtime=time.gmtime))
    tries = []
    for _ in range(12):
        world.run()
        tries.append(len((world.home / "tries").read_text().split()))
        clock[0] += 1800
    assert tries == [1, 1, 2, 2, 2, 2, 3, 3, 3, 3, 3, 3]
    assert len(world.notices) == 1 and "exit 7" in world.notices[0]
    assert "gave up on this commit: the build failed" in world.state["last_result"]
    # run-now asks for one more round; a new commit starts afresh.
    world.paths.retry.touch()
    assert "exit 7" in world.run()
    tip = world.ship("fixed")
    assert world.run() == "installed " + tip


def test_a_crash_mid_build_still_counts_as_an_attempt(world):
    world.ship()

    def crash(*_arguments):
        assert world.state["attempts"]["count"] == 1  # Already on disk.
        raise RuntimeError("boom")

    world.patch.setattr(world.mod, "build", crash)
    assert "boom" in world.run()
    assert world.state["attempts"]["count"] == 1


def test_a_build_that_hangs_is_stopped(world):
    world.patch.setattr(world.mod, "BUILD_TIMEOUT_S", 0.2)
    world.ship(extra="sleep 60")
    assert "took longer" in world.run()


def test_a_long_standstill_is_reported(world):
    state = world.state
    state["current_at"] = time.time() - 4 * 24 * 3600
    world.mod.write_json(world.paths.state, state)
    world.ship()
    world.processes.append((77, "python -m wattracker"))
    world.run()
    world.run()
    assert len(world.notices) == 1 and "server is running" in world.notices[0]


def test_only_one_run_at_a_time(world):
    with world.mod.single_instance(world.paths):
        with pytest.raises(world.mod.Busy):
            with world.mod.single_instance(world.paths):
                pass


def test_sigterm_stops_the_build_and_saves_the_state(world):
    started = world.home / "started"
    world.ship(extra="touch '%s'; sleep 60" % started)
    world.patch.setattr(world.mod.os, "umask", lambda mask: mask)
    sent = []

    def processes():
        # Asked repeatedly during a build: the signal is sent from inside the
        # wait for it, once the build is known to run, however slow the machine.
        if started.exists() and not sent:
            sent.append(True)
            os.kill(os.getpid(), signal.SIGTERM)
        return [(1, "launchd")]

    world.patch.setattr(world.mod, "list_processes", processes)
    before = signal.getsignal(signal.SIGTERM)
    try:
        assert world.mod.main(["run"]) == 1
    finally:
        signal.signal(signal.SIGTERM, before)
    assert sent and world.state["last_result"] == "stopped by macOS"
    assert world.state["attempts"] == {} and label(world.app) == "original"


# --- interrupted exchanges ----------------------------------------------


def die_at(world, step):
    """Run in a child that dies, as in a power loss, at the given step from the
    moment the exchange is put on record. Returns whether it got that far."""
    child = os.fork()
    if child:
        code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
        assert code in (0, 9)
        return code == 9
    try:
        mod, passed, inside = world.mod, [None], [False]

        def tick():
            if passed[0] is not None and not inside[0]:
                passed[0] += 1
                if passed[0] == step:
                    os._exit(9)

        def watch(owner, name):
            real = getattr(owner, name)

            def watched(*arguments, **options):
                tick()
                # One step each: the stand-in for the atomic exchange on other
                # systems is several renames, which macOS never shows.
                nested = inside[0]
                inside[0] = nested or name in ("rmtree", "exchange")
                try:
                    result = real(*arguments, **options)
                finally:
                    inside[0] = nested
                tick()
                return result
            setattr(owner, name, watched)

        def write_json(path, value, real=mod.write_json):
            if path == world.paths.swap:
                passed[0] = 0
            real(path, value)

        mod.write_json = write_json
        for owner, name in ((mod, "exchange"), (mod, "full_sync"), (os, "rename"),
                            (os, "replace"), (os, "unlink"), (shutil, "rmtree")):
            watch(owner, name)
        world.run()
        os._exit(0)
    finally:
        os._exit(1)


@pytest.mark.timeout(300)  # Some forty small updates in a row.
def test_a_power_loss_at_any_step_keeps_the_old_app(world):
    """Kill the updater at every step in turn, then let the next run recover."""
    step, moved = 0, set()
    while True:
        step += 1
        old, new = label(world.app), "v%d" % step
        (world.home / "tries").unlink(missing_ok=True)
        tip = world.ship(new, extra=world.counted)
        died = die_at(world, step)
        # At no moment is the old app gone.
        kept = [world.app, *world.paths.staging.glob("*"), *world.paths.previous.glob("*")]
        assert old in map(label, kept), step
        moved.add(label(world.app) == new)
        if died:
            world.paths.retry.touch()  # Only to skip the wait between attempts.
            result = world.run()
            assert result in ("up to date", "installed " + tip), (step, result)
        assert label(world.app) == new, step
        assert [label(p) for p in world.paths.previous.iterdir()] == [old], step
        assert world.state["installed_commit"] == tip, step
        assert not world.paths.swap.exists() and not world.paths.staging.exists(), step
        assert world.builds() == 1, step
        if not died:
            break
    assert step > 12 and moved == {True, False}


@pytest.fixture
def crashed(world):
    """The power went right after the exchange."""
    world.tip = world.ship()
    real = world.mod.exchange

    def exchange(first, second):
        real(first, second)
        os._exit(9)

    child = os.fork()
    if not child:
        try:
            world.mod.exchange = exchange
            world.run()
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 9
    assert label(world.app) == "built-2" and world.state["installed_commit"] == world.first
    return world


def test_recovery_reports_the_update_it_finishes(crashed):
    crashed.processes.append((77, APP_COMMAND))  # The rider was first.
    assert crashed.run() == "up to date"
    assert crashed.state["installed_commit"] == crashed.tip
    assert [label(p) for p in crashed.paths.previous.iterdir()] == ["original"]
    assert len(crashed.notices) == 1 and crashed.tip[:7] in crashed.notices[0]


def test_recovery_undoes_an_exchange_that_does_not_verify(crashed):
    sig = json.loads((crashed.app / "Contents/sig").read_text())
    (crashed.app / "Contents/sig").write_text(json.dumps({**sig, "valid": False}))
    crashed.processes.append((77, APP_COMMAND))
    assert crashed.run().startswith("waiting")
    assert label(crashed.paths.staging / crashed.app.name) == "original"
    crashed.processes.pop()
    assert "the old one is back" in crashed.run()
    assert label(crashed.app) == "original"
    assert crashed.state["installed_commit"] == crashed.first


def test_an_old_app_that_cannot_be_put_back_yet_is_not_deleted(world):
    world.ship()
    real, calls = world.mod.exchange, []

    def exchange(first, second):
        calls.append(first)
        if len(calls) == 2:
            raise PermissionError(errno.EPERM, "Operation not permitted")
        real(first, second)

    def codesign(*arguments):
        if arguments == ("--verify", "--strict", world.app) and label(world.app) == "built-2":
            return subprocess.CompletedProcess(arguments, 1, b"", b"")
        return fake_codesign(*arguments)

    world.patch.setattr(world.mod, "exchange", exchange)
    world.patch.setattr(world.mod, "codesign", codesign)
    assert "could not put the old app back" in world.run()
    assert label(world.paths.staging / world.app.name) == "original"
    assert "the old one is back" in world.run()
    assert label(world.app) == "original" and not world.paths.staging.exists()


def test_recovery_keeps_the_old_app_after_a_replacement_by_hand(crashed):
    shutil.rmtree(crashed.app)
    make_app(crashed.app, "by hand")
    crashed.processes.append((77, APP_COMMAND))
    crashed.run()
    assert label(crashed.app) == "by hand"
    assert [label(p) for p in crashed.paths.previous.iterdir()] == ["original"]


def test_a_damaged_exchange_record_deletes_neither_app(crashed):
    crashed.paths.swap.write_text("{")
    crashed.processes.append((77, APP_COMMAND))
    crashed.run()
    kept, = crashed.paths.root.glob("kept-*")
    assert label(kept / crashed.app.name) == "original"
    assert str(kept) in crashed.notices[0]


def test_install_after_a_crash_keeps_the_old_app(crashed):
    crashed.paths.state.write_text("{")
    mod = crashed.mod
    for name, value in (("platform", SimpleNamespace(machine=lambda: "arm64")),
                        ("find_app", lambda: crashed.app)):
        crashed.patch.setattr(mod, name, value)
    crashed.patch.setattr(mod.sys, "platform", "darwin")
    crashed.patch.setattr(mod.os, "umask", lambda mask: mask)
    assert mod.main(["install", "--installed-commit", crashed.tip]) == 0
    assert [label(p) for p in crashed.paths.previous.iterdir()] == ["original"]


def test_the_new_app_is_on_disk_before_the_exchange(world):
    world.ship()
    order = []
    for name in ("flush_tree", "exchange"):
        real = getattr(world.mod, name)
        world.patch.setattr(world.mod, name, lambda *a, real=real, name=name: (
            order.append((name, label(a[0]))), real(*a)))
    world.run()
    assert order == [("flush_tree", "built-2"), ("exchange", "built-2")]


def test_flushes_every_file_of_a_bundle(world, tmp_path):
    app = tmp_path / "x.app"
    make_app(app, "x")
    (app / "link").symlink_to("/nowhere")
    synced = []
    real = os.fsync
    world.patch.setattr(world.mod.os, "fsync", lambda fd: (synced.append(os.fstat(fd).st_ino), real(fd)))
    world.mod.flush_tree(app)
    expected = {p.stat().st_ino for p in [app, *app.rglob("*")] if not p.is_symlink()}
    assert expected <= set(synced)


# --- damaged files ------------------------------------------------------


STATE_DAMAGE = [
    None, "", "{", "[]", "{}", "null", b"\xff\xfe", "[" * 100000, "directory",
    '{"installed_commit": "main"}', '{"installed_commit": 7}',
    '{"installed_commit": "SHA", "attempts": "x"}', '{"installed_commit": "SHA", "attempts": {"count": 1}}',
    '{"installed_commit": "SHA", "current_at": "x"}', '{"installed_commit": "SHA", "current_at": NaN}',
    '{"installed_commit": "SHA", "current_at": 1%s}' % ("0" * 400),
    '{"installed_commit": "SHA", "notified": 3}', '{"installed_commit": "SHA", "built": []}',
    '{"installed_commit": "SHA", "last_result": "\\ud800"}',
]
CONFIG_DAMAGE = [None, "", "[]", "{}", '{"app": 1, "build_python": "/p"}', '{"app": "x", "build_python": "/p"}']


@pytest.mark.parametrize("name, content", [
    *(("state", c) for c in STATE_DAMAGE), *(("config", c) for c in CONFIG_DAMAGE)],
    ids=lambda value: repr(value)[:40])
def test_damaged_files_are_reported_and_can_be_repaired(fresh, capsys, name, content):
    world, main = fresh, fresh.mod.main
    assert main(["install", "--installed-commit", world.first]) == 0
    tip = world.ship()

    def damage():
        path = getattr(world.paths, name)
        world.mod.remove(path)
        if content == "directory":
            path.mkdir()
        elif isinstance(content, bytes):
            path.write_bytes(content)
        elif content is not None:
            path.write_text(content.replace("SHA", world.first))

    damage()
    before = signal.getsignal(signal.SIGTERM)
    try:
        assert [main(["run"]) for _ in range(3)] == [1, 1, 1]
    finally:
        signal.signal(signal.SIGTERM, before)
    message = name + ".json is missing or damaged"
    assert len(world.notices) == 1 and message in world.notices[0]
    assert message in world.paths.log.read_text()
    assert label(world.app) == "original"
    capsys.readouterr()
    assert main(["status"]) == 1
    assert message in capsys.readouterr().out

    assert main(["install", "--installed-commit", world.first]) == 0
    assert world.run() == "installed " + tip
    damage()
    assert main(["uninstall"]) == 0
    assert not world.paths.root.exists() and not world.paths.plist.exists()


def test_a_full_disk_does_not_stop_the_cleanup(world):
    world.ship(extra="echo junk > junk; exit 3")
    real, writes = world.mod.write_private, []

    def full(path, data):
        writes.append(path)
        if path == world.paths.state and len(writes) > 1:
            raise OSError(errno.ENOSPC, "No space left on device")
        real(path, data)

    world.patch.setattr(world.mod, "write_private", full)
    world.run()
    assert (world.home / "build-env").exists()  # It did build.
    assert not (world.paths.repo / "junk").exists() and not world.paths.tmp.exists()
    for _ in range(3):
        world.run()
    assert len([n for n in world.notices if "Cannot save" in n]) == 1


def test_one_failing_cleanup_step_does_not_stop_the_others(world):
    real = world.mod.git

    def git(paths, *arguments, **options):
        if arguments[0] == "clean":
            raise world.mod.GitError("clean failed")
        return real(paths, *arguments, **options)

    world.patch.setattr(world.mod, "git", git)
    assert world.run() == "up to date"
    assert not world.paths.tmp.exists() and world.state["last_result"] == "up to date"


def test_a_full_disk_after_the_exchange_does_not_lose_the_old_app(world):
    tip = world.ship()
    real = world.mod.write_private

    def full(path, data):
        if path == world.paths.state and b'"%s"' % tip.encode() in data and world.paths.swap.exists():
            raise OSError(errno.ENOSPC, "No space left on device")
        real(path, data)

    world.patch.setattr(world.mod, "write_private", full)
    world.run()
    world.run()
    assert [label(p) for p in world.paths.previous.iterdir()] == ["original"]
    world.patch.setattr(world.mod, "write_private", real)
    assert world.run() == "up to date"
    assert world.state["installed_commit"] == tip and not world.paths.swap.exists()


def test_leftover_temporary_files_are_removed(world):
    (world.paths.root / ".state.json.0123abcd").write_text("x")
    (world.data / ".desktop.lock.0123456789abcdef").write_text("x")
    world.ship()
    assert world.run().startswith("installed")
    assert not list(world.paths.root.glob(".state*")) and os.listdir(world.data) == []


# --- a newer updater ----------------------------------------------------


def test_a_new_updater_is_announced_once_and_never_installed(world):
    new = SCRIPT.read_text() + "\n# newer\n"
    tip = world.ship(files={"scripts/macos_auto_update.py": new})
    assert world.run() == "installed " + tip  # App updates go on meanwhile.
    assert "install command" in world.notices[0]  # And do not delay the news.
    assert world.paths.script.read_bytes() == SCRIPT.read_bytes()
    assert world.state["updater_outdated"] is True
    world.paths.retry.touch()
    world.run()
    asked = [n for n in world.notices if "install command" in n]
    assert len(asked) == 1
    world.commit({"scripts/macos_auto_update.py": new + "# again\n"})
    world.run()
    world.run()
    assert len([n for n in world.notices if "install command" in n]) == 2
    world.commit({"scripts/macos_auto_update.py": SCRIPT.read_text()})
    world.run()
    assert world.state["updater_outdated"] is False


def test_an_updater_without_green_checks_is_not_announced(world):
    world.runs = [("tests", "failure")]
    world.commit({"scripts/macos_auto_update.py": "syntax error("})
    assert world.run() == "up to date" and world.notices == []
    world.runs = GOOD
    world.run()
    assert len(world.notices) == 1


@pytest.mark.skipif(not os.access("/usr/bin/python3", os.X_OK), reason="no system python3")
def test_runs_under_the_system_python():
    result = subprocess.run(["/usr/bin/python3", "-I", "-B", str(SCRIPT), "self-check"],
                            capture_output=True, text=True)
    assert (result.returncode, result.stdout) == (0, "ok\n"), result.stderr


# --- commands -----------------------------------------------------------


@pytest.fixture
def fresh(world):
    shutil.rmtree(world.paths.root)
    world.patch.setattr(world.mod.sys, "platform", "darwin")
    world.patch.setattr(world.mod.platform, "machine", lambda: "arm64")
    world.patch.setattr(world.mod.os, "umask", lambda mask: mask)
    world.patch.setattr(world.mod, "find_app", lambda: world.app)
    return world


def test_install_status_run_now_uninstall(fresh, capsys):
    world, main = fresh, fresh.mod.main
    assert main(["status"]) == 1
    assert main(["install", "--installed-commit", world.first[:10]]) == 0
    assert world.state["installed_commit"] == world.first
    plist = plistlib.loads(world.paths.plist.read_bytes())
    # The agent runs the private copy, never a file in a checkout.
    assert plist["ProgramArguments"][1:] == ["-I", "-B", str(world.paths.script), "run"]
    assert plist["StartInterval"] == 1800 and plist["RunAtLoad"] and plist["Nice"] == 10
    assert world.paths.script.read_bytes() == SCRIPT.read_bytes()
    assert world.paths.root.stat().st_mode & 0o777 == 0o700
    assert [call[0] for call in world.launched] == ["bootout", "bootstrap"]

    capsys.readouterr()
    assert main(["status"]) == 0
    shown = capsys.readouterr().out
    assert world.first in shown and "outdated" not in shown
    world.commit({"scripts/macos_auto_update.py": "# newer"})
    world.run()
    capsys.readouterr()
    assert main(["status"]) == 0
    assert "outdated; run install again" in capsys.readouterr().out
    assert main(["run-now"]) == 0
    assert world.launched[-1][0] == "kickstart" and world.paths.retry.exists()

    # Reinstalling keeps the recorded commit.
    assert main(["install"]) == 0
    assert world.state["installed_commit"] == world.first

    assert main(["uninstall"]) == 0
    assert world.first in capsys.readouterr().out
    assert not world.paths.root.exists() and not world.paths.plist.exists()
    assert label(world.app) == "original" and world.data.is_dir()


def test_uninstall_leaves_files_it_did_not_create(fresh):
    assert fresh.mod.main(["install", "--installed-commit", fresh.first]) == 0
    (fresh.paths.root / "mine.txt").write_text("keep")
    assert fresh.mod.main(["uninstall"]) == 0
    assert os.listdir(fresh.paths.root) == ["mine.txt"]


@pytest.mark.parametrize("record", ["{}", "damaged"])
def test_uninstall_keeps_the_app_set_aside_by_an_unsettled_swap(fresh, capsys, record):
    """The staged bundle may be the only app that still opens."""
    assert fresh.mod.main(["install", "--installed-commit", fresh.first]) == 0
    make_app(fresh.paths.staging / fresh.app.name, "only good copy")
    fresh.paths.swap.write_text(record)
    assert fresh.mod.main(["uninstall"]) == 0
    (kept,) = fresh.paths.root.iterdir()
    assert kept.name.startswith("kept-") and str(kept) in capsys.readouterr().out
    assert label(kept / fresh.app.name) == "only good copy"


@pytest.mark.parametrize("commit", [None, "main", "--upload-pack=x", "f" * 40, "abc"])
def test_install_needs_a_real_commit_of_main(fresh, commit):
    arguments = ["--installed-commit=" + commit] if commit else []
    assert fresh.mod.main(["install", *arguments]) == 1
    assert fresh.launched == [] and not fresh.paths.plist.exists()


def test_install_refuses_a_commit_that_left_main(fresh):
    assert fresh.mod.main(["install", "--installed-commit", fresh.first]) == 0
    dropped = fresh.ship()
    fresh.mod.fetch_main(fresh.paths)
    fresh.git("reset", "-q", "--hard", fresh.first)
    fresh.launched.clear()
    assert fresh.mod.main(["install", "--installed-commit", dropped]) == 1
    assert fresh.launched == [] and fresh.state["installed_commit"] == fresh.first


def test_install_refuses_an_ad_hoc_app(fresh):
    shutil.rmtree(fresh.app)
    make_app(fresh.app, "adhoc", team="not set")
    assert fresh.mod.main(["install", "--installed-commit", fresh.first]) == 1
    assert fresh.launched == []


# --- packaging/build-macos.sh -------------------------------------------


@pytest.mark.parametrize("skip", [False, True])
def test_build_script_skips_only_when_asked(tmp_path, skip):
    """Run the real script with stand-ins for Python and Apple's tools."""
    (tmp_path / "packaging").mkdir()
    shutil.copy(ROOT / "packaging/build-macos.sh", tmp_path / "packaging")
    tools, calls = tmp_path / "bin", tmp_path / "calls"
    tools.mkdir()
    record = '#!/bin/bash\necho "$(basename "$0") $*" >> "%s"\n' % calls
    python = record + (
        'case "$*" in\n'
        '  *platform.machine*) echo arm64;;\n'
        '  "-m venv "*) mkdir -p "$3/bin"; cp "$0" "$3/bin/python";;\n'
        '  *PyInstaller*) mkdir -p dist/wattracker.app;;\n'
        'esac\n')
    for path, body in {
        tools / "python": python, tools / "uname": "#!/bin/bash\necho Darwin\n",
        tools / "ditto": record, tools / "hdiutil": record + 'touch "${@: -1}"\n',
        tools / "shasum": record + "echo hash\n", tmp_path / "packaging/sign-macos.sh": record,
    }.items():
        path.write_text(body)
        path.chmod(0o755)
    env = {"PATH": "%s:/usr/bin:/bin" % tools, "WATTRACKER_BUILD_PYTHON": str(tools / "python")}
    if skip:
        env.update(WATTRACKER_BUILD_SKIP_TESTS="1", WATTRACKER_BUILD_SKIP_DMG="1")
    result = subprocess.run(["/bin/bash", str(tmp_path / "packaging/build-macos.sh")],
                            env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    done = calls.read_text()
    assert ("-m pytest" in done) is not skip
    assert ("hdiutil" in done) is not skip
    for always in ("-m PyInstaller", "sign-macos.sh", "smoke_frozen_macos.py"):
        assert always in done
