#!/usr/bin/env bash
# Workbench entry: players, referee, and spectators share one match.
#
#   ./scripts/start_core.sh                 # console only (headless UI)
#   ./scripts/start_core.sh --3d            # Three.js for T2, otherwise Filament
#   ./scripts/start_core.sh --ai red        # red seat chases automatically
#   ./scripts/start_core.sh --background --3d
#   ./scripts/start_core.sh stop
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME="${ROBOCUP_RUN_DIR:-$ROOT_DIR/logs}"
PID_DIR="$RUNTIME/pids"
PID_FILE="$PID_DIR/core_workbench.pid"
LOG_FILE="$RUNTIME/nohup/core_workbench.log"

running_pid() {
  local pid
  [[ -f "$PID_FILE" ]] || return 1
  read -r pid < "$PID_FILE" || return 1
  [[ "$pid" =~ ^[0-9]+$ ]] && [[ "$(ps -p "$pid" -o command=)" == *"$ROOT_DIR/scripts/pilot_console.py"* ]] || return 1
  printf '%s\n' "$pid"
}

CONDA_ENV="${ROBOCUP_CONDA_ENV:-robocup_mujoco}"
resolve_python() {
  if [[ -n "${VIRTUAL_ENV:-}" && -x "${VIRTUAL_ENV}/bin/python" ]]; then
    printf '%s\n' "${VIRTUAL_ENV}/bin/python"; return
  fi
  if [[ -n "${CONDA_PREFIX:-}" && -x "${CONDA_PREFIX}/bin/python" ]]; then
    printf '%s\n' "${CONDA_PREFIX}/bin/python"; return
  fi
  if [[ -x "$ROOT_DIR/.venv/bin/python" ]]; then
    printf '%s\n' "$ROOT_DIR/.venv/bin/python"; return
  fi
  for candidate in \
    "$HOME/miniconda3/envs/$CONDA_ENV/bin/python" \
    "$HOME/anaconda3/envs/$CONDA_ENV/bin/python" \
    "$HOME/miniforge3/envs/$CONDA_ENV/bin/python"
  do
    [[ -x "$candidate" ]] && { printf '%s\n' "$candidate"; return; }
  done
  command -v python3
}

if [[ "${1:-}" == "stop" ]]; then
  if [[ -f "$PID_FILE" ]]; then
    if pid="$(running_pid)"; then
      kill "$pid" 2>/dev/null || true
      echo "stopped core workbench (pid $pid)"
    fi
    rm -f "$PID_FILE"
  else
    echo "no core workbench pid file"
  fi
  exit 0
fi

PY="$(resolve_python)"
ARGS=()
BACKGROUND=0
for arg in "$@"; do
  if [[ "$arg" == "--background" ]]; then BACKGROUND=1; else ARGS+=("$arg"); fi
done

if [[ "$BACKGROUND" == "1" ]]; then
  umask 077
  mkdir -p "$PID_DIR" "$RUNTIME/nohup"
  if pid="$(running_pid)"; then
    echo "core workbench already running (pid $pid)"
    grep -E "^(console|pilot WS|spectator|3d|referee) " "$LOG_FILE" || true
    exit 0
  fi
  "$PY" "$ROOT_DIR/scripts/_detached_launch.py" \
    --cwd "$ROOT_DIR" --log-file "$LOG_FILE" --pid-file "$PID_FILE" \
    -- "$PY" -u "$ROOT_DIR/scripts/pilot_console.py" ${ARGS[@]+"${ARGS[@]}"}
  echo "core workbench started (pid $(cat "$PID_FILE"))"
  echo "log: $LOG_FILE"
  for ((i=0; i<50; i++)); do
    if grep -q '^seats ' "$LOG_FILE"; then
      grep -E "^(console|pilot WS|spectator|3d|referee) " "$LOG_FILE"
      exit 0
    fi
    if ! running_pid >/dev/null; then tail -20 "$LOG_FILE" >&2; exit 1; fi
    sleep .1
  done
  echo "Workbench still loading; see $LOG_FILE."
  exit 0
fi

exec "$PY" -u "$ROOT_DIR/scripts/pilot_console.py" ${ARGS[@]+"${ARGS[@]}"}
