"""Referee-only pre-physics samples. Never fed back into a seat observation."""

from __future__ import annotations

import base64
import gzip
import json
import math
from collections import deque
from io import BytesIO
from pathlib import Path
from threading import Lock

import numpy as np

from robocup_core.contracts import MatchPhase

from .game import camera_lens, pose_indices, rig_pose
from .team_plugins import read_decision_trace


def _encode(value) -> bytes:
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode()


def gait_command(frame):
    """The command actually stepped, not the pilot request or sticky outcome."""
    command, receipt = frame.executing, frame.step_receipt
    if command is None or receipt is None:
        return None
    gait = {"skill": command.skill, "seq": command.seq}
    metrics = receipt.metrics
    if command.skill in ("walk", "chase") and not receipt.reason.startswith("walk_rejected:"):
        gait.update({key: metrics[key] for key in ("vx", "vy", "vtheta") if key in metrics})
    elif command.skill in ("shoot", "shoot_stream", "dribble"):
        gait.update({key: metrics[key] for key in ("heading_world", "speed", "foot", "stop") if key in metrics})
    elif command.skill == "get_up":
        if "prone" in metrics:
            gait["prone"] = bool(metrics["prone"])
        if receipt.terminal:
            gait["result"] = receipt.reason
    if frame.observation.proprio.upright_cos < .55:
        gait["down"] = True
    if frame.recovery:
        gait["recovery"] = frame.recovery
    return gait


def _decision(source, obs, t):
    trace = read_decision_trace(source, obs)
    if trace is None:
        return None
    return {
        "t": round(t - (obs.sim_time - trace.sim_time), 6),
        "seq": trace.seq,
        "intent": trace.intent, "receiver": trace.receiver, "target": trace.target,
        "source": trace.ball_source, "memory": trace.memory,
        "age_s": round(obs.sim_time - trace.ball_observed_at, 6) if trace.ball_observed_at is not None else None,
        "estimate": trace.estimate, "forecast": trace.forecast,
        "candidates": [dict(candidate) for candidate in trace.candidates],
    }


class MatchAnalysis:
    """Store immutable JSON fragments, taking only a reference snapshot under lock."""

    def __init__(self, app):
        indices, ball = pose_indices(app.scene)
        self._order = np.r_[np.concatenate(list(indices.values())), ball]
        self._motion = bytearray()
        self._gaits = {}
        self._updates = []
        self._sources = ()
        self._generation = None
        self._header = _encode({
            "version": 1, "field": app.view_dimensions.to_payload(),
            "teams": app.config.teams, "numbers": app.player_numbers,
            "scene": {"seats": list(indices), "dt": app.dt_s,
                      "ball_radius": app._referee.field.ball_radius,
                      "lens": camera_lens(app.asset.profile.camera)},
        })
        # A change of pilot can force a full sample on any control tick.
        # The official duration is per half; retain both regular halves.
        halves = 2 if app.config.official_gc else 1
        self._frames = deque(maxlen=math.ceil(halves * app.config.duration_s / app.dt_s) + 2)
        self._lock = Lock()
        self._next = 0.0

    def clear(self):
        with self._lock:
            self._frames.clear()
        self._motion.clear()
        self._gaits.clear()
        self._updates.clear()
        self._sources = ()
        self._next = 0.0

    def capture(self, app):
        engine = app.engine
        if engine.phase not in (MatchPhase.PLAY, MatchPhase.FINISHED):
            return
        official = app.config.official_gc
        # The official clock restarts at halftime and can stop during live
        # physics. Use the same continuous time as the MuJoCo recording.
        # The regular runner advances its local clock before polling.
        t = round(app.scene.sim_time if official else
                  engine.clock_s - (0 if app.config.playtest else app.dt_s), 6)
        if self._next == math.inf:
            if not official or engine.phase is MatchPhase.FINISHED:
                return
            self._next = 0.0
        # Keep the original control cadence without serializing hundreds of
        # JSON numbers per tick. Each block ends exactly on its decision sample.
        if engine.generation != self._generation:
            self._motion.clear()
            self._gaits.clear()
            self._updates.clear()
            self._generation = engine.generation
        self._motion.extend(rig_pose(app.scene.data.qpos, self._order).astype("<f4").tobytes())
        gaits = {seat: gait_command(gateway.control_frame) for seat, gateway in app.gateways.items()}
        sources = tuple(gateway.control_frame.source for gateway in app.gateways.values())
        if engine.phase is MatchPhase.FINISHED:
            self._next = math.inf
        elif t < self._next and sources == self._sources:
            # Store only changes between full samples, in the same order as
            # motion. Even a one-tick hold or change of kicking foot survives.
            self._updates.append({s: g for s, g in gaits.items() if self._gaits.get(s) != g})
            self._gaits = gaits
            return
        else:
            self._next = (math.floor(t * 10) + 1) / 10

        players = {}
        for seat, gateway in app.gateways.items():
            frame = gateway.control_frame
            obs, source = frame.observation, frame.source
            players[seat] = {
                "pose": obs.proprio.world_pose.as_tuple(),
                "upright": obs.proprio.upright_cos >= 0.55,
                "can_act": obs.can_act,
                "vision": app.perception.ground_footprint(
                    seat, app.field_length / 2, app.field_width / 2,
                ),
                "visible": [player.robot_id for player in obs.players if player.visible],
                "sees_ball": obs.ball.visible,
                "skill": frame.executing.skill if frame.executing else None,
                "gait": gaits[seat],
                "pilot": source.identity.pilot_id if source else None,
                "decision": _decision(source, obs, t),
            }
        for seat in app.config.external_seats:
            plant = app.scene.plant(seat)
            proprio = plant.read_proprio()
            players[seat] = {
                "pose": proprio.world_pose.as_tuple(),
                "upright": proprio.upright_cos >= 0.55,
                "can_act": engine.can_act(seat),
                "vision": [],
                "visible": [],
                "sees_ball": None,
                "skill": None,
                "gait": None,
                "pilot": None,
                "decision": None,
            }
        sample = _encode({
            "t": t, "generation": engine.generation, "score": engine.score,
            "half": getattr(engine, "half", 1),
            "blue_defends": getattr(engine, "blue_defends", None),
            **({"clock_s": round(engine.clock_s, 6)} if official else {}),
            "ball": app.scene.ball_position()[:2], "players": players,
            "motion": base64.b64encode(self._motion).decode("ascii"),
            "gait_updates": self._updates,
        })
        self._gaits = gaits
        self._sources = sources
        self._updates.clear()
        self._motion.clear()
        with self._lock:
            self._frames.append(sample)

    def _write(self, stream):
        with self._lock:
            frames = tuple(self._frames)
        stream.write(self._header[:-1] + b',"frames":[')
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
        with gzip.open(directory / "analysis.json.gz", "wb", compresslevel=1) as stream:
            self._write(stream)
