#!/usr/bin/env bash
# Native T2 5v5 match host.
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
MATCH_SCRIPT="$ROOT_DIR/scripts/run_roboverse_hardware_match.py"
RUNTIME="${ROBOCUP_RUN_DIR:-$ROOT_DIR/logs}/native-match"

usage() {
  cat <<'EOF'
Usage:
  start_match.sh [--background] [--truth] [--rgbd] [--duration SECONDS]
                 [--warmup-timeout SECONDS] [--view-port PORT]
                 [--state-hz HZ] [--observation-hz HZ] [--rgbd-hz HZ] [--opening-team 1|2]
                 [--observation-workers N] [--async-send]
  start_match.sh stop [RUN_DIRECTORY]

Launch the ten-seat EFC Arena host with browser viewing and referee balance.
--rgbd-hz controls RGB/depth only with --rgbd (default 0.3 Hz, minimum 0.25 Hz per seat).
ROBOCUP_MATCH_PYTHON overrides the repository .venv/bin/python (absolute path).
Each run has its own output under ${ROBOCUP_RUN_DIR:-<repo>/logs}/native-match.
EOF
}

fail() {
  echo "start_match.sh: $*" >&2
  exit 2
}

match_pid() {
  local dir="$1" pid command
  [[ ! -L "$dir" && -f "$dir/match.pid" && ! -L "$dir/match.pid" ]] || return 1
  read -r pid < "$dir/match.pid" || return 1
  [[ "$pid" =~ ^[0-9]+$ && "$pid" -gt 1 ]] || return 1
  command="$(ps -ww -p "$pid" -o command=)" || return 1
  # A stale match PID must not signal a different run or a software workbench.
  [[ "$command" == *" -u $MATCH_SCRIPT --out $dir/match --fleet-run-dir $dir/fleet --view --referee-balance"* ]] || return 1
  printf '%s\n' "$pid"
}

if [[ "${1:-}" == "stop" ]]; then
  [[ $# -le 2 ]] || fail "usage: start_match.sh stop [RUN_DIRECTORY]"
  if [[ ! -d "$RUNTIME" ]]; then
    echo "No native match running."
    exit 0
  fi
  RUNTIME="$(cd "$RUNTIME" && pwd -P)"
  run=""
  if [[ $# == 2 ]]; then
    [[ -d "$2" && ! -L "$2" ]] || fail "no such match directory: $2"
    run="$(cd "$2" && pwd -P)"
    [[ "${run%/*}" == "$RUNTIME" && "${run##*/}" == match.* ]] ||
      fail "match directory must belong to $RUNTIME"
  else
    for dir in "$RUNTIME"/match.*; do
      if match_pid "$dir" >/dev/null; then
        [[ -z "$run" ]] || fail "multiple native matches running; specify RUN_DIRECTORY under $RUNTIME"
        run="$dir"
      fi
    done
  fi
  if [[ -z "$run" ]] || ! pid="$(match_pid "$run")"; then
    echo "No native match running."
    exit 0
  fi
  if ! kill -TERM "$pid" 2>/dev/null && match_pid "$run" >/dev/null; then
    fail "could not signal native match $run (pid $pid)"
  fi
  for ((i=0; i<100; i++)); do
    if ! match_pid "$run" >/dev/null; then
      echo "Stopped native match: $run"
      exit 0
    fi
    sleep .1
  done
  fail "native match has not exited after TERM: $run (pid $pid)"
fi

case "${1:-}" in
  -h|--help) usage; exit 0 ;;
esac
if [[ -n "${CORE_BRIDGES:-}${CORE_SEATS_PER_TEAM:-}" ]]; then
  fail "CORE_BRIDGES and CORE_SEATS_PER_TEAM are unsupported; native matches always use all ten seats"
fi

background=0
args=()
truth=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --background) background=1 ;;
    --truth) truth=1; args+=("$1") ;;
    --rgbd|--view|--referee-balance|--motor-envelope|--async-send) args+=("$1") ;;
    --duration|--warmup-timeout|--view-port|--state-hz|--observation-hz|--rgbd-hz|--opening-team|--observation-workers)
      [[ $# -gt 1 && "$2" != -* ]] || fail "$1 requires a value"
      args+=("$1" "$2")
      shift
      ;;
    --duration=*|--warmup-timeout=*|--view-port=*|--state-hz=*|--observation-hz=*|--rgbd-hz=*|--opening-team=*|--observation-workers=*)
      args+=("$1")
      ;;
    *) fail "unsupported native match option: $1 (see --help)" ;;
  esac
  shift
done

PY="${ROBOCUP_MATCH_PYTHON:-$ROOT_DIR/.venv/bin/python}"
[[ "$PY" == /* && -x "$PY" && ! -d "$PY" ]] ||
  fail "set ROBOCUP_MATCH_PYTHON to an absolute Python 3.11+ interpreter path or prepare $ROOT_DIR/.venv"

umask 077
mkdir -p "$RUNTIME"
RUNTIME="$(cd "$RUNTIME" && pwd -P)"
run="$(mktemp -d "$RUNTIME/match.XXXXXXXX")"
command=("$PY" -u "$MATCH_SCRIPT" --out "$run/match" --fleet-run-dir "$run/fleet"
  --view --referee-balance ${args[@]+"${args[@]}"})
printf 'Native match run: %s\nPython: %s\nEFC Studio endpoints (after listeners are ready): %s\nFleet run directory: %s\nLocal view links (private): %s\n' \
  "$run" "$PY" "$run/match/hardware_endpoints.json" "$run/fleet" "$run/match/view.json"
if [[ "$truth" == 1 ]]; then
  printf 'Host truth stream (private): %s\n' "$run/match/spectator.json"
fi
if [[ "$background" == 1 ]]; then
  log="$run/host.log"
  "$PY" "$ROOT_DIR/scripts/_detached_launch.py" \
    --cwd "$ROOT_DIR" --log-file "$log" --pid-file "$run/match.pid" -- "${command[@]}"
  printf 'Host log: %s\n' "$log"
  for ((i=0; i<50; i++)); do
    if ! match_pid "$run" >/dev/null; then
      tail -20 "$log" >&2
      exit 1
    fi
    if grep -q '^Read-only match view links:' "$log" &&
      [[ "$truth" == 0 || -f "$run/match/spectator.json" ]]; then
      echo "Hardware listeners ready."
      exit 0
    fi
    sleep .1
  done
  echo "Host still loading; see $log."
  exit 0
fi

printf '%s\n' "$$" > "$run/match.pid"
cd "$ROOT_DIR"
exec "${command[@]}"
