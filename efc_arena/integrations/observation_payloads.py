"""JSON encoders shared by robot observations and referee inspection."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from efc_arena.core.contracts.observation import PublicMatchState, RefereeNotice, RobotObservation
from efc_arena.core.contracts.skills import SkillReceipt


def referee_notices_payload(notices: tuple[RefereeNotice, ...]) -> list[dict[str, Any]]:
    return [asdict(notice) for notice in notices]


def match_status_payload(match: PublicMatchState) -> dict[str, Any]:
    return {
        "phase": match.phase.value,
        "score": [int(match.score[0]), int(match.score[1])],
        "can_act": bool(match.can_act),
        "generation": match.generation,
        "set_play": match.set_play,
        "set_play_team": match.set_play_team,
        "paused": match.paused,
        "penalty": match.penalty,
        "referee_notices": referee_notices_payload(match.referee_notices),
    }


def observation_payload(observation: RobotObservation) -> dict[str, Any]:
    proprio = observation.proprio
    pose = proprio.world_pose
    return {
        "api_version": observation.api_version,
        "robot_id": observation.robot_id,
        "sim_time_s": float(observation.sim_time),
        "generation": int(observation.match.generation),
        "match": {
            **match_status_payload(observation.match),
            "clock_s": float(observation.match.clock_s),
        },
        "self": {
            "x": None if pose is None else float(pose.x),
            "y": None if pose is None else float(pose.y),
            "yaw": None if pose is None else float(pose.yaw),
            "head_yaw": float(proprio.head_yaw),
            "head_pitch": float(proprio.head_pitch),
            "upright_cos": float(proprio.upright_cos),
            "fallen": bool(proprio.upright_cos < 0.55),
        },
        "ball": {
            "visible": bool(observation.ball.visible),
            "x": None if observation.ball.position_robot is None else float(observation.ball.position_robot[0]),
            "y": None if observation.ball.position_robot is None else float(observation.ball.position_robot[1]),
            "age_s": float(observation.ball.age_s),
            "source": observation.ball.source.value,
        },
        "players": [
            {
                "robot_id": player.robot_id,
                "team_id": int(player.team_id),
                "x": float(player.position[0]),
                "y": float(player.position[1]),
                "yaw": float(player.yaw),
                "visible": bool(player.visible),
            }
            for player in observation.players
        ],
        "team_radio": [dict(entry) for entry in observation.team_radio],
        "head_target": None if observation.head_target is None else list(observation.head_target),
    }


def receipt_payload(receipt: SkillReceipt | None) -> dict[str, Any] | None:
    return None if receipt is None else receipt.to_payload()
