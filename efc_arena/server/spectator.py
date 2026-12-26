"""Read-only whole-match snapshots, separate from robot-local Pilot observations."""

from __future__ import annotations

import json
from typing import Any

from efc_arena.integrations.observation_payloads import observation_payload, receipt_payload, referee_notices_payload


def capture_match(match) -> dict[str, Any]:
    """Read MuJoCo and the arena together on the match thread."""
    scene = match.scene
    engine = match.engine
    robots = {}
    gc_teams = dict(zip((1, 2), match.config.gc_team_numbers))
    for robot in engine.robots:
        robot_id = robot.robot_id
        plant = scene.plant(robot_id)
        pose = scene.robot_pose(robot_id)
        robots[robot_id] = {
            "robot_id": robot_id,
            "body_id": plant.asset.key,
            "team_id": gc_teams[robot.team_id],
            "player_id": robot.player_id,
            "x": round(pose.x, 4),
            "y": round(pose.y, 4),
            "yaw": round(pose.yaw, 4),
            "upright_cos": round(float(plant.read_proprio().upright_cos), 4),
            "can_act": engine.can_act(robot_id),
        }
    ball = scene.ball_position()
    return {
        "schema_version": 1,
        "sim_time_s": round(scene.sim_time, 4),
        "phase": engine.phase.value,
        "paused": engine.paused,
        "score": list(engine.score),
        "clock_s": round(engine.clock_s, 3),
        "generation": engine.generation,
        "half": getattr(engine, "half", 1),
        "halves": getattr(match.config, "halves", 1),
        "blue_defends": getattr(engine, "blue_defends", None),
        "set_play": engine.set_play,
        "set_play_team": engine.set_play_team,
        "restrict_set_play": engine.config.restrict_set_play and match.official_gc is None,
        "referee_notices": referee_notices_payload(engine.referee_notices),
        "penalties": dict(engine.penalties),
        "ball": None if ball is None else [round(value, 4) for value in ball],
        "robots": robots,
        "field": match.view_dimensions.to_payload(),
        "ball_radius": match._referee.field.ball_radius,
        "teams": dict(match.config.teams),
        "player_numbers": dict(match.player_numbers),
        "referee_calls": [call.to_payload() for call in match.referee_calls[-5:]],
        "events": list(match.match_events),
    }


def capture_inspection(match, state: dict[str, Any]) -> dict[str, Any]:
    """Private referee view, kept separate from public and player views."""
    robots = {}
    clock = match.debug_clock
    generation = state["generation"]
    for setup in match.robots:
        gateway = match.gateways.get(setup.robot_id)
        if gateway is None:
            row = robots[setup.robot_id] = {
                "profile": match.scene.plant(setup.robot_id).profile.key,
                "autopilot": "none",
                "pilot": None,
                "can_act": match.engine.can_act(setup.robot_id),
                "frame": None,
                "control_path": "external_motion",
            }
            if match.config.hardware_only or setup.robot_id in match.external_status:
                row["external_status"] = match.external_robot_status(setup.robot_id)
            if clock is not None:
                frame = clock.outcome(setup.robot_id).get("frame")
                if isinstance(frame, dict):
                    row["frame"] = {key: frame[key] for key in
                                    ("observation", "requested", "executing", "step_receipt", "receipt") if key in frame}
                signal = clock.decision_signal(setup.robot_id)
                if signal is not None:
                    row["decision_signal"] = signal
            continue
        frame = gateway.control_frame
        source = None if frame is None else frame.source
        pilot = None if source is None else source.identity
        # A restart may advance the generation after the robots have sampled.
        current = frame is not None and frame.observation.match.generation == generation
        robots[setup.robot_id] = {
            "profile": gateway.capabilities.profile_key,
            "autopilot": match.autopilot_kind(setup),
            "pilot": None if pilot is None else {
                **pilot.to_payload(),
                "source": "autopilot" if source is match.pilots[setup.robot_id] else "pilot",
            },
            "can_act": match.engine.can_act(setup.robot_id),
            "frame": frame if current else None,
        }
    return robots


def _command_payload(command):
    if command is None:
        return None
    try:
        # A rejected network command can contain a non-finite parameter. Do not
        # let that hide the request or break the rest of the referee snapshot.
        params = json.loads(json.dumps(dict(command.params), allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        params = None
    return {"skill": command.skill, "seq": command.seq, "params": params, "issuer": command.issuer}


def _frame_payload(frame):
    if frame is None or isinstance(frame, dict):
        return frame
    return {
        "observation": observation_payload(frame.observation),
        "requested": _command_payload(frame.requested),
        "executing": _command_payload(frame.executing),
        "step_receipt": receipt_payload(frame.step_receipt),
        "receipt": receipt_payload(frame.receipt),
    }


def inspection_payload(inspection):
    return {robot_id: {**info, "frame": _frame_payload(info["frame"])} for robot_id, info in inspection.items()}
