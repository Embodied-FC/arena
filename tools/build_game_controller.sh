#!/usr/bin/env bash
# Build the vendored GameController, or locate an existing executable for launch.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
GC="$ROOT_DIR/gc"
NAME=arena-gc
SOURCE_BINARY="$GC/target/release/$NAME"
BUNDLED_BINARY="$ROOT_DIR/bin/$NAME"

fail() {
  printf 'GameController: %s\n' "$*" >&2
  exit 1
}

available() { [[ -f "$1" && -x "$1" ]]; }

usage() {
  cat <<'EOF'
Usage: tools/build_game_controller.sh [--ensure]

Build the native release executable from the locked Rust sources and print its path.
--ensure uses EFC_ARENA_GC_BINARY, the packaged executable, or the current cached
source build when available. Outside a source checkout it can also use arena-gc
from PATH. It builds only when the source checkout needs a new executable.
EOF
}

[[ $# -le 1 ]] || { usage >&2; exit 2; }
case "${1:-}" in
  -h|--help) usage; exit 0 ;;
  --ensure)
    if [[ -n "${EFC_ARENA_GC_BINARY:-}" ]]; then
      available "$EFC_ARENA_GC_BINARY" ||
        fail "EFC_ARENA_GC_BINARY is not an executable file: $EFC_ARENA_GC_BINARY"
      printf '%s/%s\n' "$(cd "$(dirname "$EFC_ARENA_GC_BINARY")" && pwd -P)" "$(basename "$EFC_ARENA_GC_BINARY")"
      exit 0
    fi
    if available "$BUNDLED_BINARY"; then
      printf '%s\n' "$BUNDLED_BINARY"
      exit 0
    fi
    if available "$SOURCE_BINARY" &&
        [[ -z "$(find "$GC" \( -path "$GC/target" -o -path "$GC/tests" \) -prune \
          -o -type f -newer "$SOURCE_BINARY" \
          \( -name '*.rs' -o -name '*.toml' -o -name '*.lock' -o -name '*.yaml' -o -name '*.h' \) -print -quit)" ]]; then
      printf '%s\n' "$SOURCE_BINARY"
      exit 0
    fi
    if [[ ! -f "$GC/Cargo.toml" ]] && candidate="$(command -v "$NAME")" && available "$candidate"; then
      printf '%s/%s\n' "$(cd "$(dirname "$candidate")" && pwd -P)" "$(basename "$candidate")"
      exit 0
    fi
    ;;
  "") ;;
  *) usage >&2; exit 2 ;;
esac

[[ -f "$GC/Cargo.toml" ]] ||
  fail "no bundled $BUNDLED_BINARY or Rust source; extract a host archive for this platform."
if ! command -v cargo >/dev/null && [[ -n "${HOME:-}" && -x "$HOME/.cargo/bin/cargo" ]]; then
  export PATH="$HOME/.cargo/bin:$PATH"
fi
command -v cargo >/dev/null ||
  fail "install Rust 1.82+ with Cargo, then run ./tools/build_game_controller.sh."
(
  cd "$GC"
  unset CARGO_BUILD_TARGET
  cargo build --release --locked --target-dir "$GC/target" --bin arena-gc
) >&2
available "$SOURCE_BINARY" || fail "build did not produce $SOURCE_BINARY"
printf '%s\n' "$SOURCE_BINARY"
