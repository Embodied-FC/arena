#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ "${1:-}" == "stop" ]]; then
  exec "$ROOT_DIR/scripts/start_core.sh" "$@"
fi
exec "$ROOT_DIR/scripts/start_core.sh" --config "$ROOT_DIR/config/play.yaml" "$@"
