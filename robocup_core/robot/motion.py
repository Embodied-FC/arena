from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class MotionMode(Enum):
    WALK = "walk"
    STAND_UP = "stand_up"
    AMP_DRIBBLE = "amp_dribble"
    AMP_PASS = "amp_pass"
    MIMIC_PASS = "mimic_pass"
    VISION_KICK = "vision_kick"
    SHOOT = "shoot"
    DAMPING = "damping"


@dataclass
class MotionCommand:
    mode: MotionMode = MotionMode.WALK
    desired_mode: MotionMode = MotionMode.WALK
    mode_seq: int = 0
    vx: float = 0.0
    vy: float = 0.0
    vtheta: float = 0.0
    head_yaw: float = 0.0
    head_pitch: float = 0.45
    heading_world: float = 0.0
    dribble_hint_heading_world: float = 0.0
    pass_hint_heading_world: float = 0.0
    shoot_heading_robot: float = 0.0
    shoot_direction_frame: str = "world"
    kick_ball_x_robot: float = 0.0
    kick_ball_y_robot: float = 0.0
    kick_goal_x_robot: float = 0.0
    kick_goal_y_robot: float = 0.0
    kick_robot_theta_to_field: float = 0.0
    preferred_foot: int = 0
    dribble_speed: float = 0.0
    pass_speed: float = 0.0
    kick_hint_seq: int = 0
    last_kick_hint_time: float = 0.0
    last_mode_cmd_time: float = 0.0
    last_move_cmd_time: float = 0.0
