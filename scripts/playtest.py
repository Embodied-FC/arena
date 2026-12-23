#!/usr/bin/env python3
"""Run one local Studio Playtest session and emit JSON lines on stdout."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
import time
import traceback
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = "efc_playtest_v1"
FACTORY = "efc_starter_team:create_pilot"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--team-project", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True, help="compiled Starter Team match.json")
    parser.add_argument("--session-root", type=Path, required=True, help="parent directory for new sessions")
    parser.add_argument("--duration", type=int, default=120, help="playing time in simulation seconds")
    parser.add_argument("--debug", action="store_true", help="enable live strategy tracing and reload")
    parser.add_argument("--replay-from", type=Path, help="recorded match directory to restore")
    parser.add_argument("--replay-time", type=float, help="absolute simulation time to restore from the recording")
    args = parser.parse_args(argv)
    if args.duration <= 0:
        parser.error("--duration must be positive")
    if (args.replay_from is None) != (args.replay_time is None):
        parser.error("--replay-from and --replay-time must be used together")
    if args.replay_time is not None and (not math.isfinite(args.replay_time) or args.replay_time < 0):
        parser.error("--replay-time must be a finite, non-negative value")
    return args


def load_match(manifest: Path, project: Path) -> tuple[dict, Path, Path]:
    manifest = manifest.resolve(strict=True)
    project = project.resolve(strict=True)
    if not project.is_dir():
        raise ValueError(f"expected a team project directory: {project}")
    match = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(match, dict) or match.get("schema") != SCHEMA:
        raise ValueError(f"{manifest}: expected a compiled {SCHEMA} match")
    if match.get("factory") != FACTORY:
        raise ValueError(f"{manifest}: expected factory {FACTORY}")

    def absolute_path(field: str) -> Path:
        value = match.get(field)
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise ValueError(f"{manifest}: {field} must be an absolute path")
        return Path(value).resolve()

    runtime = absolute_path("runtimeRoot")
    sdk = absolute_path("sdkPath")
    source = absolute_path("source")
    if not runtime.is_relative_to(manifest.parent) or runtime == manifest.parent:
        raise ValueError(f"{manifest}: runtimeRoot must be staged alongside the manifest")
    if not source.is_relative_to(project):
        raise ValueError(f"{manifest}: source is outside the selected team project")
    staged_source = (runtime / source.relative_to(project)).resolve(strict=True)
    if not staged_source.is_relative_to(runtime):
        raise ValueError(f"{manifest}: staged source must stay inside runtimeRoot")
    digest = hashlib.sha256(staged_source.read_bytes().removeprefix(b"\xef\xbb\xbf")).hexdigest()
    if match.get("sourceHash") != digest:
        raise ValueError(f"{manifest}: staged strategy differs from the compiled source; rebuild Playtest")
    if not (sdk / "brain" / "__init__.py").is_file():
        raise ValueError(f"{manifest}: no Brain SDK package in sdkPath {sdk}")
    return match, runtime, sdk


def activate_runtime(runtime: Path, sdk: Path) -> None:
    sys.path[:0] = [str(ROOT), str(runtime), str(sdk)]
    sys.dont_write_bytecode = True
    for package, directory in (("efc_starter_team", runtime), ("brain", sdk)):
        spec = importlib.util.find_spec(package)
        expected = directory / package / "__init__.py"
        if spec is None or spec.origin is None or Path(spec.origin).resolve() != expected:
            raise ImportError(f"cannot load {package} from {expected}")


def write_session(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def run_match(args: argparse.Namespace, paths: dict, stop: threading.Event, emit) -> None:
    session = Path(paths["sessionDir"])
    match, runtime, sdk = load_match(args.manifest, args.team_project)
    write_session(session / "match.json", match)
    activate_runtime(runtime, sdk)
    os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
    os.environ.pop("EFC_PLAYTEST_SESSION", None)
    if args.debug:
        os.environ["EFC_PLAYTEST_SESSION"] = str(session)

    from robocup_core.contracts import MatchPhase
    from robots import discover
    from workbench import Workbench, WorkbenchConfig
    from workbench.app import seats_for_match
    from workbench.team_plugins import load_pilot_factory

    if stop.is_set():
        return
    asset = discover(ROOT).get("t2")
    workbench = Workbench(asset, WorkbenchConfig(
        seats=seats_for_match(5, ai="red", pitch="stadium", kickoff_formation=True),
        pitch="stadium",
        ball_position=(0.0, 0.0, 0.11),
        wait_for_pilot=False,
        port=0,
        record=Path(paths["matchDir"]),
        record_analysis=True,
        duration_s=args.duration,
        team_policies={1: load_pilot_factory(match["factory"])},
        playtest=True,
    ))
    try:
        if args.debug:
            from efc_starter_team.playtest import poll_reload

            workbench.set_playtest_reload(poll_reload)
        replay_origin = None
        if args.replay_from is not None:
            from workbench.playtest_replay import restore_replay_scene

            replay_origin = restore_replay_scene(workbench, args.replay_from, args.replay_time)
        if stop.is_set():
            return
        workbench.enable_player_3d("three")
        base_url = workbench.start()
        workbench.tick()
        if stop.is_set():
            return

        ready = {
            **paths,
            "browserUrl": f"{base_url}watch",
            "port": urlparse(base_url).port,
            "scene": {
                "robot": asset.key,
                "pitch": workbench.config.pitch,
                "field": dict(workbench.config.field),
            },
            **({"replayOrigin": replay_origin} if replay_origin is not None else {}),
            **({"tracePath": str(session / "trace.jsonl")} if args.debug else {}),
        }
        write_session(session / "session.json", ready)
        write_session(Path(paths["matchDir"]) / "scene.json", ready["scene"])
        controls = {"clockUrl": f"{base_url}api/playtest/clock",
                    "controlToken": workbench.match_view.token} if args.debug else {}
        emit("ready", **ready, **controls)

        while not stop.is_set() and workbench.engine.phase is not MatchPhase.FINISHED:
            started = time.monotonic()
            workbench.tick()
            stop.wait(max(0.0, workbench.dt_s - (time.monotonic() - started)))
        if not stop.is_set():
            # Keep the watch tab live with the final score while the replay is already usable.
            workbench.runner.close()
            workbench.match_view.analysis.save(Path(paths["matchDir"]))
            emit("finished", score=workbench.engine.score, frames=workbench.runner.frame_count)
            while not stop.wait(0.1):
                workbench.tick()
    finally:
        workbench.stop()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    try:
        root = args.session_root.resolve()
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        session = Path(tempfile.mkdtemp(prefix="playtest-", dir=root))
        log_path = session / "arena.log"
        log = log_path.open("xb", buffering=0)
    except OSError as exc:
        print(json.dumps({"event": "error", "message": str(exc)}), flush=True)
        return 1
    paths = {"sessionDir": str(session), "matchDir": str(session / "match"), "logPath": str(log_path)}
    with log, os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", buffering=1) as protocol:
        # Preserve stdout for machine events even if a policy or native library prints.
        sys.stdout.flush()
        sys.stderr.flush()
        os.dup2(log.fileno(), sys.stdout.fileno())
        os.dup2(log.fileno(), sys.stderr.fileno())
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(line_buffering=True)

        def emit(event: str, **fields) -> None:
            print(json.dumps({"event": event, **fields}, ensure_ascii=False), file=protocol, flush=True)

        try:
            emit("session", **paths)
            run_match(args, paths, stop, emit)
            emit("stopped", **paths)
        except BrokenPipeError:
            return 1
        except Exception as exc:
            traceback.print_exc()
            emit("error", message=str(exc), **paths)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
