"""Match replay: load a bundle and drive a scene or a HUD from it."""

from __future__ import annotations

import bisect
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from .recording import SCHEMA_VERSION


class ReplayError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ReplayFrame:
    index: int
    sim_time: float
    qpos: np.ndarray
    ball: np.ndarray | None = None


@dataclass(frozen=True, slots=True)
class ReplayBundle:
    path: Path
    manifest: Mapping[str, Any]
    frames: tuple[ReplayFrame, ...]
    events: tuple[Mapping[str, Any], ...]
    commands: tuple[Mapping[str, Any], ...]

    @property
    def duration_s(self) -> float:
        if not self.frames:
            return 0.0
        return float(self.frames[-1].sim_time - self.frames[0].sim_time)

    def frame_at(self, index: int) -> ReplayFrame:
        if not self.frames:
            raise ReplayError("bundle has no frames")
        if index < 0:
            index += len(self.frames)
        if not 0 <= index < len(self.frames):
            raise ReplayError(f"frame index {index} is outside 0..{len(self.frames) - 1}")
        return self.frames[index]

    def frame_at_time(self, sim_time: float) -> ReplayFrame:
        if not self.frames:
            raise ReplayError("bundle has no frames")
        times = [frame.sim_time for frame in self.frames]
        index = bisect.bisect_right(times, float(sim_time)) - 1
        return self.frames[max(0, min(index, len(self.frames) - 1))]

    def events_of(self, kind: str) -> tuple[Mapping[str, Any], ...]:
        return tuple(event for event in self.events if event.get("kind") == kind)


def load_bundle(path: str | Path) -> ReplayBundle:
    root = Path(path)
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        raise ReplayError(f"missing manifest: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    version = manifest.get("schema_version")
    if version not in (1, SCHEMA_VERSION):
        raise ReplayError(
            f"unsupported bundle schema {version!r}; expected 1 or {SCHEMA_VERSION}"
        )
    nq = int(manifest.get("nq", 0))
    qpos_parts: list[np.ndarray] = []
    time_parts: list[np.ndarray] = []
    ball_parts: list[np.ndarray] = []
    for name in manifest.get("chunks", []):
        chunk_path = root / str(name)
        if not chunk_path.is_file():
            raise ReplayError(f"missing chunk: {chunk_path}")
        with np.load(chunk_path) as data:
            qpos = np.asarray(data["qpos"], dtype=np.float32)
            times = np.asarray(data["sim_time"], dtype=np.float64)
            if qpos.ndim != 2 or qpos.shape[1] != nq:
                raise ReplayError(f"{chunk_path.name}: qpos shape {qpos.shape} does not match nq={nq}")
            if times.shape != (qpos.shape[0],):
                raise ReplayError(f"{chunk_path.name}: sim_time does not match qpos rows")
            qpos_parts.append(qpos)
            time_parts.append(times)
            if "ball" in data:
                ball_parts.append(np.asarray(data["ball"], dtype=np.float32))
    if not qpos_parts:
        raise ReplayError(f"{root}: bundle has no frames")
    qpos_all = np.concatenate(qpos_parts, axis=0)
    time_all = np.concatenate(time_parts, axis=0)
    ball_all = np.concatenate(ball_parts, axis=0) if ball_parts else None
    if np.any(np.diff(time_all) < 0.0):
        raise ReplayError(f"{root}: sim_time is not monotonic")

    frames = tuple(
        ReplayFrame(
            index=index,
            sim_time=float(time_all[index]),
            qpos=qpos_all[index].copy(),
            ball=None if ball_all is None else ball_all[index].copy(),
        )
        for index in range(len(time_all))
    )
    events = _read_jsonl(root / str(manifest.get("events", "events.jsonl")))
    commands = _read_jsonl(root / str(manifest.get("commands", "commands.jsonl")))
    if version == 1:
        manifest["robots"] = [
            _legacy_robot(robot) for robot in manifest.pop("seats", [])
        ]
        commands = tuple(_legacy_robot(command) for command in commands)
    return ReplayBundle(
        path=root,
        manifest=manifest,
        frames=frames,
        events=events,
        commands=commands,
    )


def _legacy_robot(row: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize the identifier that was used as the replay's lookup key."""

    canonical = dict(row)
    if "seat" in canonical:
        canonical["robot_id"] = canonical.pop("seat")
    if "player_number" in canonical:
        canonical["player_id"] = canonical.pop("player_number")
    return canonical


def _read_jsonl(path: Path) -> tuple[Mapping[str, Any], ...]:
    if not path.is_file():
        return ()
    items: list[Mapping[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            items.append(json.loads(line))
    return tuple(items)


def apply_frame(scene, frame: ReplayFrame, *, quat_wxyz: Sequence[float] | None = None) -> None:
    """Write a recorded frame into a live scene without simulating it."""

    import mujoco

    if frame.qpos.size != scene.model.nq:
        raise ReplayError(
            f"frame has {frame.qpos.size} qpos values, scene expects {scene.model.nq}"
        )
    scene.data.qpos[:] = frame.qpos
    scene.data.qvel[:] = 0.0
    if frame.ball is not None and scene.ball_position() is not None:
        body = scene.model.body("ball").id
        joint = int(scene.model.body("ball").jntadr[0])
        address = int(scene.model.jnt_qposadr[joint])
        scene.data.qpos[address : address + 7] = (
            frame.ball[0],
            frame.ball[1],
            frame.ball[2],
            1.0,
            0.0,
            0.0,
            0.0,
        )
        del body
    mujoco.mj_forward(scene.model, scene.data)


def summary(bundle: ReplayBundle) -> dict[str, Any]:
    """Small human-readable digest used by the demo script and tests."""

    return {
        "path": str(bundle.path),
        "frames": len(bundle.frames),
        "duration_s": round(bundle.duration_s, 3),
        "events": [event.get("kind") for event in bundle.events],
        "commands": len(bundle.commands),
        "robots": [robot.get("robot_id") for robot in bundle.manifest.get("robots", [])],
    }
