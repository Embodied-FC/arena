"""Repository layout and runtime dependency boundaries."""

from __future__ import annotations

import ast
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[2]
ROOT = PROJECT / "robocup_core"


def test_active_layers_do_not_reference_legacy_packages():
    forbidden = ("mujoco_runtime", "brain_debug_tool")
    offenders: list[str] = []
    for directory in (ROOT, PROJECT / "workbench", PROJECT / "robots"):
        for path in directory.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if any(name in text for name in forbidden):
                offenders.append(str(path.relative_to(PROJECT)))
    assert not offenders, f"active packages reference legacy packages: {offenders}"


def test_retired_roots_and_entry_points_are_absent():
    retired = ("asset", "policy", "mujoco_runtime", "brain_debug_tool", "brain_ros_bridge",
               "tools/blind-spot", "scripts/start_match_legacy.sh", "scripts/brain_bridge.py",
               "scripts/acceptance_match.py", "scripts/native_brain_pilot.py",
               "scripts/run_roboverse_match.py")
    assert not [path for name in retired if (path := PROJECT / name).exists() or path.is_symlink()]


def test_kernel_package_import_is_light():
    """Importing the contracts must not pull mujoco or torch."""

    import subprocess
    import sys

    code = (
        "import sys, robocup_core.contracts;"
        "print('mujoco' in sys.modules, 'torch' in sys.modules)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(ROOT.parent),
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
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules = [node.module]
            for module in modules:
                rendered = module.startswith(
                    ("mujoco.studio", "mujoco.mjrf", "mujoco_studio_wasm")
                )
                if rendered or module.split(".")[0] in {"workbench", "robots", "brain_ros_bridge", "rclpy"}:
                    offenders.append(f"{path.relative_to(ROOT)}:{module}")
    assert not offenders, f"kernel imports the rendering stack: {offenders}"


_STUDIO_BLOCK_PROBE = """
import importlib.abc, sys

class _BlockStudio(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "mujoco.studio" or fullname.startswith("mujoco.studio."):
            raise ImportError("studio blocked for probe")
        if fullname in ("mujoco.mjrf",):
            raise ImportError("mjrf blocked for probe")
        return None

sys.meta_path.insert(0, _BlockStudio())

import robocup_core.contracts
import robocup_core.robot.skills
import robocup_core.pilots
import workbench
from workbench import RendererUnavailable, ensure_studio_available

try:
    ensure_studio_available()
except RendererUnavailable as exc:
    print("guard", "mujoco-studio", str(exc).splitlines()[0])
else:
    raise SystemExit("expected RendererUnavailable")
"""


def test_kernel_and_workbench_import_without_studio():
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "-c", _STUDIO_BLOCK_PROBE],
        cwd=str(ROOT.parent),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stderr
    assert "guard mujoco-studio" in result.stdout
