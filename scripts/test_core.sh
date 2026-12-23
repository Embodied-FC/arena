#!/usr/bin/env bash
# Run the robocup_core test suite in the active Python environment.
#
# Usage:
#   ./scripts/test_core.sh              # all tests, requires t2-motion
#   ./scripts/test_core.sh --public     # tests independent of t2-motion
#   ./scripts/test_core.sh -k gateway   # any extra pytest flags
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

CONDA_ENV="${ROBOCUP_CONDA_ENV:-robocup_mujoco}"
CONDA_BIN="${CONDA_PREFIX:-}"

if [[ -n "${VIRTUAL_ENV:-}" && -x "${VIRTUAL_ENV}/bin/python" ]]; then
  PYTHON="${VIRTUAL_ENV}/bin/python"
elif [[ -n "$CONDA_BIN" && -x "$CONDA_BIN/bin/python" ]]; then
  PYTHON="$CONDA_BIN/bin/python"
elif [[ -x "$HOME/miniconda3/envs/$CONDA_ENV/bin/python" ]]; then
  PYTHON="$HOME/miniconda3/envs/$CONDA_ENV/bin/python"
elif [[ -x "$HOME/anaconda3/envs/$CONDA_ENV/bin/python" ]]; then
  PYTHON="$HOME/anaconda3/envs/$CONDA_ENV/bin/python"
else
  PYTHON="$(command -v python3)"
  echo "warning: conda env '$CONDA_ENV' not found; falling back to $PYTHON" >&2
fi

# macOS links both MuJoCo's and torch's OpenMP runtime into one process; without
# this the import aborts with the duplicate-OpenMP hint.
export KMP_DUPLICATE_LIB_OK="${KMP_DUPLICATE_LIB_OK:-TRUE}"

if [[ "${1:-}" == "--public" ]]; then
  shift
  exec "$PYTHON" -m pytest \
    robocup_core/tests/test_{arena,authority,camera_frames,contracts,game_controller,sensors}.py \
    robocup_core/tests/test_{geometric_hardware,hardware_match_view,t2_hardware}.py \
    robocup_core/tests/test_{t1_skills,robot_plugins,motion_services}.py \
    robocup_core/tests/test_{export_ai_replay,referee,field_engineering,team_plugins}.py \
    robocup_core/tests/test_{observation_pipeline,async_transport,recording_async,set_play,shared_rgbd}.py \
    robocup_core/tests/test_recording.py::test_bundle_rejects_missing_manifest \
    robocup_core/tests/test_recording.py::test_recording_real_mujoco_scene_replays_back \
    robocup_core/hardware/test_team_pose.py robocup_core/privileged/test_truth.py \
    scripts/tests/test_{hardware_launcher,layer_boundaries}.py \
    "$@"
fi

if ! "$PYTHON" -c 'from importlib.util import find_spec; raise SystemExit(find_spec("t2_motion") is None)'; then
  echo "Full regression requires t2-motion in $PYTHON. Install it from the local T2 checkout (see README), or run $0 --public." >&2
  exit 2
fi

exec "$PYTHON" -m pytest robocup_core/tests scripts/tests \
  robocup_core/hardware/test_team_pose.py robocup_core/privileged/test_truth.py "$@"
