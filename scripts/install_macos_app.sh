#!/bin/bash
# Install a Finder-launchable wrapper around this checkout's existing environment.
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
DEST="$HOME/Applications/EFC Arena.app"
IDENTIFIER="org.embodiedfc.arena.quickgame"
if [[ -e "$DEST" ]]; then
  existing=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$DEST/Contents/Info.plist" 2>/dev/null || true)
  if [[ "$existing" != "$IDENTIFIER" ]]; then
    echo "Refusing to replace an unrelated app at $DEST" >&2; exit 1
  fi
fi
mkdir -p "$HOME/Applications"
STAGING="$(mktemp -d "$HOME/Applications/.efc-arena-install.XXXXXX")"
APP="$STAGING/EFC Arena.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources" "$STAGING/icon.iconset"
printf '%s\n' "$ROOT_DIR" > "$APP/Contents/Resources/root.txt"
cat > "$APP/Contents/MacOS/EFC Arena" <<'LAUNCHER'
#!/bin/bash
HERE="$(cd "$(dirname "$0")/.." && pwd)"
IFS= read -r ROOT_DIR < "$HERE/Resources/root.txt"
if [[ ! -x "$ROOT_DIR/scripts/launch_quick_game.sh" ]]; then
  /usr/bin/osascript -e 'display dialog "找不到 Arena 工作目录。请重新运行安装脚本。" with title "EFC Arena 无法启动" buttons {"好"} default button "好" with icon stop' >/dev/null 2>&1
  exit 1
fi
exec "$ROOT_DIR/scripts/launch_quick_game.sh"
LAUNCHER
chmod +x "$APP/Contents/MacOS/EFC Arena"
cat > "$APP/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>org.embodiedfc.arena.quickgame</string>
<key>CFBundleName</key><string>EFC Arena</string>
<key>CFBundleDisplayName</key><string>EFC Arena</string>
<key>CFBundleExecutable</key><string>EFC Arena</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleIconFile</key><string>Arena</string>
<key>CFBundleVersion</key><string>1</string>
<key>LSUIElement</key><true/>
</dict></plist>
PLIST
# Reuse the Arena mark; Quick Look renders the SVG and iconutil creates an app icon.
/usr/bin/qlmanage -t -s 1024 -o "$STAGING" "$ROOT_DIR/workbench/ui/mark.svg" >/dev/null 2>&1
PNG="$STAGING/mark.svg.png"
for size in 16 32 128 256 512; do
  /usr/bin/sips -z "$size" "$size" "$PNG" --out "$STAGING/icon.iconset/icon_${size}x${size}.png" >/dev/null
  double=$((size * 2))
  /usr/bin/sips -z "$double" "$double" "$PNG" --out "$STAGING/icon.iconset/icon_${size}x${size}@2x.png" >/dev/null
done
/usr/bin/iconutil -c icns "$STAGING/icon.iconset" -o "$APP/Contents/Resources/Arena.icns"
if [[ -e "$DEST" ]]; then
  mv "$DEST" "$STAGING/previous.app"
fi
mv "$APP" "$DEST"
/usr/bin/touch "$DEST"
echo "Installed $DEST"
echo "Open EFC Arena from Applications. It uses this checkout: $ROOT_DIR"
