"""Build the standalone RoboVerse match host, without robot policies or weights."""

import argparse
import gzip
import hashlib
import io
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
MODEL = "robots/t2/model/T2_v1p2_31dof"
EXECUTABLES = frozenset({"scripts/start_match.sh"})
FILES = (
    "requirements/hardware.txt", "docs/HARDWARE_HOST.md",
    "scripts/start_match.sh", "scripts/_detached_launch.py",
    "scripts/build_batch_pd.sh", "robocup_core/backends/mujoco/batch_pd.c",
    "scripts/run_roboverse_hardware_match.py", "scripts/tests/test_hardware_launcher.py",
    "robots/__init__.py", "robots/t2/__init__.py", "robots/t2/profile.py",
    f"{MODEL}/T2_v1p2_31dof.xml", f"{MODEL}/meshes/*.STL",
    "robocup_core/__init__.py",
    *(f"robocup_core/arena/{name}.py" for name in (
        "__init__", "binding", "engine", "game_controller", "recording", "referee", "replay", "runner",
    )),
    "robocup_core/backends/__init__.py",
    *(f"robocup_core/backends/mujoco/{name}.py" for name in (
        "__init__", "batch_pd", "frames", "leg_camera", "perception", "plant", "scene", "sensors", "touch",
    )),
    *(f"robocup_core/contracts/{name}.py" for name in (
        "__init__", "control", "embodiment", "leg_pose", "observation", "rotation", "rules", "sensors", "skills",
    )),
    *(f"robocup_core/hardware/{name}.py" for name in (
        "__init__", "geometric", "observation_pipeline", "rgbd", "t2", "team_pose", "transport",
    )),
    "robocup_core/privileged/__init__.py", "robocup_core/privileged/truth.py",
    *(f"robocup_core/robot/{name}.py" for name in (
        "__init__", "profile", "release_manifest", "t2_actuators", "assets/__init__", "assets/registry",
        "sensors/__init__", "sensors/camera_projection", "sensors/providers", "sensors/registry",
    )),
    *(f"workbench/{name}.py" for name in (
        "__init__", "_observation_payloads", "_pitch_geometry", "_t2_appearance", "analysis", "app", "console", "game",
        "match_view", "observations", "pitch", "spectator", "team_plugins",
        "automatic_calls", "hub", "official_gc", "playtest_clock", "ready_positions", "restart_law", "trials",
    )),
    *(f"workbench/ui/{name}" for name in (
        "arena.js", "game.css", "mark.svg", "presentation.js", "score.css", "settings.js", "stadium.js",
        "timeline.js", "tactical-turf.js",
    )),
    "workbench/tactics/*.js", "workbench/tactics/sources/*.js",
    *(f"workbench/match/{name}" for name in (
        "analysis-3d.js", "analysis-field.js", "analysis-heat.js", "analysis.css", "analysis.html",
        "analysis.js", "index.html", "inspector.js", "match.css", "match.js", "playtest.js", "replay.js", "scene.js",
        "vendor/lucide/LICENSE", "vendor/three/LICENSE",
        "vendor/three/build/three.core.js", "vendor/three/build/three.module.js",
    )),
    *(f"workbench/match/vendor/lucide/icons/{name}.svg" for name in (
        "chart-no-axes-column", "crosshair", "eye", "flag", "gamepad-2", "gauge", "history",
        "maximize", "minimize", "monitor", "pause", "play", "rotate-ccw", "settings-2",
        "skip-back", "skip-forward", "video", "volume-2", "x",
    )),
    *(f"assets/pitch/{name}" for name in (
        "2026_beijing_5v5_Lines.stl", "arena.png", "football.png", "net.obj", "seating.png", "stand.obj",
        "surround.png", "turf.png",
    )),
    *(f"assets/t2/{name}" for name in (
        "README.md", "game-full.json.gz", "game-lite.json.gz", "head.png", "head_orm.png",
        "torso.png", "torso_orm.png",
    )),
)


def sources():
    paths = set()
    for pattern in FILES:
        matches = list(ROOT.glob(pattern))
        if not matches:
            raise FileNotFoundError(pattern)
        paths.update(matches)
    for path in sorted(paths):
        if path.is_symlink() or not path.resolve().is_relative_to(ROOT):
            raise ValueError(f"Unexpected external asset: {path}")
        data = path.read_bytes()
        if data.startswith(b"version https://git-lfs.github.com/spec/"):
            raise ValueError(f"Missing Git LFS content: {path}")
        yield path.relative_to(ROOT).as_posix(), data


def write_archive(output):
    hashes = []
    with output.open("xb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as stream:
        with tarfile.open(mode="w|", fileobj=stream) as archive:
            def add(name, data):
                info = tarfile.TarInfo("roboverse-host/" + name)
                info.size = len(data)
                info.mode = 0o755 if name in EXECUTABLES else 0o644
                archive.addfile(info, io.BytesIO(data))

            for name, data in sources():
                add(name, data)
                hashes.append(f"{hashlib.sha256(data).hexdigest()}  {name}\n")
            add("SHA256SUMS", "".join(hashes).encode())


def build(output):
    with TemporaryDirectory(dir=output.parent) as directory:
        staged = Path(directory) / "host.tar.gz"
        write_archive(staged)
        output.hardlink_to(staged)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    build(parser.parse_args().output)
