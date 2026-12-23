#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
case "$(uname -s)" in
    Darwin) suffix=dylib; shared=(-dynamiclib -undefined dynamic_lookup) ;;
    Linux) suffix=so; shared=(-shared) ;;
    *) echo "T2 batch PD supports macOS and Linux" >&2; exit 1 ;;
esac
output="${1:-$root/.runtime/native/librobocup_batch_pd.$suffix}"
mkdir -p "$(dirname "$output")"
temp="$(mktemp "$output.XXXXXXXX")"
trap 'rm -f "$temp"' EXIT
include="${PYTHON_INCLUDE:-$("${PYTHON:-python3}" -c 'import sysconfig; print(sysconfig.get_path("include"))')}"
"${CC:-cc}" -std=c11 -O3 -fPIC "${shared[@]}" -ffp-contract=off -fno-fast-math -I"$include" \
    -Wall -Wextra -Werror "$root/robocup_core/backends/mujoco/batch_pd.c" -o "$temp"
mv "$temp" "$output"
printf '%s\n' "$output"
