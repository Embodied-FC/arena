"""Run the Arena regression that requires no vendor assets or robot application."""

from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
CORE = 'robocup_core/tests'
MODULES = (
    'academy_bridge', 'arena', 'async_transport', 'authority', 'camera_frames',
    'contracts', 'game_controller', 'motion_services', 'official_gc_console',
    'referee', 'restart_law', 'sensors', 't2_actuators',
)
NODES = (
    'test_recording.py::test_bundle_rejects_missing_manifest',
    'test_recording_async.py::test_recording_modes_preserve_frames_and_terminal_logs',
    'test_recording_async.py::test_slow_writer_backpressures_and_close_waits_for_tail',
    'test_recording_async.py::test_recording_write_error_never_publishes_manifest',
    'test_recording_async.py::test_partial_jsonl_failure_never_publishes_manifest',
    'test_robot_plugins.py::test_new_plugin_builds_and_exports_profile',
    'test_robot_plugins.py::test_manifest_onnx_runs_in_a_real_workbench_tick',
)

if __name__ == '__main__':
    tests = [*(f'{CORE}/test_{name}.py' for name in MODULES), *(f'{CORE}/{node}' for node in NODES)]
    tests += ['robocup_core/hardware/test_team_pose.py', 'robocup_core/privileged/test_truth.py',
              'scripts/tests/test_layer_boundaries.py', 'scripts/tests/test_playtest.py']
    raise SystemExit(subprocess.call([sys.executable, '-m', 'pytest', *tests, *sys.argv[1:]], cwd=ROOT))
