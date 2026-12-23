#!/bin/bash
# Finder-facing launcher for the locally installed EFC Arena.app.
set -u
ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
RUNTIME="$HOME/Library/Application Support/EFC Arena/runtime"
PID_FILE="$RUNTIME/pids/core_workbench.pid"
LOG_FILE="$RUNTIME/nohup/core_workbench.log"
URL="http://127.0.0.1:8799/"
mkdir -p "$RUNTIME" || exit 1
show_error() {
  EFC_ERROR="$1" /usr/bin/osascript -e 'display dialog (system attribute "EFC_ERROR") with title "EFC Arena 无法启动" buttons {"好"} default button "好" with icon stop' >/dev/null 2>&1 || true
}
is_our_process() {
  local pid cmd
  [[ -f "$PID_FILE" ]] || return 1
  read -r pid < "$PID_FILE" || return 1
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  cmd="$(/bin/ps -p "$pid" -o command= 2>/dev/null)" || return 1
  [[ "$cmd" == *"$ROOT_DIR/scripts/pilot_console.py"* && "$cmd" == *"config/quick-game.yaml"* && "$cmd" == *"8799"* ]]
}
ready() { /usr/bin/curl -fsS --max-time 1 "${URL}api/config" >/dev/null 2>&1; }
# Serialize simultaneous Finder launches without ever stopping a different server.
LOCK="$RUNTIME/launch.lock"
for ((i=0; i<60; i++)); do
  if mkdir "$LOCK" 2>/dev/null; then break; fi
  if (( i == 59 )); then show_error "另一个启动过程仍在运行。请检查 $LOCK 和日志 $LOG_FILE。"; exit 1; fi
  sleep 1
done
trap 'rmdir "$LOCK" 2>/dev/null || true' EXIT
if is_our_process && ready; then
  /usr/bin/open "$URL"
  exit $?
fi
if ! is_our_process && /usr/sbin/lsof -nP -iTCP:8799 -sTCP:LISTEN -t >/dev/null 2>&1; then
  show_error "端口 8799 已被其他程序占用。请关闭该程序后重试。"
  exit 1
fi
if ! is_our_process; then
  if ! (cd "$ROOT_DIR" && ROBOCUP_RUN_DIR="$RUNTIME" ./scripts/start_core.sh --background --config config/quick-game.yaml --port 8799) >"$RUNTIME/launcher.log" 2>&1; then
    detail="$(tail -n 12 "$RUNTIME/launcher.log" 2>/dev/null)"
    show_error "启动失败。$detail

日志：$RUNTIME/launcher.log
$LOG_FILE"
    exit 1
  fi
fi
for ((i=0; i<90; i++)); do
  if is_our_process && ready; then /usr/bin/open "$URL"; exit $?; fi
  if ! is_our_process; then
    detail="$(tail -n 12 "$LOG_FILE" 2>/dev/null)"
    show_error "比赛服务提前退出。$detail

日志：$LOG_FILE"
    exit 1
  fi
  sleep 1
done
show_error "比赛服务启动超时。请查看日志：$LOG_FILE"
exit 1
