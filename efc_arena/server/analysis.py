"""Referee-only match facts and sampled robot observations."""

from __future__ import annotations

import base64
import gzip
import json
import math
from collections import deque
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock

import numpy as np

from efc_arena.core.contracts import MatchPhase
from efc_arena.core.contracts.rotation import quat_wxyz_to_matrix, yaw_from_quat
from efc_arena.core.hardware.team_pose import team_field_pose

from .rig import browser_rigs, rig_pose
from .telemetry import RECORD_BYTES_PER_ROBOT


def _encode(value) -> bytes:
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode()


_GEOMETRIC_FIELDS = (
    "width", "height", "k", "max_range_m", "camera_pos_footprint", "camera_quat_footprint",
    "self_pose", "lines_robot", "lines_uv", "corners_robot",
)
_DETECTION_FIELDS = ("label", "confidence", "uv", "box", "position_robot", "position_cam")


def _world_vision(team_id, detection, *, blue_defends):
    x, y, yaw = team_field_pose(*detection["self_pose"], team_id=team_id, blue_defends=blue_defends)
    c, s = math.cos(yaw), math.sin(yaw)
    corners = iter(detection["corners_robot"])
    return [(x + c * u - s * v, y + s * u + c * v) for u, v in zip(corners, corners)]


def observation_facts(team_id: int, generation: int, message: dict, *, blue_defends: str = "left") -> dict:
    """Project the standard geometry frame, excluding transport fields and object associations."""
    observation = {
        "generation": generation,
        "sensor_generation": message["generation"],
        "sim_time": message["sim_time_ns"] / 1e9,
        **{key: message[key] for key in _GEOMETRIC_FIELDS},
        "objects": [{key: obj[key] for key in _DETECTION_FIELDS} for obj in message["objects"]],
    }
    if "blue_defends" in message:
        observation["blue_defends"] = message["blue_defends"]
    vision = _world_vision(team_id, observation, blue_defends=message.get("blue_defends", blue_defends))
    return {"observation": observation, **({"vision": vision} if vision else {})}


class MatchAnalysis:
    """Store immutable JSON fragments, taking only a reference snapshot under lock."""

    def __init__(self, app):
        self.rigs = browser_rigs(app.scene)
        indices = self.rigs.indices
        self._order = np.r_[np.concatenate(list(indices.values())), self.rigs.ball]
        self._exposures = {}
        self._motion = bytearray()
        self._sources = ()
        self._generation = None
        self._plugin = app.config.analysis_plugin
        self._header = _encode({
            "version": 1, "field": app.view_dimensions.to_payload(),
            "teams": app.config.teams, "numbers": dict(app.player_numbers),
            "scene": {"robot_ids": list(indices), "dt": app.dt_s,
                      "ball_radius": app._referee.field.ball_radius,
                      **self.rigs.description},
        })
        # A change of pilot can force a full sample on any control tick.
        # The official duration is per half; retain both regular halves.
        halves = app.config.halves
        self._frames = deque(maxlen=math.ceil(halves * app.config.duration_s / app.dt_s) + 2)
        self._lock = Lock()
        self._next = 0.0
        self._last_t: float | None = None
        self._telemetry_bytes: dict[str, int] = {}
        self._observation_bytes: dict[str, int] = {}

    def clear(self):
        with self._lock:
            self._frames.clear()
            self._exposures.clear()
        self._motion.clear()
        self._sources = ()
        self._next = 0.0
        self._last_t = None
        self._telemetry_bytes.clear()
        self._observation_bytes.clear()

    def record_exposure(self, robot_id, team_id, qpos, detection, visible_ids, *, blue_defends="left"):
        """Capture referee-only geometry while the standard detector's scene is still available."""
        vision = _world_vision(team_id, detection, blue_defends=blue_defends)
        poses = [rig_pose(qpos, self.rigs.indices[id_]) for id_ in (robot_id, *visible_ids)]
        if any(item["label"] == "Ball" for item in detection["objects"]):
            poses.append(qpos[self.rigs.ball])
        self._exposures[robot_id] = {
            "vision": vision,
            "visible": tuple(visible_ids),
            "exposure": {
                "sim_time": detection["sim_time_ns"] / 1e9,
                "motion": base64.b64encode(np.concatenate(poses).astype("<f4").tobytes()).decode("ascii"),
            },
        }

    def _terminal_player_state(self, qpos, engine, robot_id):
        # mj_step integrates qpos after computing the derived body poses.
        x, y, _, *orientation = qpos[self.rigs.indices[robot_id][:7]]
        return {
            "pose": (float(x), float(y), yaw_from_quat(orientation)),
            "upright": bool(quat_wxyz_to_matrix(orientation)[2, 2] >= .55),
            "can_act": engine.can_act(robot_id),
        }

    def capture(self, app):
        engine = app.engine
        if engine.phase not in (MatchPhase.PLAY, MatchPhase.FINISHED):
            return
        terminal = engine.phase is MatchPhase.FINISHED
        sim_time = app.scene.sim_time
        qpos = app.scene.data.qpos
        # Simulation time is continuous across the switched ends. Half time
        # is a separate field and resets at the next opening whistle.
        t = round(sim_time, 6)
        if self._next == math.inf:
            if terminal or (self._last_t is not None and t <= self._last_t):
                return
            self._next = 0.0
        if self._last_t == t:
            return
        # Keep the original control cadence without serializing hundreds of
        # JSON numbers per tick. Each block ends exactly on its full sample.
        if engine.generation != self._generation:
            self._motion.clear()
            self._generation = engine.generation
        self._motion.extend(rig_pose(qpos, self._order).astype("<f4").tobytes())
        sources = tuple(gateway.control_frame.source for gateway in app.gateways.values())
        if terminal:
            self._next = math.inf
        elif t < self._next and sources == self._sources:
            return
        else:
            self._next = (math.floor(t * 10) + 1) / 10

        players = {}
        for robot_id, gateway in app.gateways.items():
            frame = gateway.control_frame
            obs = frame.observation
            exposure = self._exposures.get(robot_id)
            if exposure is None:
                sight = {
                    "vision": app.perception.ground_footprint(robot_id, app.field_length / 2, app.field_width / 2),
                    "visible": [player.robot_id for player in obs.players if player.visible],
                }
            else:
                sight = exposure
            if terminal:
                state = self._terminal_player_state(qpos, engine, robot_id)
            else:
                # Global positions describe this control frame. Sight is held
                # from the last sensor exposure, with its own positions.
                if exposure is None:
                    pose = (obs.proprio.world_pose or app.scene.robot_pose(robot_id)).as_tuple()
                else:
                    x, y, _, *orientation = qpos[self.rigs.indices[robot_id][:7]]
                    pose = (float(x), float(y), yaw_from_quat(orientation))
                state = {"pose": pose, "upright": obs.proprio.upright_cos >= .55, "can_act": obs.can_act}
            players[robot_id] = {
                **state,
                **sight,
                "sees_ball": obs.ball.visible,
            }
        for robot_id in app.config.external_robots:
            if terminal:
                state = self._terminal_player_state(qpos, engine, robot_id)
            else:
                proprio = app.scene.plant(robot_id).read_proprio()
                state = {
                    "pose": proprio.world_pose.as_tuple(),
                    "upright": proprio.upright_cos >= .55,
                    "can_act": engine.can_act(robot_id),
                }
            player = players[robot_id] = {
                **state,
                "vision": [],
                "visible": [],
            }
            used = self._observation_bytes.get(robot_id, 0)
            if used < RECORD_BYTES_PER_ROBOT and (fact := app.hardware_observation(robot_id)) is not None:
                size = len(_encode(fact))
                if used + size <= RECORD_BYTES_PER_ROBOT:
                    player.update(fact)
                    self._observation_bytes[robot_id] = used + size
        if app.debug_telemetry is not None:
            for robot_id, player in players.items():
                sample = app.debug_telemetry.sample(
                    robot_id, engine.generation, app.scene.sim_time, app._telemetry_binding(robot_id, recorded=True),
                )
                used = self._telemetry_bytes.get(robot_id, 0)
                if sample is not None and used + sample.size <= RECORD_BYTES_PER_ROBOT:
                    player["telemetry"] = sample.telemetry
                    player["telemetry_sim_time"] = sample.sim_time
                    self._telemetry_bytes[robot_id] = used + sample.size
        half = getattr(engine, "half", 1)
        sample = _encode({
            "t": t, "sim_time_s": round(sim_time, 6), "generation": engine.generation, "score": engine.score,
            "half": half,
            "blue_defends": getattr(engine, "blue_defends", None),
            "clock_s": round(engine.clock_s, 6),
            "ball_touches": app._ball_touches.recent(sim_time, half),
            "ball": (qpos[self.rigs.ball][:2].tolist()
                     if terminal or self._exposures else app.scene.ball_position()[:2]),
            "players": players,
            "motion": base64.b64encode(self._motion).decode("ascii"),
        })
        self._sources = sources
        self._last_t = t
        self._motion.clear()
        with self._lock:
            self._frames.append(sample)

    def _write(self, stream, *, embed_rigs=False):
        with self._lock:
            frames = tuple(self._frames)
        stream.write(self._header[:-1])
        if self._plugin is not None:
            stream.write(b',"analysis_plugin":' + self._plugin.payload)
        if embed_rigs:
            if assets := self.rigs.archive_assets("full"):
                stream.write(b',"rig_assets":' + _encode(assets))
            if textures := self.rigs.archive_textures():
                stream.write(b',"rig_textures":' + _encode(textures))
        stream.write(b',"frames":[')
        for index, frame in enumerate(frames):
            if index:
                stream.write(b",")
            stream.write(frame)
        stream.write(b"]}")

    def response(self, compressed: bool) -> bytes:
        output = BytesIO()
        if compressed:
            with gzip.GzipFile(fileobj=output, mode="wb", compresslevel=1) as stream:
                self._write(stream)
        else:
            self._write(output)
        return output.getvalue()

    def save(self, directory: Path):
        with NamedTemporaryFile(dir=directory, prefix=".analysis-", delete=False) as staging:
            staged = Path(staging.name)
            try:
                with gzip.GzipFile(filename="", fileobj=staging, mode="wb", compresslevel=1) as stream:
                    self._write(stream, embed_rigs=True)
                staging.close()
                staged.replace(directory / "analysis.json.gz")
            finally:
                staged.unlink(missing_ok=True)
