#!/usr/bin/env bash
# Prepare the local Arena host and optionally install its Finder launcher.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
PY="$ROOT_DIR/.venv/bin/python"
IDENTIFIER="org.embodiedfc.arena.quickgame"

usage() {
  cat <<'HELP'
Usage: ./launcher/setup.sh [--check] [--macos-app]

Prepare this checkout's local Arena match host.
  --check      Verify the existing Python environment without installing packages.
  --macos-app  Also install EFC Arena.app in ~/Applications (macOS only).

EFC_ARENA_BOOTSTRAP_PYTHON can select a Python 3.11+ to create .venv.
The first GameController build from source requires Rust 1.82+ with Cargo.
HELP
}

fail() {
  printf 'EFC Arena setup: %s\n' "$*" >&2
  exit 1
}

CHECK_ONLY=0
MACOS_APP=0
for arg in "$@"; do
  case "$arg" in
    --check) CHECK_ONLY=1 ;;
    --macos-app) MACOS_APP=1 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
done

check_destination() {
  if [[ -e "$DEST" || -L "$DEST" ]]; then
    local existing
    [[ ! -L "$DEST" ]] || fail "Refusing to replace an unrelated app at $DEST"
    existing=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$DEST/Contents/Info.plist" 2>/dev/null || true)
    [[ "$existing" == "$IDENTIFIER" ]] || fail "Refusing to replace an unrelated app at $DEST"
  fi
}

if [[ "$MACOS_APP" == 1 ]]; then
  [[ "$(uname -s)" == Darwin ]] || fail "EFC Arena.app requires macOS."
  DEST="$HOME/Applications/EFC Arena.app"
  check_destination
fi

cd "$ROOT_DIR"
venv_python() {
  [[ -x "$PY" ]] &&
    "$PY" -I -c 'import sys; raise SystemExit(sys.version_info < (3, 11) or sys.prefix == sys.base_prefix)'
}

check_host() {
  "$PY" -I - "$ROOT_DIR" <<'PYTHON'
from pathlib import Path
import sys

import msgpack
import mujoco

root = Path(sys.argv[1])
sys.path[:0] = [str(root / "launcher"), str(root)]
from efc_arena.core.arena.gc_client import ControllerProcess
from match_roster import TEAM_NUMBERS

mujoco.MjModel.from_xml_string("<mujoco/>")
controller = ControllerProcess()
try:
    controller.request("setup", half_seconds=1, teams=[
        {"id": team, "name": side.title(), "players": [1]}
        for team, side in zip(TEAM_NUMBERS, ("blue", "red"), strict=True)
    ])
finally:
    controller.close()
PYTHON
}

CHECK_LOG=""
STAGING=""
cleanup() {
  [[ -z "$CHECK_LOG" ]] || rm -f "$CHECK_LOG"
  if [[ -n "$STAGING" ]]; then
    if [[ -d "$STAGING/previous.app" && ! -e "$DEST" && ! -L "$DEST" ]]; then
      mv "$STAGING/previous.app" "$DEST" || return
    fi
    rm -rf "$STAGING"
  fi
}
trap cleanup EXIT

if [[ -x "$PY" ]] || [[ "$CHECK_ONLY" == 1 ]]; then
  venv_python || fail "Expected a Python 3.11+ virtual environment at $ROOT_DIR/.venv. Run setup without --check to create it, or move an incompatible environment aside first."
fi
EFC_ARENA_GC_BINARY="$("$ROOT_DIR/tools/build_game_controller.sh" --ensure)" ||
  fail "The official GameController could not be prepared."
export EFC_ARENA_GC_BINARY
CHECK_LOG="$(mktemp)"

if [[ ! -x "$PY" ]] || ! check_host >"$CHECK_LOG" 2>&1; then
  if [[ "$CHECK_ONLY" == 1 ]]; then
    cat "$CHECK_LOG" >&2
    fail "The existing environment failed the host check. Run ./launcher/setup.sh to prepare dependencies."
  fi
  if [[ ! -x "$PY" ]]; then
    BOOTSTRAP="${EFC_ARENA_BOOTSTRAP_PYTHON:-python3}"
    "$BOOTSTRAP" -I -c 'import sys; raise SystemExit(sys.version_info < (3, 11))' ||
      fail "Install Python 3.11+ or set EFC_ARENA_BOOTSTRAP_PYTHON."
    "$BOOTSTRAP" -I -m venv "$ROOT_DIR/.venv" ||
      fail "Could not create $ROOT_DIR/.venv with $BOOTSTRAP."
  fi
  if ! "$PY" -I -m pip --version >/dev/null 2>&1; then
    "$PY" -I -m ensurepip --upgrade || fail "Could not install pip in $ROOT_DIR/.venv."
  fi
  echo "Installing Arena host dependencies into $ROOT_DIR/.venv..."
  "$PY" -I -m pip install -r "$ROOT_DIR/requirements/hardware.txt" ||
    fail "Dependency installation failed. Resolve the pip error above and rerun setup."
  if ! check_host >"$CHECK_LOG" 2>&1; then
    cat "$CHECK_LOG" >&2
    fail "The Arena host failed its startup check."
  fi
fi
echo "Arena host is ready: $PY"
[[ "$MACOS_APP" == 1 ]] || exit 0

mkdir -p "$HOME/Applications"
STAGING="$(mktemp -d "$HOME/Applications/.efc-arena-install.XXXXXX")"
APP="$STAGING/EFC Arena.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources" "$STAGING/icon.iconset"
printf '%s\n' "$ROOT_DIR" > "$APP/Contents/Resources/root.txt"
cat > "$APP/Contents/MacOS/EFC Arena" <<'LAUNCHER'
#!/bin/bash
export PATH="$PATH:/usr/local/bin:/opt/homebrew/bin:$HOME/.cargo/bin"
HERE="$(cd "$(dirname "$0")/.." && pwd)"
if ! IFS= read -r ROOT_DIR < "$HERE/Resources/root.txt" || [[ ! -f "$ROOT_DIR/launcher/arena-server" ]] || ! cd "$ROOT_DIR"; then
  MESSAGE='找不到 Arena 工作目录。请从 Arena 源码目录重新运行 ./launcher/setup.sh --macos-app。'
elif [[ ! -x .venv/bin/python ]]; then
  MESSAGE='找不到 Arena 的 Python 环境。请从 Arena 源码目录运行 ./launcher/setup.sh。'
else
  exec .venv/bin/python launcher/arena-server launcher "$@"
fi
printf '%s\n' "$MESSAGE" >&2
for arg in "$@"; do [[ "$arg" != --no-browser ]] || exit 1; done
EFC_ERROR="$MESSAGE" /usr/bin/osascript <<'APPLESCRIPT'
display alert "EFC Arena 无法启动" message (system attribute "EFC_ERROR") as critical
APPLESCRIPT
exit 1
LAUNCHER
chmod +x "$APP/Contents/MacOS/EFC Arena"
cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>$IDENTIFIER</string>
<key>CFBundleName</key><string>EFC Arena</string>
<key>CFBundleDisplayName</key><string>EFC Arena</string>
<key>CFBundleExecutable</key><string>EFC Arena</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleIconFile</key><string>Arena</string>
<key>CFBundleVersion</key><string>2</string>
<key>LSUIElement</key><true/>
</dict></plist>
PLIST

# The icon can fail to render without access to a macOS GUI session.
make_icon() {
  /usr/bin/qlmanage -t -s 1024 -o "$STAGING" "$ROOT_DIR/efc_arena/web/ui/mark.svg" >/dev/null 2>&1 || return
  local png="$STAGING/mark.svg.png" size double
  for size in 16 32 128 256 512; do
    /usr/bin/sips -z "$size" "$size" "$png" --out "$STAGING/icon.iconset/icon_${size}x${size}.png" >/dev/null || return
    double=$((size * 2))
    /usr/bin/sips -z "$double" "$double" "$png" --out "$STAGING/icon.iconset/icon_${size}x${size}@2x.png" >/dev/null || return
  done
  /usr/bin/iconutil -c icns "$STAGING/icon.iconset" -o "$APP/Contents/Resources/Arena.icns"
}
if ! make_icon; then
  /usr/libexec/PlistBuddy -c 'Delete :CFBundleIconFile' "$APP/Contents/Info.plist"
  echo "Could not render the Arena icon. The app will use the default macOS icon." >&2
fi
/usr/bin/plutil -lint "$APP/Contents/Info.plist" >/dev/null
check_destination
if [[ -e "$DEST" ]]; then
  mv "$DEST" "$STAGING/previous.app"
fi
mv "$APP" "$DEST"
/usr/bin/touch "$DEST"
echo "Installed $DEST"
echo "Open EFC Arena from Applications. It uses this checkout: $ROOT_DIR"
