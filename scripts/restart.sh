#!/usr/bin/env bash
#
# restart.sh — safely stop and (re)start the wattracker app.
#
# Usage:
#   scripts/restart.sh            # restart (stop if running, then start)
#   scripts/restart.sh stop       # graceful stop only
#   scripts/restart.sh start      # start only (no-op if already up)
#   scripts/restart.sh status     # report whether the app is running
#
# Safe shutdown: sends SIGTERM first so uvicorn/FastAPI can finish in-flight
# requests and close the SQLite connection cleanly, waits, and only escalates
# to SIGKILL if the process refuses to exit. Startup is verified with a health
# check before the script reports success.
#
# Only processes identified as a wattracker server are ever signalled. If
# something else holds the port, every command names it, leaves it alone and
# exits nonzero.

set -euo pipefail

# --- config ---------------------------------------------------------------
PORT="${WATTRACKER_PORT:-8000}"
HOST="${WATTRACKER_HOST:-localhost}"
TERM_TIMEOUT="${WATTRACKER_TERM_TIMEOUT:-10}"   # seconds to wait for graceful exit
START_TIMEOUT="${WATTRACKER_START_TIMEOUT:-20}" # seconds to wait for health check

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="$ROOT/.venv/bin/python"
[ -x "$PYTHON" ] || PYTHON="$(command -v python3)"
PID_FILE="$ROOT/.wattracker.pid"
LOG_FILE="$ROOT/wattracker.log"
HEALTH_URL="http://$HOST:$PORT/login"

log() { printf '%s %s\n' "$(date '+%H:%M:%S')" "$*"; }

# --- identify a candidate PID as our server -------------------------------
# A PID is only ever signalled, or reported as the running server, when its
# command line is one of the ways wattracker is launched: the module, the
# `wattracker` console script, `uvicorn wattracker.server:app`, or the packaged
# app. Never the bare string "wattracker", which appears in unrelated command
# lines all the time (a CI checkout under .../_work/wattracker/wattracker/,
# this script's own pipeline, the connector's `-m wattracker_connector`).
#
# Do not tighten the interpreter to the literal "$PYTHON" either: framework
# Python builds (Homebrew python@3.x, the python.org installers) re-exec
# through Python.framework/.../Python.app/Contents/MacOS/Python and rewrite
# argv[0], so `ps -o command=` shows that path and the venv interpreter is
# nowhere in the command line. Constrain the interpreter by basename instead,
# as start.sh's process_command_is_wattracker does.
#
# DIR is an optional leading directory. An absolute one may contain spaces, and
# a dash standing alone, but not " -x" or " /": those start another argument, so
# a shell or editor whose arguments mention the command is not taken for it.
DIR='(/(([^/ ]| +[^/ -]| +- +[^/ -])*/)*|[^ /-][^ ]*/)?'
# Anything may follow the digit: python3.12d, python3-intel64.
PYTHON_RE="^${DIR}[Pp]ython(w|[0-9][^/ ]*)?"
# Interpreter options before -m or a script. -c ends them: what follows is code.
OPTIONS_RE='( -[XW] ?[^ ]+| --check-hash-based-pycs [^ ]+| -[^-cmXW ]+)*'
MODULE_RE="${PYTHON_RE}${OPTIONS_RE} -[^-cmXW ]*m ?wattracker(\.__main__)?( |\$)"
CONSOLE_RE="${PYTHON_RE}${OPTIONS_RE} ${DIR}bin/wattracker( |\$)"
UVICORN_RE="${PYTHON_RE}${OPTIONS_RE} (-m ?|${DIR})uvicorn( .*)? wattracker\.server:app( |\$)"
PACKAGED_RE="^(${DIR}(([^/ ]| +[^/ -])+\.app/Contents/MacOS|wattracker)|\.)/wattracker( |\$)"
# `uvicorn --reload` and `--workers` serve from children that hold the socket.
WORKER_RE="${PYTHON_RE}${OPTIONS_RE} -c from multiprocessing\.[a-z_]+ import "
# The same launches, wherever they appear in the text. ps joins arguments with
# plain spaces, so an unusual path or option can defeat the patterns above.
RESEMBLES_RE=" -[^- ]*m ?wattracker(\.__main__)?( |\$)| wattracker\.server:app( |\$)|(bin|MacOS|wattracker)/wattracker( |\$)"

# -ww: a narrow terminal must not cut the command line short.
command_of() { ps -ww -p "$1" -o command= 2>/dev/null || true; }

command_is_wattracker_server() {
  [[ "$1" =~ $MODULE_RE || "$1" =~ $CONSOLE_RE ||
     "$1" =~ $UVICORN_RE || "$1" =~ $PACKAGED_RE ]]
}

# The kernel's name for the program it is running. Unlike the command line, the
# arguments cannot influence it. Fails when it is some other program, such as a
# shell or an editor; an unavailable name contradicts nothing.
program_fits() {
  case "$(ps -p "$1" -o ucomm= 2>/dev/null || true)" in
    ''|*[Pp]ython*|*uvicorn*|*[Ww]attracker*) return 0 ;;
    *) return 1 ;;
  esac
}

# A plausible PID that is not our own shell, its pipeline, or what invoked us.
is_candidate() {
  case "$1" in ''|0*|1|*[!0-9]*) return 1 ;; esac
  [ "$1" != "$$" ] && [ "$1" != "${PPID:-}" ]
}

process_is_wattracker_server() {
  local pid="$1" command_line parent
  is_candidate "$pid" || return 1
  command_line="$(command_of "$pid")"
  if command_is_wattracker_server "$command_line"; then
    program_fits "$pid"
    return
  fi
  [[ "$command_line" =~ $WORKER_RE ]] || return 1
  parent="$(ps -p "$pid" -o ppid= 2>/dev/null | tr -d ' ' || true)"
  [ -n "$parent" ] && command_is_wattracker_server "$(command_of "$parent")"
}

# kill -0 also fails for another user's live process, so ask ps as well.
process_exists() {
  kill -0 "$1" 2>/dev/null || [ -n "$(ps -p "$1" -o pid= 2>/dev/null || true)" ]
}

# A live process that could be a server but is not confirmed as one. Starting
# beside a stale server can wipe the database, so doubt counts as yes:
#   - ps shows no command line;
#   - the command line is a server's but the program is not python or the app;
#   - the command line only resembles a server's, and the program does not rule
#     it out. A shell or editor that quotes such a command is ruled out here: it
#     holds no database, and blocking on every open terminal that mentions the
#     command would teach people to bypass this script.
process_may_be_wattracker_server() {
  local pid="$1" command_line
  is_candidate "$pid" || return 1
  if process_is_wattracker_server "$pid"; then return 1; fi
  command_line="$(command_of "$pid")"
  if [ -n "$command_line" ] && ! command_is_wattracker_server "$command_line"; then
    [[ "$command_line" =~ $RESEMBLES_RE ]] && program_fits "$pid" || return 1
  fi
  process_exists "$pid"
}

# --- discover running server PIDs -----------------------------------------
recorded_pid() {
  local p=""
  if [ -f "$PID_FILE" ]; then read -r p _ <"$PID_FILE" || true; fi
  case "$p" in ''|0*|1|*[!0-9]*) return 0 ;; esac
  printf '%s\n' "$p"
}

# port listeners (macOS/Linux lsof)
port_listeners() {
  if command -v lsof >/dev/null 2>&1; then
    lsof -ti tcp:"$PORT" -sTCP:LISTEN 2>/dev/null || true
  fi
}

# module matches (fallback): catches a stale or externally-started real server
# that is neither recorded in the PID file nor holding the port. pgrep -f is a
# substring match over the whole command line, so it only narrows the field.
# The bracket keeps the pattern from matching this pipeline's own pgrep.
module_matches() { pgrep -f '[-]m wattracker' 2>/dev/null || true; }

# Every source only nominates candidates: a PID file can be stale and its PID
# reused, and any program can hold the port. ps confirms each one.
server_pids() {
  local candidate
  for candidate in $(printf '%s\n' "$(recorded_pid)" "$(port_listeners)" \
      "$(module_matches)" | sort -u); do
    if process_is_wattracker_server "$candidate"; then printf '%s ' "$candidate"; fi
  done
}

is_running() { [ -n "$(server_pids)" ]; }

# --- processes we must not touch, but cannot ignore -----------------------
port_accepts_connections() { (exec 3<>"/dev/tcp/$HOST/$PORT") 2>/dev/null; }

# Print whatever blocks a clean stop or start, one per line: a foreign process
# holding the port, or a live candidate that may be a server. Neither is killed,
# and the second is not taken for absent either.
blockers() {
  local pid listeners
  listeners="$(port_listeners)"
  for pid in $listeners; do
    if process_is_wattracker_server "$pid"; then continue; fi
    # a server that exited since lsof ran is not a foreign holder
    if printf '%s\n' "$(port_listeners)" | grep -qx "$pid"; then
      printf 'port %s is held by PID %s: %s\n' "$PORT" "$pid" \
        "$(describe_process "$pid")"
    fi
  done
  for pid in $(printf '%s\n' "$(recorded_pid)" "$(module_matches)" | sort -u); do
    if printf '%s\n' "$listeners" | grep -qx "$pid"; then continue; fi
    if process_may_be_wattracker_server "$pid"; then
      printf 'PID %s may be a wattracker server: %s\n' "$pid" \
        "$(describe_process "$pid")"
    fi
  done
  # Without root, lsof on macOS does not list other users' sockets.
  if [ -z "$listeners" ] && ! is_running && port_accepts_connections; then
    printf 'port %s is held by a process this user cannot see\n' "$PORT"
  fi
}

describe_process() {
  local command_line; command_line="$(command_of "$1")"
  printf '%.200s' "${command_line:-(no command line available)}"
}

# True, with a report, when something other than our server is in the way.
report_blockers() {
  local found line; found="$(blockers)"
  [ -n "$found" ] || return 1
  while IFS= read -r line; do log "ERROR: $line"; done <<<"$found"
  log "not identified as a wattracker server, so left alone"
}

# --- stop -----------------------------------------------------------------
# The servers being stopped. Each has the start time and command line it had when
# identified, and whether it has been sent SIGTERM. SIGKILL goes only to the
# process that got the SIGTERM, so a reused PID is never killed.
TARGET_PIDS=()
TARGET_MARKS=()
TARGET_SENT=()

process_mark() { ps -ww -p "$1" -o lstart= -o command= 2>/dev/null || true; }

target_is_unchanged() {
  [ -n "${TARGET_MARKS[$1]}" ] &&
    [ "$(process_mark "${TARGET_PIDS[$1]}")" = "${TARGET_MARKS[$1]}" ]
}

is_known_target() {
  local i=0
  while [ "$i" -lt "${#TARGET_PIDS[@]}" ]; do
    if [ "${TARGET_PIDS[$i]}" = "$1" ] && [ "${TARGET_MARKS[$i]}" = "$2" ]; then
      return 0
    fi
    i=$((i + 1))
  done
  return 1
}

# A known PID whose mark has changed is added again: either the PID now belongs
# to another server, or ps rounded the start time differently (Linux can). We
# cannot tell which, so it has to be sent its own SIGTERM.
add_targets() {
  local pid mark
  for pid in $(server_pids); do
    mark="$(process_mark "$pid")"
    # identify again after the mark, so the mark describes what was identified
    process_is_wattracker_server "$pid" || continue
    if is_known_target "$pid" "$mark"; then continue; fi
    TARGET_PIDS+=("$pid")
    TARGET_MARKS+=("$mark")
    TARGET_SENT+=(0)
  done
}

# The mark also covers a server that closed its port, and a uvicorn worker whose
# parent has exited. Neither can be found or identified again.
target_is_alive() {
  target_is_unchanged "$1" || process_is_wattracker_server "${TARGET_PIDS[$1]}"
}

living_pids() {
  local i=0 pid
  {
    while [ "$i" -lt "${#TARGET_PIDS[@]}" ]; do
      if target_is_alive "$i"; then printf '%s\n' "${TARGET_PIDS[$i]}"; fi
      i=$((i + 1))
    done
    for pid in $(server_pids); do printf '%s\n' "$pid"; done
  } | sort -u | tr '\n' ' '
}

still_running() { [ -n "$(living_pids | tr -d ' ')" ]; }

# SIGTERM for every target that has not had one.
terminate_targets() {
  local i=0
  while [ "$i" -lt "${#TARGET_PIDS[@]}" ]; do
    if [ "${TARGET_SENT[$i]}" = 0 ] && target_is_alive "$i"; then
      kill -TERM "${TARGET_PIDS[$i]}" 2>/dev/null || true
      TARGET_SENT[$i]=1
    fi
    i=$((i + 1))
  done
}

# SIGKILL for every target that ignored its SIGTERM.
kill_targets() {
  local i=0
  while [ "$i" -lt "${#TARGET_PIDS[@]}" ]; do
    if [ "${TARGET_SENT[$i]}" = 1 ] && target_is_unchanged "$i"; then
      log "sending SIGKILL to: ${TARGET_PIDS[$i]}"
      kill -KILL "${TARGET_PIDS[$i]}" 2>/dev/null || true
    fi
    i=$((i + 1))
  done
}

wait_for_exit() {
  local waited=0
  while [ "$waited" -lt "$1" ]; do
    if ! still_running; then return 0; fi
    sleep 1; waited=$((waited + 1))
  done
  ! still_running
}

# The servers are gone, but something else may still be in the way.
finish_stop() {
  log "$1"
  if report_blockers; then return 1; fi
  rm -f "$PID_FILE"
}

stop() {
  add_targets
  if [ "${#TARGET_PIDS[@]}" -eq 0 ]; then
    if report_blockers; then return 1; fi
    log "not running (nothing to stop)"
    rm -f "$PID_FILE"
    return 0
  fi
  log "stopping PID(s): ${TARGET_PIDS[*]}"
  terminate_targets
  if wait_for_exit "$TERM_TIMEOUT"; then finish_stop "stopped cleanly"; return; fi
  log "did not exit in ${TERM_TIMEOUT}s: $(living_pids)"
  kill_targets
  # servers that appeared or changed since get SIGTERM, never a bare SIGKILL
  add_targets
  terminate_targets
  if wait_for_exit "$TERM_TIMEOUT"; then finish_stop "force-stopped"; return; fi
  log "ERROR: processes still alive after SIGKILL: $(living_pids)"
  return 1
}

# --- start ----------------------------------------------------------------
start() {
  if report_blockers; then return 1; fi
  if is_running; then
    log "already running (PID(s): $(server_pids)) — leaving as is"
    return 0
  fi
  log "starting: $PYTHON -m wattracker  (logs -> $LOG_FILE)"
  cd "$ROOT"
  # detach so it survives this shell; disable auto-open browser on restart
  WATTRACKER_OPEN_BROWSER=0 nohup "$PYTHON" -m wattracker >>"$LOG_FILE" 2>&1 &
  local pid=$!
  echo "$pid" >"$PID_FILE"
  # health check
  local waited=0
  while [ "$waited" -lt "$START_TIMEOUT" ]; do
    if curl -sf -o /dev/null --max-time 2 "$HEALTH_URL" 2>/dev/null; then
      log "up at http://$HOST:$PORT (PID $pid)"
      return 0
    fi
    # bail early if the process died on startup
    if ! kill -0 "$pid" 2>/dev/null; then
      log "ERROR: process exited during startup — see $LOG_FILE"
      tail -n 20 "$LOG_FILE" || true
      rm -f "$PID_FILE"
      return 1
    fi
    sleep 1; waited=$((waited + 1))
  done
  log "ERROR: health check failed after ${START_TIMEOUT}s — see $LOG_FILE"
  return 1
}

status() {
  if is_running; then
    log "running (PID(s): $(server_pids)) at http://$HOST:$PORT"
    if report_blockers; then return 1; fi
  elif report_blockers; then
    return 1
  else
    log "not running"
  fi
}

case "${1:-restart}" in
  stop)    stop ;;
  start)   start ;;
  status)  status ;;
  restart) stop; start ;;
  *) echo "usage: $0 {restart|stop|start|status}" >&2; exit 2 ;;
esac
