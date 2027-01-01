"""restart.sh must only ever signal a wattracker server (#579).

The script signals what it selects, and the machine running this suite can be
running the real server. So no test here lets it see or signal a real process:

* BASH_ENV replaces ps, lsof, pgrep, kill and sleep with functions over a fake
  process table, and the kill builtin is disabled;
* PATH holds only a few harmless tools, so no external kill is reachable;
* the fake PIDs are above every platform's maximum, so even a stub that failed
  to load could not reach a process;
* HOME, the repository root, the PID file and the port belong to the test.
"""
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "restart.sh"
BASH = "/bin/bash"
TOOLS = ("cat", "cut", "dirname", "grep", "rm", "sort", "tail", "tr")

pytestmark = pytest.mark.skipif(
    os.name == "nt" or not os.path.exists(BASH), reason="restart.sh is a bash script"
)

# Linux tops out at 4194304 and macOS at 99999.
PID = 900000001
OTHER = 900000002
THIRD = 900000003

STUBS = r"""
enable -n kill
echo loaded >>"$FAKE/loaded"
ps() {
  local pid="" fields="" line="" field wide=""
  while [ "$#" -gt 0 ]; do
    case "$1" in
      -p) pid="$2"; shift 2 ;;
      -o) fields="$fields ${2%=}"; shift 2 ;;
      -ww) wide=1; shift ;;
      *) echo "unexpected ps argument: $1" >>"$FAKE/errors"; return 2 ;;
    esac
  done
  [ -d "$FAKE/procs/$pid" ] || return 1
  for field in $fields; do
    case "$field" in
      pid) line="$line $pid" ;;
      command)
        # without -ww, ps may cut this to the width of the terminal
        [ -n "$wide" ] || echo "ps -o command= without -ww" >>"$FAKE/errors"
        line="$line $(cat "$FAKE/procs/$pid/command")" ;;
      *) line="$line $(cat "$FAKE/procs/$pid/$field")" ;;
    esac
  done
  # a start time that reads differently every time
  if [ -e "$FAKE/procs/$pid/jitter" ]; then
    case "$fields" in *lstart*) echo "$line." >"$FAKE/procs/$pid/lstart" ;; esac
  fi
  line="${line# }"
  case "$line" in *[!\ ]*) printf '%s\n' "$line" ;; esac
}
lsof() {
  local dir found=1
  [ "$*" = "-ti tcp:$WATTRACKER_PORT -sTCP:LISTEN" ] || echo "unexpected lsof: $*" >>"$FAKE/errors"
  for dir in "$FAKE"/procs/*; do
    if [ -e "$dir/listening" ]; then echo "${dir##*/}"; found=0; fi
  done
  [ ! -e "$FAKE/exits-after-lsof" ] || rm -rf "$FAKE/procs/$(cat "$FAKE/exits-after-lsof")"
  return "$found"
}
pgrep() {
  local dir found=1
  [ "$1" = -f ] || echo "unexpected pgrep: $*" >>"$FAKE/errors"
  for dir in "$FAKE"/procs/*; do
    if [ -e "$dir/pgrep" ] || grep -Eq -e "$2" "$dir/command"; then echo "${dir##*/}"; found=0; fi
  done
  return "$found"
}
kill() {
  local signal="${1#-}" pid="$2" dir="$FAKE/procs/$2"
  [ -d "$dir" ] && [ ! -e "$dir/other-user" ] || return 1
  [ "$signal" != 0 ] || return 0
  echo "$signal $pid" >>"$FAKE/signals"
  case "$(cat "$dir/on-$signal" 2>/dev/null || true)" in
    ignore) ;;
    close-port) rm -f "$dir/listening" ;;
    new-command) echo "/usr/bin/vim notes.txt" >"$dir/command" ;;
    new-start) echo later >"$dir/lstart"; rm "$dir/on-$signal" ;;
    reuse) echo "/usr/bin/vim notes.txt" >"$dir/command"; echo later >"$dir/lstart" ;;
    *) rm -rf "$dir" ;;
  esac
}
sleep() { :; }
# log() calls date, which places a PID swap between identifying and signalling
date() {
  local dir
  for dir in "$FAKE"/procs/*; do
    [ ! -e "$dir/reused-on-log" ] || echo "/usr/bin/vim notes.txt" >"$dir/command"
  done
  echo 00:00:00
}
# start() launches in the background, so wait for it
curl() { until [ -e "$FAKE/launched" ]; do :; done; }
nohup() { echo "$*" >"$FAKE/launched"; }
"""


class Box:
    def __init__(self, tmp_path, port):
        self.fake = tmp_path / "fake"
        (self.fake / "procs").mkdir(parents=True)
        self.root = tmp_path / "repo"
        (self.root / "scripts").mkdir(parents=True)
        self.script = self.root / "scripts" / "restart.sh"
        shutil.copy2(SCRIPT, self.script)
        python = self.root / ".venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text("#!/bin/sh\nexit 1\n")
        python.chmod(0o755)
        self.python = str(python)
        self.pid_file = self.root / ".wattracker.pid"
        tools = tmp_path / "tools"
        tools.mkdir()
        for tool in TOOLS:
            found = shutil.which(tool)
            assert found, tool
            (tools / tool).symlink_to(found)
        stubs = tmp_path / "stubs.bash"
        stubs.write_text(STUBS)
        home = tmp_path / "home"
        home.mkdir(exist_ok=True)
        self.env = {
            "BASH_ENV": str(stubs),
            "FAKE": str(self.fake),
            "HOME": str(home),
            "PATH": str(tools),
            "WATTRACKER_PORT": str(port),
            "WATTRACKER_HOST": "127.0.0.1",
            "WATTRACKER_TERM_TIMEOUT": "2",
            "WATTRACKER_START_TIMEOUT": "2",
        }

    def process(self, pid, command, *flags, ppid=1, program="python3.12",
                on_term=None, on_kill=None):
        directory = self.fake / "procs" / str(pid)
        directory.mkdir()
        (directory / "command").write_text(command + "\n")
        (directory / "lstart").write_text("Fri Jan  1 09:00:00 2027\n")
        (directory / "ucomm").write_text(f"{program}\n")
        (directory / "ppid").write_text(f"{ppid}\n")
        for flag in flags:
            (directory / flag).touch()
        if on_term:
            (directory / "on-TERM").write_text(on_term)
        if on_kill:
            (directory / "on-KILL").write_text(on_kill)

    def run(self, action):
        result = subprocess.run(
            [BASH, str(self.script), action], cwd=self.root, env=self.env,
            capture_output=True, text=True, timeout=60,
        )
        assert (self.fake / "loaded").exists(), "the stubs did not load"
        errors = self.fake / "errors"
        assert not errors.exists(), errors.read_text()
        return result.returncode, result.stdout + result.stderr

    @property
    def signals(self):
        log = self.fake / "signals"
        return log.read_text().splitlines() if log.exists() else []

    @property
    def launched(self):
        return (self.fake / "launched").exists()

    def alive(self, pid):
        return (self.fake / "procs" / str(pid)).exists()


def running(output):
    return re.search(rf" running \(PID\(s\): ?{PID}\b", output)


@pytest.fixture
def box(tmp_path):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    return Box(tmp_path, port)


VENV = "/Users/rider/repos/wattracker/.venv/bin"
FRAMEWORK = (
    "/opt/homebrew/Cellar/python@3.12/3.12.13/Frameworks/Python.framework"
    "/Versions/3.12/Resources/Python.app/Contents/MacOS/Python"
)

SERVERS = [
    f"{VENV}/python -m wattracker",
    f"{VENV}/python3.12 -m wattracker --headless",
    f"{FRAMEWORK} -m wattracker",
    "python -m wattracker",
    ".venv/bin/python -m wattracker",
    "/Users/rider/My Repos/wat tracker/.venv/bin/python -m wattracker",
    "/Users/r/My - Repos/wt/.venv/bin/python -m wattracker",
    "/usr/bin/python3.12d -m wattracker",
    "/usr/local/bin/python3-intel64 -m wattracker",
    f"{VENV}/python -u -X dev -W ignore -m wattracker",
    f"{VENV}/python -Im wattracker",
    f"{VENV}/python -mwattracker",
    f"{VENV}/python {VENV}/wattracker",
    f"{VENV}/python3.12 {VENV}/wattracker --headless",
    f"{FRAMEWORK} {VENV}/wattracker --headless",
    f"{VENV}/python {VENV}/uvicorn wattracker.server:app",
    f"{VENV}/python {VENV}/uvicorn --port 8000 wattracker.server:app --reload",
    f"{VENV}/python -m uvicorn wattracker.server:app --host 0.0.0.0",
    "/Applications/wattracker.app/Contents/MacOS/wattracker",
    "/Applications/Wattracker 2.app/Contents/MacOS/wattracker --headless",
    "/opt/wattracker/wattracker",
    "dist/wattracker/wattracker --headless",
    "./wattracker --headless",
]

# Each with the program name the kernel reports (`ps -o ucomm=`).
FOREIGN = [
    ("sleep 600", "sleep"),
    (f"{VENV}/python -m http.server 8000", "python3.12"),
    (f"{VENV}/python -m wattracker_connector", "python3.12"),
    (f"{VENV}/python -m pytest -k wattracker tests", "python3.12"),
    (f"{VENV}/python {VENV}/wattracker-restore", "python3.12"),
    (f"{VENV}/python {VENV}/uvicorn other.server:app", "python3.12"),
    ("/ci/_work/wattracker/wattracker/.venv/bin/python -m http.server", "python3.12"),
    ("/ci/_work/wattracker/wattracker/run.sh", "bash"),
    ("/Applications/wattracker.app/Contents/Frameworks/QtWebEngineProcess --type=gpu",
     "QtWebEngineProc"),
    ("/Applications/Docker.app/Contents/MacOS/com.docker.backend", "com.docker.backe"),
    # an orphaned uvicorn worker: nothing says whose it was
    (f"{VENV}/python -c from multiprocessing.spawn import spawn_main; "
     "spawn_main(tracker_fd=5)", "python3.12"),
    ("(Python)", "Python"),
    ("[python] <defunct>", "python"),
    # These only quote a server's command line.
    (f"/bin/zsh -c cd /tmp && {VENV}/python -m wattracker", "zsh"),
    (f"/usr/bin/vim {VENV}/python -m wattracker", "vim"),
    ("grep -r -- -m wattracker docs", "grep"),
    ("/usr/bin/codesign -v /Applications/wattracker.app/Contents/MacOS/wattracker",
     "codesign"),
]

# These may be servers, but the script cannot tell, so they block it.
UNCONFIRMED = [
    (f"{VENV}/python -W ignore:foo bar -m wattracker", "python3.12"),
    ("/Users/r/My -old Repos/.venv/bin/python -m wattracker", "python3.12"),
    ("/Users/r/My -old Repos/.venv/bin/python -Im wattracker", ""),
    ("/usr/bin/python-dbg -m wattracker", "python-dbg"),
    (f"{VENV}/python tool.py -m wattracker", "python3.12"),
    (f"{VENV}/python -c print(1) -m wattracker", "python3.12"),
    # reads as a server, but the kernel says it is another program
    (f"{VENV}/python -m wattracker", "pypy3.10"),
    ("/usr/bin/vim notes/python -m wattracker", "vim"),
    # quoted, but nothing rules it out
    (f"/bin/zsh -c cd /tmp && {VENV}/python -m wattracker", ""),
]


@pytest.mark.parametrize(
    "command, source",
    [(command, source) for command in SERVERS for source in ("port", "pid-file", "pgrep")
     if source != "pgrep" or " -m wattracker" in command],  # all that pgrep looks for
)
def test_every_way_of_launching_the_server_is_stopped(box, command, source):
    box.process(PID, command, *(["listening"] if source == "port" else []))
    if source == "pid-file":
        box.pid_file.write_text(f"{PID}\n")
    code, output = box.run("status")
    assert code == 0 and running(output), output
    code, output = box.run("start")
    assert code == 0 and "already running" in output, output
    assert not box.launched
    code, output = box.run("stop")
    assert code == 0 and "stopped cleanly" in output, output
    assert box.signals == [f"TERM {PID}"]
    assert not box.pid_file.exists()


@pytest.mark.parametrize("command, program", FOREIGN + UNCONFIRMED)
def test_a_foreign_process_on_the_port_is_named_and_left_alone(box, command, program):
    box.process(PID, command, "listening", program=program)
    for action in ("stop", "restart", "start", "status"):
        code, output = box.run(action)
        assert code == 1, output
        assert f"held by PID {PID}: {command}" in output, output
        assert "running (PID" not in output, output
        assert box.signals == []
        assert not box.launched


@pytest.mark.parametrize("command, program", FOREIGN)
def test_a_stale_pid_file_does_not_select_an_unrelated_process(box, command, program):
    box.process(PID, command, program=program)
    box.pid_file.write_text(f"{PID}\n")
    code, output = box.run("status")
    assert code == 0 and output.rstrip().endswith("not running"), output
    code, output = box.run("restart")
    assert code == 0 and "nothing to stop" in output, output
    assert box.signals == []
    assert box.launched


@pytest.mark.parametrize("command, program", UNCONFIRMED)
@pytest.mark.parametrize("recorded", [True, False])
def test_an_unconfirmed_server_blocks_and_is_left_alone(box, command, program, recorded):
    # A second server beside a stale one can wipe the database.
    box.process(PID, command, *([] if recorded else ["pgrep"]), program=program)
    if recorded:
        box.pid_file.write_text(f"{PID}\n")
    for action in ("stop", "restart", "start", "status"):
        code, output = box.run(action)
        assert code == 1, output
        assert f"PID {PID} may be a wattracker server: {command}" in output, output
        assert "nothing to stop" not in output and "not running" not in output, output
        assert box.signals == []
        assert not box.launched
        assert box.pid_file.exists() is recorded


def test_an_unconfirmed_server_still_blocks_after_a_confirmed_one_stops(box):
    box.process(PID, SERVERS[0], "listening")
    box.process(OTHER, *UNCONFIRMED[0][:1], program=UNCONFIRMED[0][1])
    box.pid_file.write_text(f"{OTHER}\n")
    code, output = box.run("restart")
    assert code == 1 and f"PID {OTHER} may be" in output, output
    assert box.signals == [f"TERM {PID}"]
    assert box.pid_file.exists()
    assert not box.launched


def test_the_packaged_app_on_another_port_is_not_searched_for(box):
    # Only -m wattracker is searched for, so this leaves a desktop window that
    # the rider opened alone.
    box.process(PID, "/Applications/wattracker.app/Contents/MacOS/wattracker",
                program="wattracker")
    code, output = box.run("restart")
    assert code == 0 and "nothing to stop" in output, output
    assert box.signals == []


@pytest.mark.parametrize("content", ["0", "1", "-1", "", "junk", "-1 5"])
def test_a_malformed_pid_file_is_ignored(box, content):
    box.pid_file.write_text(content)
    code, output = box.run("stop")
    assert code == 0 and "nothing to stop" in output, output
    assert box.signals == []


def test_restart_stops_every_server_from_every_source(box):
    box.process(PID, SERVERS[0], "listening")
    box.process(OTHER, SERVERS[-1])
    box.pid_file.write_text(f"{OTHER}\n")
    box.process(THIRD, f"{FRAMEWORK} -m wattracker")  # found by pgrep alone
    code, output = box.run("restart")
    assert code == 0, output
    assert sorted(box.signals) == [f"TERM {PID}", f"TERM {OTHER}", f"TERM {THIRD}"]
    assert box.launched


@pytest.mark.parametrize("action", ["stop", "restart"])
def test_real_servers_are_stopped_even_when_a_foreign_process_has_the_port(box, action):
    box.process(PID, "nginx: master process", "listening")
    box.process(OTHER, SERVERS[0])
    code, output = box.run(action)
    assert code == 1 and f"held by PID {PID}" in output, output
    assert box.signals == [f"TERM {OTHER}"]
    assert not box.launched


def test_uvicorn_worker_holding_the_socket_belongs_to_its_server(box):
    box.process(PID, f"{VENV}/python {VENV}/uvicorn wattracker.server:app --reload",
                "listening", on_term="ignore")
    box.process(OTHER, f"{VENV}/python -c from multiprocessing.spawn import spawn_main; "
                "spawn_main(tracker_fd=5)", "listening", ppid=PID, on_term="ignore")
    code, output = box.run("status")
    assert code == 0, output
    code, output = box.run("stop")
    # The worker's parent dies first; it must still be recognised afterwards.
    assert code == 0 and "force-stopped" in output, output
    assert box.signals[-2:] == [f"KILL {PID}", f"KILL {OTHER}"]


@pytest.mark.parametrize("flag", ["listening", "pid-file", "pgrep"])
@pytest.mark.parametrize("owner", [[], ["other-user"]])
def test_a_process_ps_cannot_describe_stops_the_script(box, flag, owner):
    # It may be a stale server, so neither kill it nor start beside it.
    box.process(PID, "", *owner, *([flag] if flag != "pid-file" else []))
    if flag == "pid-file":
        box.pid_file.write_text(f"{PID}\n")
    for action in ("stop", "restart", "start", "status"):
        code, output = box.run(action)
        assert code == 1, output
        assert str(PID) in output and "no command line available" in output, output
        assert "running (PID" not in output and "not running" not in output, output
        assert box.signals == []
        assert not box.launched


def test_another_users_server_is_recognised_but_not_replaced(box):
    box.process(PID, SERVERS[0], "listening", "other-user")
    code, output = box.run("status")
    assert code == 0 and running(output), output
    code, output = box.run("restart")
    assert code == 1 and "still alive after SIGKILL" in output, output
    assert not box.launched


def test_a_port_held_by_a_process_lsof_cannot_see_is_reported(box):
    with socket.create_server(("127.0.0.1", 0)) as listener:
        box.env["WATTRACKER_PORT"] = str(listener.getsockname()[1])
        for action in ("stop", "restart", "start", "status"):
            code, output = box.run(action)
            assert code == 1 and "cannot see" in output, output
            assert not box.launched


def test_a_server_that_exits_during_the_check_is_not_a_foreign_holder(box):
    box.process(PID, SERVERS[0], "listening")
    (box.fake / "exits-after-lsof").write_text(str(PID))
    code, output = box.run("start")  # looks for blockers first
    assert code == 0 and "held by" not in output, output
    assert box.launched


@pytest.mark.parametrize("change", ["reuse", "new-command"])
def test_a_pid_reused_after_sigterm_is_not_killed(box, change):
    # Only the port named this server, so nothing else would notice the swap.
    # "new-command" keeps the start time: it has a resolution of one second.
    box.process(PID, f"{VENV}/python {VENV}/uvicorn wattracker.server:app",
                "listening", on_term=change)
    box.process(OTHER, SERVERS[0], on_term="ignore")
    code, output = box.run("stop")
    assert sorted(box.signals) == [f"KILL {OTHER}", f"TERM {PID}", f"TERM {OTHER}"], output
    assert code == 1 and f"held by PID {PID}" in output, output
    assert box.alive(PID)


def test_a_pid_reused_before_sigterm_is_not_signalled(box):
    box.process(PID, SERVERS[0], "reused-on-log")
    box.pid_file.write_text(f"{PID}\n")
    code, output = box.run("stop")
    assert f"stopping PID(s): {PID}" in output, output
    assert box.signals == [], output
    assert code == 0 and box.alive(PID), output


def test_a_pid_reused_by_another_server_gets_its_own_sigterm(box):
    # Same command line, later start: it never had a chance to stop cleanly.
    box.process(PID, SERVERS[0], "listening", on_term="new-start")
    code, output = box.run("stop")
    assert code == 0, output
    assert box.signals == [f"TERM {PID}", f"TERM {PID}"], output


def test_a_server_whose_start_time_jitters_still_gets_sigterm(box):
    box.process(PID, SERVERS[0], "listening", "jitter")
    code, output = box.run("restart")
    assert code == 0 and "stopped cleanly" in output, output
    assert box.signals == [f"TERM {PID}"]
    assert box.launched


def test_a_stuck_server_whose_start_time_jitters_is_an_error_not_a_kill(box):
    box.process(PID, SERVERS[0], "listening", "jitter", on_term="ignore")
    code, output = box.run("restart")
    assert code == 1 and "still alive" in output, output
    assert set(box.signals) == {f"TERM {PID}"}
    assert not box.launched


def test_a_server_that_closed_its_port_but_lives_on_is_still_killed(box):
    # pgrep does not match this launch, so only the recorded target finds it.
    box.process(PID, f"{VENV}/python {VENV}/uvicorn wattracker.server:app",
                "listening", on_term="close-port")
    code, output = box.run("stop")
    assert code == 0 and "force-stopped" in output, output
    assert box.signals == [f"TERM {PID}", f"KILL {PID}"]


def test_a_server_that_survives_sigkill_is_an_error(box):
    box.process(PID, SERVERS[0], "listening", on_term="ignore", on_kill="ignore")
    code, output = box.run("restart")
    assert code == 1 and "still alive after SIGKILL" in output, output
    assert not box.launched


def test_a_very_long_command_line_is_judged_quickly(box):
    box.process(PID, "/bin/zsh -c " + "a b/c -d " * 4000 + "/x/python -m wattracker",
                "listening", program="zsh")
    code, output = box.run("status")
    assert code == 1 and len(output) < 1000, output[:500]
