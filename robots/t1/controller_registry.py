from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Callable, Protocol

import numpy as np

from robocup_core.robot.motion import MotionMode


OBS_CLIP_LIMIT = 100.0
OBS_HISTORY_STEPS = 10
VISUAL_KICK_RMA_OBS_SIZE = 3
VISUAL_KICK_RMA_HISTORY_STEPS = 50
BALL_OBS_DELAY_STEP = 6
BALL_OBS_UPDATE_PERIOD = 2
VISUAL_KICK_BALL_POS_LIMIT = (-2.0, 10.0, -5.0, 5.0)
RUN_VX_LIMIT = (-1.5, 3.0)
RUN_VY_LIMIT = (-1.0, 1.0)
RUN_VTHETA_LIMIT = (-2.0, 2.0)
ACTION_TO_TARGET_INDEX = np.array(
    [0, 4, 1, 5, 9, 13, 2, 6, 10, 14, 3, 7, 11, 15, 17, 19, 21, 8, 12, 16, 18, 20, 22],
    dtype=np.intp,
)
WALK_JOINT_INDEX = np.array([2, 6, 10, 3, 7, 11, 17, 4, 8, 12, 18, 5, 9, 13, 19, 14, 20, 15, 21, 16, 22], dtype=np.intp)
WALK_ACTION_INDEX = np.array([1, 2, 3, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22], dtype=np.intp)
FULL_JOINT_INDEX = np.array([0, 2, 6, 10, 1, 3, 7, 11, 17, 4, 8, 12, 18, 5, 9, 13, 19, 14, 20, 15, 21, 16, 22], dtype=np.intp)


class ControllerRuntime(Protocol):
    command: object
    default_dof_pos: np.ndarray
    actions: np.ndarray
    ball_obs_buffer: np.ndarray
    heading_world: float
    team_side: str
    controller_observation_buffers: dict[MotionMode, np.ndarray]
    controller_history_buffers: dict[MotionMode, np.ndarray]
    controller_aux_history_buffers: dict[MotionMode, np.ndarray]


@dataclass(slots=True)
class ControllerObservationContext:
    base_yaw: float
    local_yaw: float
    base_pos: np.ndarray
    base_ang_vel: np.ndarray
    projected_gravity: np.ndarray
    dof_pos: np.ndarray
    dof_vel: np.ndarray
    relative_ball_pos: np.ndarray
    ball_visible: bool
    robot_theta_to_field: float
    goal_target_robot: np.ndarray
    heading_field: float


@dataclass(frozen=True, slots=True)
class ControllerSpec:
    mode: MotionMode
    policy_key: str
    obs_size: int
    build_fn: Callable[[np.ndarray, ControllerRuntime, ControllerObservationContext], None]
    apply_action_fn: Callable[[ControllerRuntime, np.ndarray], None]
    history_steps: int = OBS_HISTORY_STEPS
    aux_obs_size: int = 0
    aux_history_steps: int = 0
    aux_source_start: int = 0


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def wrap_to_pi(angle: float) -> float:
    return (angle + math.pi) % (2.0 * math.pi) - math.pi


def push_history(history: np.ndarray, obs: np.ndarray) -> None:
    width = obs.shape[0]
    history[:-width] = history[width:]
    history[-width:] = obs


def write_delayed_ball_observation(dst: np.ndarray, runtime: ControllerRuntime) -> None:
    delay_index = min(BALL_OBS_DELAY_STEP, int(runtime.ball_obs_buffer.shape[0]) - 1)
    dst[:] = runtime.ball_obs_buffer[delay_index]


def _build_walk_observation(buffer: np.ndarray, runtime: ControllerRuntime, ctx: ControllerObservationContext) -> None:
    buffer.fill(0.0)
    buffer[0:3] = ctx.base_ang_vel
    buffer[3:6] = ctx.projected_gravity
    buffer[6] = clamp(float(runtime.command.vx), *RUN_VX_LIMIT)
    buffer[7] = clamp(float(runtime.command.vy), *RUN_VY_LIMIT)
    buffer[8] = clamp(float(runtime.command.vtheta), *RUN_VTHETA_LIMIT)
    dof_delta = ctx.dof_pos - runtime.default_dof_pos
    buffer[9 : 9 + 21] = dof_delta[WALK_JOINT_INDEX]
    buffer[9 + 21 : 9 + 2 * 21] = ctx.dof_vel[WALK_JOINT_INDEX]
    buffer[9 + 2 * 21 : 9 + 3 * 21] = runtime.actions[WALK_ACTION_INDEX]
    buffer[-1] = 10.0*(np.linalg.norm(buffer[6:9]) > 0.1)


def _build_standup_observation(buffer: np.ndarray, runtime: ControllerRuntime, ctx: ControllerObservationContext) -> None:
    buffer.fill(0.0)
    buffer[0:3] = ctx.base_ang_vel
    buffer[3:6] = ctx.projected_gravity
    buffer[6:9] = 0.0
    dof_delta = ctx.dof_pos - runtime.default_dof_pos
    buffer[9 : 9 + 21] = dof_delta[WALK_JOINT_INDEX]
    buffer[9 + 21 : 9 + 2 * 21] = ctx.dof_vel[WALK_JOINT_INDEX]
    buffer[9 + 2 * 21 : 9 + 3 * 21] = runtime.actions[WALK_ACTION_INDEX]


def _build_dribble_observation(buffer: np.ndarray, runtime: ControllerRuntime, ctx: ControllerObservationContext) -> None:
    buffer.fill(0.0)
    buffer[0:3] = ctx.base_ang_vel
    buffer[3:6] = ctx.projected_gravity
    write_delayed_ball_observation(buffer[6:9], runtime)
    heading_delta = wrap_to_pi(ctx.heading_field - ctx.robot_theta_to_field)
    dribble_speed = max(0.0, float(getattr(runtime.command, "dribble_speed", 0.0)))
    buffer[9] = dribble_speed * math.cos(heading_delta)
    buffer[10] = dribble_speed * math.sin(heading_delta)
    dof_delta = ctx.dof_pos - runtime.default_dof_pos
    buffer[11 : 11 + 23] = dof_delta[FULL_JOINT_INDEX]
    buffer[11 + 23 : 11 + 2 * 23] = ctx.dof_vel[FULL_JOINT_INDEX]
    buffer[11 + 2 * 23 : 11 + 3 * 23] = runtime.actions


def _build_pass_observation(buffer: np.ndarray, runtime: ControllerRuntime, ctx: ControllerObservationContext) -> None:
    buffer.fill(0.0)
    buffer[0:3] = ctx.base_ang_vel
    buffer[3:6] = ctx.projected_gravity
    write_delayed_ball_observation(buffer[6:9], runtime)
    heading_delta = wrap_to_pi(ctx.heading_field - ctx.robot_theta_to_field)
    pass_speed = max(0.0, float(getattr(runtime.command, "pass_speed", 0.0)))
    buffer[9] = pass_speed * math.cos(heading_delta)
    buffer[10] = pass_speed * math.sin(heading_delta)
    dof_delta = ctx.dof_pos - runtime.default_dof_pos
    buffer[11 : 11 + 23] = dof_delta[FULL_JOINT_INDEX]
    buffer[11 + 23 : 11 + 2 * 23] = ctx.dof_vel[FULL_JOINT_INDEX]
    buffer[11 + 2 * 23 : 11 + 3 * 23] = runtime.actions


def _build_goal_observation(buffer: np.ndarray, runtime: ControllerRuntime, ctx: ControllerObservationContext) -> None:
    buffer.fill(0.0)
    buffer[0:3] = ctx.base_ang_vel
    buffer[3:6] = ctx.projected_gravity
    ball_x = float(ctx.relative_ball_pos[0])
    ball_y = float(ctx.relative_ball_pos[1])
    if (
        ctx.ball_visible
        and math.isfinite(ball_x)
        and math.isfinite(ball_y)
        and VISUAL_KICK_BALL_POS_LIMIT[0] < ball_x < VISUAL_KICK_BALL_POS_LIMIT[1]
        and VISUAL_KICK_BALL_POS_LIMIT[2] < ball_y < VISUAL_KICK_BALL_POS_LIMIT[3]
    ):
        buffer[6] = ball_x
        buffer[7] = ball_y
        buffer[8] = 1.0

    cmd = runtime.command
    if time.time() - float(getattr(cmd, "last_kick_hint_time", 0.0)) < 2.0:
        ball_x = float(getattr(cmd, "kick_ball_x_robot", ball_x))
        ball_y = float(getattr(cmd, "kick_ball_y_robot", ball_y))
    goal_x = float(ctx.goal_target_robot[0])
    goal_y = float(ctx.goal_target_robot[1])
    goal_dx = goal_x - ball_x
    goal_dy = goal_y - ball_y
    command_dir = math.atan2(goal_dy, goal_dx) if math.hypot(goal_dx, goal_dy) > 1.0e-6 else 0.0
    buffer[9] = math.cos(command_dir)
    buffer[10] = math.sin(command_dir)
    preferred_foot = int(getattr(cmd, "preferred_foot", 0))
    if preferred_foot == 2:
        buffer[11] = 0.0
        buffer[12] = 1.0
    else:
        buffer[11] = 1.0
        buffer[12] = 0.0
    dof_delta = ctx.dof_pos - runtime.default_dof_pos
    buffer[13 : 13 + 23] = dof_delta[FULL_JOINT_INDEX]
    buffer[13 + 23 : 13 + 2 * 23] = ctx.dof_vel[FULL_JOINT_INDEX]
    buffer[13 + 2 * 23 : 13 + 3 * 23] = runtime.actions


def _apply_walk_action(runtime: ControllerRuntime, policy_output: np.ndarray) -> None:
    runtime.actions[:] = 0.0
    runtime.actions[1:4] = policy_output[0:3]
    runtime.actions[5:] = policy_output[3:]
    np.clip(runtime.actions, -OBS_CLIP_LIMIT, OBS_CLIP_LIMIT, out=runtime.actions)


def _apply_full_action(runtime: ControllerRuntime, policy_output: np.ndarray) -> None:
    runtime.actions[:] = policy_output
    np.clip(runtime.actions, -OBS_CLIP_LIMIT, OBS_CLIP_LIMIT, out=runtime.actions)


CONTROLLER_SPECS: tuple[ControllerSpec, ...] = (
    ControllerSpec(MotionMode.WALK, "walk", 73, _build_walk_observation, _apply_walk_action),
    ControllerSpec(MotionMode.STAND_UP, "standup", 72, _build_standup_observation, _apply_walk_action),
    ControllerSpec(MotionMode.AMP_DRIBBLE, "dribble", 80, _build_dribble_observation, _apply_full_action),
    ControllerSpec(MotionMode.AMP_PASS, "pass", 80, _build_pass_observation, _apply_full_action),
    ControllerSpec(
        MotionMode.MIMIC_PASS,
        "mimicpass",
        82,
        _build_goal_observation,
        _apply_full_action,
        aux_obs_size=VISUAL_KICK_RMA_OBS_SIZE,
        aux_history_steps=VISUAL_KICK_RMA_HISTORY_STEPS,
        aux_source_start=6,
    ),
    ControllerSpec(
        MotionMode.VISION_KICK,
        "goal",
        82,
        _build_goal_observation,
        _apply_full_action,
        aux_obs_size=VISUAL_KICK_RMA_OBS_SIZE,
        aux_history_steps=VISUAL_KICK_RMA_HISTORY_STEPS,
        aux_source_start=6,
    ),
)


class ControllerRegistry:
    def __init__(self, specs: tuple[ControllerSpec, ...] = CONTROLLER_SPECS) -> None:
        self._specs = specs
        self._spec_by_mode = {spec.mode: spec for spec in specs}
        self._policy_key_by_mode = {spec.mode: spec.policy_key for spec in specs}

    def modes(self) -> tuple[MotionMode, ...]:
        return tuple(spec.mode for spec in self._specs)

    def policy_key(self, mode: MotionMode) -> str:
        return self._policy_key_by_mode[mode]

    def spec(self, mode: MotionMode) -> ControllerSpec:
        return self._spec_by_mode[mode]

    def allocate_observation_buffers(self) -> dict[MotionMode, np.ndarray]:
        return {spec.mode: np.zeros(spec.obs_size, dtype=np.float32) for spec in self._specs}

    def allocate_history_buffers(self) -> dict[MotionMode, np.ndarray]:
        return {spec.mode: np.zeros(spec.obs_size * spec.history_steps, dtype=np.float32) for spec in self._specs}

    def allocate_aux_history_buffers(self) -> dict[MotionMode, np.ndarray]:
        return {
            spec.mode: np.zeros(spec.aux_obs_size * spec.aux_history_steps, dtype=np.float32)
            for spec in self._specs
            if spec.aux_obs_size > 0 and spec.aux_history_steps > 0
        }

    def reset_buffers(self, runtime: ControllerRuntime) -> None:
        aux_histories = getattr(runtime, "controller_aux_history_buffers", {})
        for mode in self.modes():
            runtime.controller_observation_buffers[mode][:] = 0.0
            runtime.controller_history_buffers[mode][:] = 0.0
            aux_history = aux_histories.get(mode)
            if aux_history is not None:
                aux_history[:] = 0.0

    def build_observations(
        self,
        runtime: ControllerRuntime,
        ctx: ControllerObservationContext,
        *,
        tick_index: int,
        decimation: int,
    ) -> dict[MotionMode, np.ndarray]:
        policy_tick = tick_index // max(1, decimation)
        for spec in self._specs:
            spec.build_fn(runtime.controller_observation_buffers[spec.mode], runtime, ctx)
        runtime.ball_obs_buffer[1:, :] = runtime.ball_obs_buffer[:-1, :]
        if policy_tick % BALL_OBS_UPDATE_PERIOD == 0:
            runtime.ball_obs_buffer[0, 0:2] = float(ctx.ball_visible) * ctx.relative_ball_pos
            runtime.ball_obs_buffer[0, 2] = float(ctx.ball_visible)
        return runtime.controller_observation_buffers

    def push_histories(self, runtime: ControllerRuntime) -> None:
        aux_histories = getattr(runtime, "controller_aux_history_buffers", {})
        for spec in self._specs:
            obs = runtime.controller_observation_buffers[spec.mode]
            np.clip(obs, -OBS_CLIP_LIMIT, OBS_CLIP_LIMIT, out=obs)
            push_history(runtime.controller_history_buffers[spec.mode], obs)
            aux_history = aux_histories.get(spec.mode)
            if aux_history is not None:
                aux_obs = obs[spec.aux_source_start : spec.aux_source_start + spec.aux_obs_size]
                push_history(aux_history, aux_obs)

    def history(self, runtime: ControllerRuntime, mode: MotionMode) -> np.ndarray:
        return runtime.controller_history_buffers[mode]

    def aux_history(self, runtime: ControllerRuntime, mode: MotionMode) -> np.ndarray | None:
        return getattr(runtime, "controller_aux_history_buffers", {}).get(mode)

    def apply_policy_output(self, runtime: ControllerRuntime, mode: MotionMode, policy_output: np.ndarray) -> None:
        self._spec_by_mode[mode].apply_action_fn(runtime, policy_output)


DEFAULT_CONTROLLER_REGISTRY = ControllerRegistry()
