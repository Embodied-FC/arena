#!/usr/bin/env bash
set -euo pipefail

source_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
python_bin="${PYTHON:-python}"
workspace="$(mktemp -d)"
trap 'rm -rf "$workspace"' EXIT

unset PYTHONPATH PYTHONHOME PYTEST_ADDOPTS PYTEST_PLUGINS
export PYTHONNOUSERSITE=1 PYTHONSAFEPATH=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1

"$python_bin" -I "$source_root/scripts/package_hardware_host.py" "$workspace/host.tar.gz"
mkdir "$workspace/extracted"
tar -xzf "$workspace/host.tar.gz" -C "$workspace/extracted"
cd "$workspace/extracted/roboverse-host"
shasum -a 256 --strict --quiet -c SHA256SUMS

"$python_bin" -I -m venv "$workspace/venv"
host_python="$workspace/venv/bin/python"
"$host_python" -I -m pip install -r requirements/hardware.txt pytest
"$host_python" -I - <<'PY'
from importlib.util import find_spec
from pathlib import Path

for module in ("torch", "t2_motion", "websockets", "brain_ros_bridge", "robocup_core", "efc_starter_team"):
    assert find_spec(module) is None, f"{module} resolves outside the extracted host"

for filename in (
    "robocup_core/robot/executor.py",
    "robocup_core/robot/gateway.py",
    "workbench/_player_payloads.py",
    "workbench/team_radio.py",
    "workbench/ui/app.js",
    "workbench/ui/controls.js",
    "workbench/ui/gamepad.js",
    "workbench/ui/index.html",
):
    assert not Path(filename).exists(), filename

for path in Path(".").rglob("*"):
    assert not {"brain_ros_bridge", "pilot_sdk", "pilots", "policies", "skills", "efc_starter_team",
                "motion", "t2_motion", "weights"} & set(path.parts), path
    assert path.name not in {
        "brain_bridge.py", "native_brain_pilot.py", "pilot_sdk_demo.py", "pilot_console.py",
        "motion_services.py", "motion_bridge.py", "parallel.py", "parallel.yaml",
    }, path
    assert path.suffix.lower() not in {".pt", ".pth", ".bin", ".onnx", ".vsix"}, path
PY

"$host_python" -I - <<'PY'
from pathlib import Path
import sys

import pytest

# The checkout stays off sys.path; tests can load replay code from the archive.
sys.path.insert(0, str(Path.cwd()))
raise SystemExit(pytest.main(["-q", "scripts/tests/test_hardware_launcher.py"]))
PY
