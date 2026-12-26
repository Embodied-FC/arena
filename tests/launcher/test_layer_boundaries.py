"""Repository layout and runtime dependency boundaries."""

from __future__ import annotations

import ast
from importlib.util import resolve_name
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[2]
PACKAGE = PROJECT / "efc_arena"
ROOT = PACKAGE / "core"


def test_active_layers_do_not_reference_legacy_packages():
    forbidden = ("mujoco_runtime", "brain_debug_tool", "robocup_core", "import workbench", "from workbench")
    offenders: list[str] = []
    for directory in (PACKAGE, PROJECT / "launcher"):
        for path in directory.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            tree = ast.parse(text)
            robot_import = any(
                (isinstance(node, ast.Import) and any(alias.name.partition(".")[0] == "robots" for alias in node.names))
                or (isinstance(node, ast.ImportFrom) and (node.module or "").partition(".")[0] == "robots")
                for node in ast.walk(tree)
            )
            if robot_import or any(name in text for name in forbidden):
                offenders.append(str(path.relative_to(PROJECT)))
    assert not offenders, f"active packages reference legacy packages: {offenders}"


def test_retired_roots_and_entry_points_are_absent():
    retired = ("asset", "policy", "robots", "mujoco_runtime", "brain_debug_tool", "brain_ros_bridge",
               "robocup_core", "workbench", "core", "server", "web", "integrations", "assets",
               "efc_arena/core/pilots", "efc_arena/software", "tools/obs-gamepad",
               "tools/blind-spot", "scripts", "launcher/pilot_console.py", "launcher/playtest.py",
               "efc_arena/server/playtest_hardware.py", "efc_arena/server/playtest_clock.py",
               "efc_arena/server/_player_session.py", "efc_arena/server/_player_ws.py",
               "efc_arena/web/ui/app.js")
    assert not [path for name in retired if (path := PROJECT / name).exists() or path.is_symlink()]


def test_software_seat_modules_are_outside_arena():
    """Control code lives with the callers that assemble software seats."""
    from importlib.util import find_spec

    assert find_spec("efc_arena.software") is None
    modules = (
        "authority", "context", "executor", "gates", "gateway", "recovery_guard", "skill_registry",
        "eigen_policy", "motion", "policy_runtime", "skills",
    )
    for module in modules:
        assert find_spec(f"efc_arena.core.robot.{module}") is None


def test_kernel_package_import_is_light():
    """Importing the contracts must not pull mujoco or torch."""

    import subprocess
    import sys

    code = (
        "import sys, efc_arena.core.contracts;"
        "print('mujoco' in sys.modules, 'torch' in sys.modules)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(PROJECT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False False"


def test_kernel_has_no_renderer_imports():
    """The kernel must stay importable without mujoco-studio / mjrf."""

    offenders: list[str] = []
    for path in ROOT.rglob("*.py"):
        if "tests" in path.parts or "__pycache__" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        package = ".".join(path.parent.relative_to(PROJECT).parts)
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                module = resolve_name("." * node.level + (node.module or ""), package)
                modules = [module] if node.module else [f"{module}.{alias.name}" for alias in node.names]
            for module in modules:
                rendered = module.startswith(
                    ("mujoco.studio", "mujoco.mjrf", "mujoco_studio_wasm")
                )
                outer_layer = module == "efc_arena" or (
                    module.startswith("efc_arena.") and module != "efc_arena.core"
                    and not module.startswith("efc_arena.core.")
                )
                if rendered or outer_layer or module.split(".")[0] in {
                    "robots", "brain", "brain_ros_bridge", "rclpy", "adapters",
                    "efc", "efc_league", "efc_starter_team", "efc_t2_motion", "t2_motion",
                }:
                    offenders.append(f"{path.relative_to(ROOT)}:{module}")
    assert not offenders, f"kernel imports optional product code: {offenders}"


def test_core_and_server_import_without_studio_or_motion():
    import subprocess
    import sys

    code = """
import importlib.abc, sys
class BlockOptionalPackages(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        optional = {"mujoco_studio_wasm", "adapters", "efc_league", "t2_motion", "efc_t2_motion", "efc_starter_team", "efc", "brain"}
        if fullname.partition(".")[0] in optional or fullname.startswith(("mujoco.studio", "mujoco.mjrf")):
            raise ImportError(f"unexpected optional dependency: {fullname}")
sys.meta_path.insert(0, BlockOptionalPackages())
import efc_arena.core.contracts
from efc_arena.server import MatchHost
"""
    result = subprocess.run([sys.executable, "-c", code], cwd=str(PROJECT),
                            capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stderr


def test_canonical_imports_do_not_collide_with_another_products_server(tmp_path):
    import subprocess
    import sys

    (tmp_path / "server.py").write_text("NAME = 'another product'\n")
    code = """
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
import server
import sys

assert server.NAME == "another product"
sys.path.insert(1, sys.argv[1])
from efc_arena.server import MatchHost
from efc_arena.integrations.team_plugins import RobotPilotContext

assert MatchHost.__module__ == "efc_arena.server.app"
assert RobotPilotContext.__module__ == "efc_arena.integrations.team_plugins"
assert list(import_module("efc_arena").__path__) == [str(Path(sys.argv[1]) / "efc_arena")]
assert all(find_spec(module) is None for module in ("workbench", "robocup_core", "efc_arena.core.pilots"))
assert import_module("server") is server
"""
    result = subprocess.run(
        [sys.executable, "-c", code, str(PROJECT)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
