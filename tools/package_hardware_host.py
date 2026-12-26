"""Build the standalone Arena match host, without robot policies or weights."""

import argparse
import gzip
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
GC_BINARY = "bin/arena-gc"
EXECUTABLES = frozenset({GC_BINARY, "tools/build_game_controller.sh", "launcher/start_match.sh", "launcher/arena-server"})
RECEIPT_FIELDS = ("kind", "id", "name", "version", "repository", "revision", "license", "path", "sha256")
SERVER_MODULES = (
    "analysis", "analysis_assets", "app", "console", "game",
    "match_control", "match_view", "spectator", "telemetry", "automatic_calls",
    "debug_clock", "playtest_replay", "ready_positions", "restart_law", "rgbd", "rig",
)
INTEGRATION_MODULES = ("debug_telemetry", "observation_payloads", "official_gc", "team_plugins")
FILES = (
    "LICENSE", "gc/LICENSE", "gc/THIRD_PARTY_NOTICES.txt", "tools/build_game_controller.sh",
    "examples/debug/efc_debug.py", "launcher/export_replay.py",
    "requirements/hardware.txt", "docs/HARDWARE_HOST.md", "docs/DEBUG_TELEMETRY.md", "docs/ROBOT_BODIES.md",
    "config/match.yaml", "launcher/match.py", "launcher/match_control_client.py", "launcher/match_roster.py",
    "launcher/start_match.sh", "launcher/_detached_launch.py", "launcher/seat_identity.py",
    "launcher/arena-server", "launcher/desktop.py", "launcher/desktop_composer.py",
    "launcher/fleet.py", "launcher/fleet_network.py", "docs/design-philosophy.md",
    "docs/CORE_ARCHITECTURE.md", "docs/MATCH_DIAGNOSTICS.md", "docs/MATCH_RECORDING.md",
    "docs/AUTOMATIC_REFEREE.md", "docs/HSL_RULES_2026.md",
    "docs/zh/*.md", "docs/zh/examples/seat_probe.py",
    "efc_arena/web/launcher/*.html", "efc_arena/web/launcher/*.css", "efc_arena/web/launcher/*.js",
    "tools/build_batch_pd.sh", "efc_arena/core/backends/mujoco/batch_pd.c",
    "launcher/hardware_match.py", "tests/launcher/test_hardware_launcher.py",
    "tests/launcher/test_analysis_assets.py",
    "tests/launcher/test_seat_identity.py", "tests/launcher/test_mixed_hardware_match.py",
    "tests/launcher/test_archived_hardware_match.py", "tests/__init__.py", "tests/robot_fixture.py",
    "efc_arena/core/__init__.py", "efc_arena/private_paths.py",
    *(f"efc_arena/core/arena/{name}.py" for name in (
        "__init__", "automatic_gc", "binding", "engine", "game_controller", "gc_client",
        "recording", "referee", "replay", "runner",
    )),
    "efc_arena/core/backends/__init__.py",
    *(f"efc_arena/core/backends/mujoco/{name}.py" for name in (
        "__init__", "batch_pd", "frames", "perception", "plant", "scene", "sensors", "touch",
    )),
    *(f"efc_arena/core/contracts/{name}.py" for name in (
        "__init__", "control", "embodiment", "pose", "observation", "rotation", "rules", "sensors", "skills",
    )),
    "efc_arena/core/field/**/*.py",
    *(f"efc_arena/core/hardware/{name}.py" for name in (
        "__init__", "descriptor", "geometric", "observation", "observation_pipeline", "rgbd", "team_pose", "transport",
        "virtual",
    )),
    "efc_arena/core/privileged/__init__.py", "efc_arena/core/privileged/truth.py",
    *(f"efc_arena/core/robot/{name}.py" for name in (
        "__init__", "actuators", "appearance", "profile", "release_manifest", "ros_driver",
        "assets/__init__", "assets/appearance", "assets/package", "assets/registry",
        "sensors/__init__", "sensors/camera_projection", "sensors/providers", "sensors/registry",
    )),
    "efc_arena/__init__.py", "efc_arena/server/__init__.py", "efc_arena/integrations/__init__.py",
    "efc_arena/web/__init__.py", "efc_arena/web/robot_assets.py", "efc_arena/web/field-markings.js",
    "efc_arena/assets/__init__.py",
    *(f"efc_arena/server/{name}.py" for name in SERVER_MODULES),
    *(f"efc_arena/server/replay_export/{name}.py" for name in ("__init__", "html", "trajectory", "video")),
    *(f"efc_arena/integrations/{name}.py" for name in INTEGRATION_MODULES),
    *(f"efc_arena/web/ui/{name}" for name in (
        "arena.js", "game.css", "mark.svg", "presentation.js", "rgbd.js", "robot-rig.js", "score.css", "settings.js",
        "stadium.js", "timeline.js", "tactical-turf.js",
    )),
    "efc_arena/web/gc/*", "efc_arena/web/layers/*.js", "efc_arena/web/layers/sources/*.js",
    *(f"efc_arena/web/match/{name}" for name in (
        "analysis-3d.js", "analysis-field.js", "analysis-telemetry.js", "analysis.css", "analysis.html",
        "analysis.js", "layer-panel.js", "layer-panel.css", "index.html", "inspector.js", "live-layers.js",
        "match.css", "match.js", "playtest.js", "replay.js",
        "vendor/lucide/LICENSE", "vendor/three/LICENSE",
        "vendor/three/build/three.core.js", "vendor/three/build/three.module.js",
    )),
    *(f"efc_arena/web/match/vendor/lucide/icons/{name}.svg" for name in (
        "chart-no-axes-column", "crosshair", "flag", "gauge", "history",
        "maximize", "minimize", "monitor", "pause", "play", "rotate-ccw", "settings-2",
        "skip-back", "skip-forward", "video", "volume-2", "x",
    )),
    "efc_arena/assets/pitch/**/*.yaml",
    *(f"efc_arena/assets/pitch/materials/{name}" for name in (
        "arena.png", "football.png", "net.obj", "seating.png", "stand.obj", "surround.png", "turf.png",
    )),
)


def source_bytes(path, root=ROOT):
    relative = path.relative_to(root)
    if not path.is_file() or not path.resolve().is_relative_to(root.resolve()) or any(
        parent.is_symlink() for parent in (path, *path.parents) if parent.is_relative_to(root)
    ):
        raise ValueError(f"Unexpected external asset: {relative}")
    data = path.read_bytes()
    if data.startswith(b"version https://git-lfs.github.com/spec/"):
        raise ValueError(f"Missing Git LFS content: {relative}")
    return data


def installed_sources(library):
    if not library.is_dir() or library.is_symlink():
        raise ValueError(f"Expected a robot asset directory: {library}")
    library = library.resolve()

    # Reuse Arena's installed body validation in a registry for this library
    # alone; the project and runtime search paths do not add to an archive.
    sys.path.insert(0, str(ROOT))
    try:
        from efc_arena.core.robot.assets.package import register_installed
        from efc_arena.core.robot.assets.registry import AssetRegistry
    finally:
        sys.path.pop(0)

    registry = AssetRegistry(ROOT)
    register_installed(registry, library, strict=True)
    if not registry.keys:
        raise ValueError(f"No installed robot bodies in {library}")
    prefix = Path(".efc/assets")
    for key in registry.keys:
        asset = registry.get(key, verify_manifest=True)
        receipt = asset.install_dir / "install.json"
        for path, sha in sorted(asset.installed_files.items()):
            relative = path.relative_to(library)
            data = source_bytes(path, library)
            if hashlib.sha256(data).hexdigest() != sha:
                raise ValueError(f"{key}: {relative} changed while packaging")
            if path == receipt:
                entry = json.loads(data)
                # Keep only the fields used by the installed body format.
                data = (json.dumps({name: entry[name] for name in RECEIPT_FIELDS if name in entry}, indent=2) + "\n").encode()
            yield (prefix / relative).as_posix(), data


def sources(gc_binary, library):
    paths = set()
    for pattern in FILES:
        matches = list(ROOT.glob(pattern))
        if not matches:
            raise FileNotFoundError(pattern)
        paths.update(matches)
    for path in sorted(paths):
        yield path.relative_to(ROOT).as_posix(), source_bytes(path)
    if library is not None:
        yield from installed_sources(library)
    yield GC_BINARY, gc_binary.read_bytes()


def write_archive(output, gc_binary, library):
    write_files(output, sources(gc_binary, library), EXECUTABLES)


def write_files(output, files, executables):
    hashes = []
    with output.open("xb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as stream:
        with tarfile.open(mode="w|", fileobj=stream) as archive:
            def add(name, data):
                info = tarfile.TarInfo("arena-host/" + name)
                info.size = len(data)
                info.mode = 0o755 if name in executables else 0o644
                archive.addfile(info, io.BytesIO(data))

            for name, data in files:
                add(name, data)
                hashes.append(f"{hashlib.sha256(data).hexdigest()}  {name}\n")
            add("SHA256SUMS", "".join(hashes).encode())


def build(output, library=None):
    if output.exists():
        raise FileExistsError(output)
    gc_binary = Path(subprocess.check_output([ROOT / "tools/build_game_controller.sh"], text=True).strip())
    with TemporaryDirectory(dir=output.parent) as directory:
        staged = Path(directory) / "host.tar.gz"
        write_archive(staged, gc_binary, library)
        output.hardlink_to(staged)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--robot-assets", type=Path, metavar="DIR",
                        help="include validated installed robot bodies from DIR (default: none)")
    args = parser.parse_args()
    build(args.output, args.robot_assets)
