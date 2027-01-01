#!/usr/bin/env bash
# Reuse the launcher's PID, start time and interpreter checks.
set -euo pipefail
exec "$(dirname "$0")/start.sh" --stop
