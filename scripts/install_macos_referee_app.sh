#!/bin/bash
# Install a Finder-launchable Referee app around this Arena checkout.
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
APPLICATIONS="$HOME/Applications"
DEST="$APPLICATIONS/EFC Referee.app"
IDENTIFIER="org.embodiedfc.arena.referee"
GC_BINARY="$ROOT_DIR/gc/target/release/arena-gc"

if [[ "$(uname -s)" != Darwin ]]; then
  echo "EFC Referee.app requires macOS." >&2
  exit 1
fi
if [[ ! -x "$ROOT_DIR/.venv/bin/python" ]]; then
  echo "Set up the Arena checkout's .venv before installing EFC Referee." >&2
  exit 1
fi
if [[ ! -x "$GC_BINARY" ]]; then
  echo "Build the referee core from the Arena root: cargo build --release --locked --manifest-path gc/Cargo.toml" >&2
  exit 1
fi
if [[ -e "$DEST" || -L "$DEST" ]]; then
  existing=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$DEST/Contents/Info.plist" 2>/dev/null || true)
  if [[ -L "$DEST" || "$existing" != "$IDENTIFIER" ]]; then
    echo "Refusing to replace an unrelated app at $DEST" >&2
    exit 1
  fi
fi

mkdir -p "$APPLICATIONS"
STAGING="$(mktemp -d "$APPLICATIONS/.efc-referee-install.XXXXXX")"
APP="$STAGING/EFC Referee.app"
cleanup() {
  if [[ -e "$STAGING/previous.app" && ! -e "$DEST" ]]; then
    mv "$STAGING/previous.app" "$DEST" || return
  fi
  rm -rf "$STAGING"
}
trap cleanup EXIT
CONTENTS="$APP/Contents"
mkdir -p "$CONTENTS/MacOS" "$CONTENTS/Resources"
printf '%s\n' "$ROOT_DIR" > "$CONTENTS/Resources/root.txt"
cp "$ROOT_DIR/scripts/launch_macos_referee.py" "$CONTENTS/Resources/"
cp "$ROOT_DIR/gc/LICENSE" "$CONTENTS/Resources/arena-gc-LICENSE"
/usr/bin/install -m 0755 "$GC_BINARY" "$CONTENTS/Resources/arena-gc"
cat > "$CONTENTS/MacOS/EFC Referee" <<'LAUNCHER'
#!/bin/bash
set -euo pipefail
CONTENTS="$(cd "$(dirname "$0")/.." && pwd)"
IFS= read -r ROOT_DIR < "$CONTENTS/Resources/root.txt"
if [[ ! -x "$ROOT_DIR/.venv/bin/python" ]]; then
  if [[ "${1-}" == "--no-browser" ]]; then
    echo "Could not find the installed Arena checkout environment. Run the installer again." >&2
  else
    /usr/bin/osascript -e 'display dialog "找不到 Arena 工作目录的 Python 环境。请重新运行安装脚本。" with title "EFC Referee 无法启动" buttons {"好"} default button "好" with icon stop' >/dev/null 2>&1
  fi
  exit 1
fi
exec "$ROOT_DIR/.venv/bin/python" "$CONTENTS/Resources/launch_macos_referee.py" \
  "$ROOT_DIR" "$CONTENTS/Resources/arena-gc" "$@"
LAUNCHER
chmod +x "$CONTENTS/MacOS/EFC Referee"
cat > "$CONTENTS/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>org.embodiedfc.arena.referee</string>
<key>CFBundleName</key><string>EFC Referee</string>
<key>CFBundleDisplayName</key><string>EFC Referee</string>
<key>CFBundleExecutable</key><string>EFC Referee</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleVersion</key><string>1</string>
<key>LSUIElement</key><true/>
</dict></plist>
PLIST
/usr/bin/plutil -lint "$CONTENTS/Info.plist" >/dev/null
if [[ -e "$DEST" ]]; then
  mv "$DEST" "$STAGING/previous.app"
fi
mv "$APP" "$DEST"
echo "Installed $DEST"
echo "Open EFC Referee from Applications. It uses this checkout: $ROOT_DIR"
