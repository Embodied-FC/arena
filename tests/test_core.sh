#!/usr/bin/env bash
# Run the efc_arena.core test suite in the active Python environment.
#
# Usage:
#   ./tests/test_core.sh              # run the self-contained suite
#   ./tests/test_core.sh --public     # Arena tests with self-contained fixtures
#   ./tests/test_core.sh -k hardware   # any extra pytest flags
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

CONDA_ENV="${ROBOCUP_CONDA_ENV:-robocup_mujoco}"
CONDA_BIN="${CONDA_PREFIX:-}"

if [[ -n "${VIRTUAL_ENV:-}" && -x "${VIRTUAL_ENV}/bin/python" ]]; then
  PYTHON="${VIRTUAL_ENV}/bin/python"
elif [[ -n "$CONDA_BIN" && -x "$CONDA_BIN/bin/python" ]]; then
  PYTHON="$CONDA_BIN/bin/python"
elif [[ -x "$ROOT_DIR/.venv/bin/python" ]]; then
  PYTHON="$ROOT_DIR/.venv/bin/python"
elif [[ -x "$HOME/miniconda3/envs/$CONDA_ENV/bin/python" ]]; then
  PYTHON="$HOME/miniconda3/envs/$CONDA_ENV/bin/python"
elif [[ -x "$HOME/anaconda3/envs/$CONDA_ENV/bin/python" ]]; then
  PYTHON="$HOME/anaconda3/envs/$CONDA_ENV/bin/python"
else
  PYTHON="$(command -v python3)"
  echo "warning: conda env '$CONDA_ENV' not found; falling back to $PYTHON" >&2
fi

if [[ "${1:-}" == "--public" ]]; then
  shift
fi
EFC_ARENA_GC_BINARY="$("$ROOT_DIR/tools/build_game_controller.sh" --ensure)"
export EFC_ARENA_GC_BINARY
exec "$PYTHON" -m pytest "$@"
