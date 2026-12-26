#!/usr/bin/env bash
set -euo pipefail

source_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
python_bin="$(command -v "${PYTHON:-python}")"
python_bin="$(cd "$(dirname "$python_bin")" && pwd -P)/$(basename "$python_bin")"
workspace="$(mktemp -d)"
workspace="$(cd "$workspace" && pwd -P)"
trap 'rm -rf "$workspace"' EXIT

unset PYTHONPATH PYTHONHOME PYTEST_ADDOPTS PYTEST_PLUGINS EFC_ARENA_GC_BINARY EFC_ROBOT_ASSETS EFC_PROJECT_ROBOT_ASSETS
export PYTHONNOUSERSITE=1 PYTHONSAFEPATH=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1

staged_library="$workspace/staged-assets"
"$python_bin" -I - "$source_root" "$staged_library" <<'PY'
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
from tests.robot_fixture import mixed_match_bodies

library = Path(sys.argv[2])
mixed_match_bodies(library)
folder = library / "test-fixture"
root = folder / "source/robot"
for name in ("private-notes.txt", "unlisted.stl"):
    (root / name).write_text("must not be archived")
(folder / "source/elsewhere.xml").write_text("outside receipt path")
(folder / "NOTICE.txt").write_text("outside receipt path")
PY

EFC_ROBOT_ASSETS="$staged_library" EFC_PROJECT_ROBOT_ASSETS="$staged_library" \
    "$python_bin" -I "$source_root/tools/package_hardware_host.py" "$workspace/empty-host.tar.gz"
tar -tzf "$workspace/empty-host.tar.gz" > "$workspace/empty-members"
if grep -E '^arena-host/(\.efc/assets|robots)/' "$workspace/empty-members"; then
    echo 'A host built without --robot-assets contains robot assets' >&2
    exit 1
fi
"$python_bin" -I "$source_root/tools/package_hardware_host.py" "$workspace/host.tar.gz" \
    --robot-assets "$staged_library"
mkdir "$workspace/extracted"
tar -xzf "$workspace/host.tar.gz" -C "$workspace/extracted"
cd "$workspace/extracted/arena-host"
shasum -a 256 --strict --quiet -c SHA256SUMS
cmp LICENSE "$source_root/LICENSE"
cmp gc/LICENSE "$source_root/gc/LICENSE"
cmp gc/THIRD_PARTY_NOTICES.txt "$source_root/gc/THIRD_PARTY_NOTICES.txt"
test "$(./tools/build_game_controller.sh --ensure)" = "$(pwd -P)/bin/arena-gc"

# The extracted binary must start and load the official rules without Cargo or
# the checkout. The integration tests below verify the native host and wire adapter.
"$python_bin" -I - <<'PY'
import json
from pathlib import Path
import subprocess

assert not Path("gc/Cargo.toml").exists()
request = {"id": 1, "op": "setup", "teams": [
    {"id": 117, "name": "Blue", "players": [1, 2, 3, 4, 5]},
    {"id": 118, "name": "Red", "players": [1, 2, 3, 4, 5]},
]}
reply = json.loads(subprocess.check_output(
    ["./bin/arena-gc"], input=json.dumps(request) + "\n", encoding="utf-8", timeout=5,
))
assert reply["ok"] and reply["id"] == 1, reply
assert reply["gc_version"] == "v7.0.0" and reply["state"]["state"] == "initial", reply
assert [team["id"] for team in reply["state"]["teams"]] == [117, 118], reply
PY

"$python_bin" -I -m venv "$workspace/venv"
host_python="$workspace/venv/bin/python"
"$host_python" -I -m pip install -r requirements/hardware.txt pytest
"$host_python" -I - "$workspace" <<'PY'
import gzip
from importlib.util import find_spec
import json
from pathlib import Path
import sys

for module in ("torch", "t2_motion", "efc_t2_motion", "websockets", "brain", "brain_ros_bridge",
               "adapters", "efc", "efc_league", "efc_arena", "efc_starter_team", "robots"):
    assert find_spec(module) is None, f"{module} resolves outside the extracted host"

assert Path("efc_arena/integrations/debug_telemetry.py").is_file()
assert Path("efc_arena/integrations/observation_payloads.py").is_file()
assert Path("efc_arena/core/hardware/descriptor.py").is_file()
assert Path("efc_arena/server/rgbd.py").is_file()
assert Path("efc_arena/server/rig.py").is_file()
assert Path("efc_arena/web/robot_assets.py").is_file()
assert Path("efc_arena/web/ui/rgbd.js").is_file()
assert Path("launcher/hardware_match.py").is_file()
assert Path("launcher/arena-server").stat().st_mode & 0o111
assert Path("efc_arena/web/launcher/composer.js").is_file()
assert Path("examples/debug/efc_debug.py").is_file()

library = Path(".efc/assets")
assert {item.relative_to(library).as_posix() for item in library.rglob("*") if item.is_file()} == {
    f"{body}/{file}" for body in ("test-fixture", "test-fixture-alt")
    for file in ("install.json", "source/robot/robot.yaml", "source/robot/model.xml")
}
config = {"version": 3, "duration_s": 2, "field": "stadium", "referee_balance": True,
          "roster": {"blue_1": "test-fixture/1.0.0", "red_1": "test-fixture-alt/1.0.0"}}
(Path(sys.argv[1]) / "archive-match.yaml").write_text(json.dumps(config))

for filename in (
    "robocup_core",
    "robots",
    "workbench",
    "efc_arena/integrations/workshop.py",
    "efc_arena/software",
    "efc_arena/integrations/pilot_payloads.py",
    "efc_arena/server/_observation_payloads.py",
    "efc_arena/server/_player_payloads.py",
    "efc_arena/server/hub.py",
    "efc_arena/server/playtest_clock.py",
    "efc_arena/server/playtest_hardware.py",
    "efc_arena/server/team_radio.py",
    "efc_arena/web/ui/app.js",
    "efc_arena/web/ui/controls.js",
    "efc_arena/web/ui/gamepad.js",
    "efc_arena/web/ui/first-person.js",
    "efc_arena/web/ui/index.html",
    "launcher/playtest.py",
    "requirements/workbench.txt",
):
    assert not Path(filename).exists(), filename

for path in Path(".").rglob("*"):
    assert not {"brain", "brain_ros_bridge", "adapters", "efc", "efc_league", "sdk", "pilot_sdk",
                "pilots", "policies", "skills", "efc_starter_team",
                "motion", "t2_motion", "efc_t2_motion", "weights"} & set(path.parts), path
    assert path.name not in {
        "brain_bridge.py", "native_brain_pilot.py", "pilot_sdk_demo.py", "pilot_console.py",
        "motion_services.py", "motion_bridge.py", "parallel.py", "parallel.yaml",
    }, path
    assert path.suffix.lower() not in {".pt", ".pth", ".bin", ".onnx", ".vsix"}, path

sys.path.insert(0, str(Path.cwd()))
from efc_arena.server.replay_export.html import packed_modules

modules = dict(json.loads(gzip.decompress(packed_modules())))
assert "analysis.js" in modules and "efc_arena/web/ui/robot-rig.js" in modules
PY

# Keep the script directory on sys.path so the documented CLI can import its
# sibling launcher modules. The virtual environment has no checkout installed.
env -u PYTHONSAFEPATH "$host_python" launcher/match.py validate "$workspace/archive-match.yaml"
env -u PYTHONSAFEPATH "$host_python" launcher/desktop.py --help > /dev/null
"$host_python" -I launcher/export_replay.py --help > /dev/null
export EFC_TEST_ARCHIVED_BODIES=1 EFC_ROBOT_ASSETS="$PWD/.efc/assets"

env -u PYTHONSAFEPATH "$host_python" -I - "$@" <<'PY'
from pathlib import Path
import sys

import pytest

# The checkout stays off sys.path; tests can load replay code from the archive.
sys.path.insert(0, str(Path.cwd()))
from efc_arena.server.debug_clock import DebugClock
from efc_arena.server.playtest_replay import restore_replay_scene

raise SystemExit(pytest.main([
    "-q",
    "tests/launcher/test_hardware_launcher.py", "tests/launcher/test_seat_identity.py",
    "tests/launcher/test_archived_hardware_match.py", "tests/launcher/test_mixed_hardware_match.py", *sys.argv[1:],
]))
PY
