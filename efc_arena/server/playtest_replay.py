"""Start a fresh simulation in the physical state of a recorded frame."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import TYPE_CHECKING, Any

import mujoco
import numpy as np

from efc_arena.core.arena.replay import ReplayBundle, ReplayError, ReplayFrame, load_bundle

if TYPE_CHECKING:
    from .app import MatchHost

# The watch renderer publishes sim_time rounded to five decimals.
_WATCH_TIME_TOLERANCE = 0.0000051


def _recorded_scene(root: Path) -> dict | None:
    metadata = root / "scene.json"
    if metadata.is_file():
        scene = json.loads(metadata.read_text(encoding="utf-8"))
    else:
        # Keep accepting older Studio session folders and ordinary Arena bundles.
        metadata = root.parent / "session.json"
        if not metadata.is_file():
            return None
        session = json.loads(metadata.read_text(encoding="utf-8"))
        if not isinstance(session, dict) or session.get("matchDir") != str(root):
            return None
        scene = session.get("scene")
        if scene is None:
            return None
    if not isinstance(scene, dict):
        raise ReplayError("invalid recorded scene metadata")
    return scene


def _validate_source(app: MatchHost, bundle: ReplayBundle) -> None:
    manifest = bundle.manifest
    recorded = manifest.get("robots", [])
    expected = app.engine.robots
    if len(recorded) != len(expected) or any(
        row.get("robot_id") != robot.robot_id or row.get("team_id") != robot.team_id
        or ("player_id" in row and row["player_id"] != robot.player_id)
        for row, robot in zip(recorded, expected)
    ):
        raise ReplayError("recorded team roster or robot order does not match this match")
    if manifest.get("nq") != app.scene.model.nq or not manifest.get("ball_recorded"):
        raise ReplayError("recorded physics layout is incompatible with this match")
    expected_bodies = {robot_id: plant.asset.key for robot_id, plant in app.scene.plants.items()}
    scene = _recorded_scene(bundle.path)
    if scene is None:
        if len(set(expected_bodies.values())) > 1:
            raise ReplayError("recorded robot bodies are required for a mixed-body match")
    else:
        recorded_bodies = scene.get("robots", dict.fromkeys(expected_bodies, scene.get("robot")))
        if (recorded_bodies != expected_bodies
                or scene.get("pitch") != app.config.pitch
                or scene.get("field") != dict(app.config.field)):
            raise ReplayError("recorded robot model or pitch does not match this match")
        if "qpos_layout" in scene and scene["qpos_layout"] != app.scene.qpos_layout():
            raise ReplayError("recorded joint layout does not match this match")
        if "body_layout" in scene and scene["body_layout"] != app.scene.body_layout():
            raise ReplayError("recorded body layout does not match this match")


def _select_frame(bundle: ReplayBundle, seconds: float) -> ReplayFrame:
    frames = bundle.frames
    if not frames:
        raise ReplayError("recording does not contain any physics frames")
    if not math.isfinite(seconds) or seconds < 0:
        raise ReplayError("replay simulation time must be a finite number at or above zero")
    begin, end = frames[0].sim_time, frames[-1].sim_time
    if not math.isfinite(begin) or not math.isfinite(end):
        raise ReplayError("recording contains invalid simulation timestamps")
    # The recorder captures after physics steps. A request for time zero
    # can use the first control tick if no initial frame was captured.
    dt = float(bundle.manifest["dt_s"])
    earliest = 0.0 if begin <= dt + _WATCH_TIME_TOLERANCE else begin
    if not earliest - _WATCH_TIME_TOLERANCE <= seconds <= end + _WATCH_TIME_TOLERANCE:
        raise ReplayError(f"requested time is outside the recorded span ({begin:.3f}–{end:.3f} s)")
    return bundle.frame_at_time(seconds + _WATCH_TIME_TOLERANCE)


def _estimate_velocity(model: mujoco.MjModel, bundle: ReplayBundle, index: int) -> np.ndarray | None:
    if index == 0:
        return None
    old, frame = bundle.frames[index - 1 : index + 1]
    elapsed = frame.sim_time - old.sim_time
    nominal = float(bundle.manifest["dt_s"])
    if not math.isfinite(nominal) or nominal <= 0.0 or not 0.5 * nominal <= elapsed <= 1.5 * nominal:
        return None
    if any(
        event.get("kind") in {"generation", "referee"}
        and old.sim_time - _WATCH_TIME_TOLERANCE <= event["sim_time_s"] <= frame.sim_time + _WATCH_TIME_TOLERANCE
        for event in bundle.events
    ):
        return None
    old_pose = old.qpos.astype(np.float64)
    pose = frame.qpos.astype(np.float64)
    if not np.isfinite(old_pose).all():
        return None
    # Also avoid differentiating obvious teleports if an older recording
    # did not log its reset. Free joints are the robot and ball roots.
    for address in model.jnt_qposadr[model.jnt_type == mujoco.mjtJoint.mjJNT_FREE]:
        if np.linalg.norm(pose[address : address + 3] - old_pose[address : address + 3]) > 1.0:
            return None
    mujoco.mj_normalizeQuat(model, old_pose)
    mujoco.mj_normalizeQuat(model, pose)
    velocity = np.zeros(model.nv)
    mujoco.mj_differentiatePos(model, velocity, elapsed, old_pose, pose)
    return velocity if np.isfinite(velocity).all() else None


def restore_replay_scene(
    app: MatchHost, match_dir: str | Path, sim_time: float,
) -> dict[str, Any]:
    """Seed a freshly constructed MatchHost, before starting its loop.

    Recorded generalized positions include the full articulation, fall pose
    and ball pose. Velocity is estimated from the preceding uninterrupted
    control tick where possible. Match rules, controller memory, contacts
    and pose history start fresh; this is a scenario, not a saved game.
    """
    if app.runner.frame_count or app.scene.sim_time != 0.0:
        raise ReplayError("restore the replay before starting physics")
    root = Path(match_dir).expanduser().resolve()
    try:
        bundle = load_bundle(root)
        _validate_source(app, bundle)
        frame = _select_frame(bundle, sim_time)
        if not np.isfinite(frame.qpos).all():
            raise ReplayError("selected frame contains invalid physics positions")
        model, data = app.scene.model, app.scene.data
        pose = frame.qpos.astype(np.float64)
        mujoco.mj_normalizeQuat(model, pose)
        velocity = _estimate_velocity(model, bundle, frame.index)
    except ReplayError:
        raise
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ReplayError(f"invalid recording at {root}: {exc}") from exc
    data.qpos[:] = pose
    data.qvel[:] = velocity if velocity is not None else 0.0
    data.qacc_warmstart[:] = 0.0
    mujoco.mj_forward(model, data)
    # The MatchHost initial snapshot was captured from its default formation.
    app._publish_match()
    return {
        "matchDir": str(root),
        "requestedTime": sim_time,
        "simTime": frame.sim_time,
        "frameIndex": frame.index,
        "velocity": "estimated" if velocity is not None else "zero",
        "approximate": True,
    }
