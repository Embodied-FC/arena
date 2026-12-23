"""T1 motion packs (walk / dribble / pass).

T1 runs a different control stack than T2: the released ``controller_registry``
specs plus TorchScript policies.  This module wraps that stack so T1 gets the
same pilot-facing skills, receipts and joint targets as T2.
"""

from __future__ import annotations

import numpy as np

from robocup_core.contracts import (
    JointTarget,
    SeatObservation,
    SkillCommand,
    SkillKind,
    SkillPhase,
    SkillParamError,
    SkillSpec,
)
from robocup_core.robot.context import SkillContext
from robocup_core.robot.skills.base import ReceiptTracker, float_param

POLICY_FILES = {"walk": "walk.pt", "dribble": "dribble.pt", "pass": "pass.pt"}

# Controller-registry mode name -> MotionMode enum member.
MODE_NAMES = {"walk": "WALK", "amp_dribble": "AMP_DRIBBLE", "amp_pass": "AMP_PASS"}


class T1MotionRuntime:
    """Adapt the released motion controllers to the skill interface."""

    def __init__(self, profile, policy_dir, device: str = "cpu") -> None:
        import torch

        from ..controller_registry import BALL_OBS_DELAY_STEP, ControllerRegistry
        from robocup_core.robot.motion import MotionCommand
        from robocup_core.robot.policy_runtime import load_policy_module

        self.profile = profile
        self.registry = ControllerRegistry()
        self.device = torch.device(device)
        self.command = MotionCommand()
        self.policies = {}
        for name, filename in POLICY_FILES.items():
            path = policy_dir / filename
            if path.is_file():
                self.policies[name] = load_policy_module(path, self.device)
        if not self.policies:
            raise FileNotFoundError(f"no T1 policies found under {policy_dir}")

        self.default_dof_pos = np.asarray(profile.default_joint_positions, dtype=np.float64)
        self.actions = np.zeros(profile.dof_count, dtype=np.float64)
        self.ball_obs_buffer = np.zeros((BALL_OBS_DELAY_STEP + 1, 3), dtype=np.float64)
        self.heading_world = 0.0
        self.team_side = "left"
        self.controller_observation_buffers = self.registry.allocate_observation_buffers()
        self.controller_history_buffers = self.registry.allocate_history_buffers()
        self.controller_aux_history_buffers = self.registry.allocate_aux_history_buffers()
        self.tick = 0

    def reset(self) -> None:
        self.registry.reset_buffers(self)
        self.actions[:] = 0.0
        self.ball_obs_buffer[:] = 0.0
        self.tick = 0

    def step(
        self,
        mode,
        proprio,
        *,
        ball_robot: np.ndarray,
        ball_visible: bool,
        heading_world: float,
    ) -> np.ndarray:
        from ..controller_registry import ACTION_TO_TARGET_INDEX, ControllerObservationContext
        from robocup_core.robot.policy_runtime import run_policy

        policy = self.policies.get(_MODE_KEY.get(getattr(mode, "name", str(mode))))
        if policy is None:
            raise RuntimeError(f"T1 policy for {mode} is not loaded")
        pose = proprio.world_pose
        context = ControllerObservationContext(
            base_yaw=float(proprio.base_yaw),
            local_yaw=float(proprio.base_yaw),
            base_pos=np.asarray(
                (0.0 if pose is None else pose.x, 0.0 if pose is None else pose.y), dtype=np.float64
            ),
            base_ang_vel=np.asarray(proprio.base_ang_vel, dtype=np.float64),
            projected_gravity=np.asarray(proprio.projected_gravity, dtype=np.float64),
            dof_pos=np.asarray(proprio.dof_pos, dtype=np.float64),
            dof_vel=np.asarray(proprio.dof_vel, dtype=np.float64),
            relative_ball_pos=np.asarray(ball_robot, dtype=np.float64),
            ball_visible=bool(ball_visible),
            robot_theta_to_field=float(proprio.base_yaw),
            goal_target_robot=np.zeros(2, dtype=np.float64),
            heading_field=float(heading_world),
        )
        self.registry.build_observations(self, context, tick_index=self.tick, decimation=1)
        self.registry.push_histories(self)
        self.tick += 1
        action = run_policy(
            policy,
            self.registry.history(self, mode),
            self.device,
            self.registry.aux_history(self, mode),
        )
        self.registry.apply_policy_output(self, mode, action)
        return self.default_dof_pos + 0.25 * self.actions[ACTION_TO_TARGET_INDEX]


_MODE_KEY = {"WALK": "walk", "AMP_DRIBBLE": "dribble", "AMP_PASS": "pass"}


def t1_motion_runtime(context: SkillContext) -> T1MotionRuntime:
    def build() -> T1MotionRuntime:
        return T1MotionRuntime(context.asset.profile, context.asset.policy_dir, context.device)

    return context.resource("t1_motion_runtime", build)


class _T1SkillPack:
    mode_name = "walk"
    spec: SkillSpec

    def __init__(self, context: SkillContext) -> None:
        self.context = context
        self.asset = context.asset
        self.profile = context.asset.profile
        self._tracker = ReceiptTracker(self.spec.name)
        self._runtime: T1MotionRuntime | None = None

    @property
    def runtime(self) -> T1MotionRuntime:
        if self._runtime is None:
            self._runtime = t1_motion_runtime(self.context)
        return self._runtime

    def reset(self) -> None:
        self._tracker.reset()
        if self._runtime is not None:
            self._runtime.reset()

    def can_enter(self, observation: SeatObservation, command: SkillCommand) -> tuple[bool, str]:
        if not self.spec.supports(self.context.backend):
            return False, f"backend_unsupported:{self.context.backend.value}"
        if observation.proprio.dof_count != self.profile.dof_count:
            return False, "dof_mismatch"
        try:
            self._parse(command, observation)
        except SkillParamError as exc:
            return False, f"invalid_params:{exc}"
        return True, ""

    def _parse(self, command: SkillCommand, observation: SeatObservation) -> tuple:
        raise NotImplementedError

    def on_enter(self, observation: SeatObservation, command: SkillCommand) -> None:
        self._tracker.emit(
            command.seq,
            SkillPhase.RUNNING,
            reason=self.spec.name,
            sim_time=observation.sim_time,
            metrics={"upright_cos": observation.proprio.upright_cos},
        )

    def step(self, observation: SeatObservation, command: SkillCommand) -> JointTarget:
        from robocup_core.robot.motion import MotionMode

        mode = getattr(MotionMode, MODE_NAMES[self.mode_name])
        target = self.runtime.step(
            mode,
            observation.proprio,
            ball_robot=observation.ball.position_array,
            ball_visible=observation.ball.visible,
            heading_world=self._heading_for_mode(observation),
        )
        self._tracker.emit(
            command.seq,
            SkillPhase.RUNNING,
            reason=self.spec.name,
            sim_time=observation.sim_time,
            metrics={"upright_cos": observation.proprio.upright_cos},
        )
        return JointTarget(
            q_des=np.asarray(target, dtype=np.float64),
            kp=self.profile.kp,
            kd=self.profile.kd,
        )

    def _heading_for_mode(self, observation: SeatObservation) -> float:
        return float(observation.proprio.base_yaw)

    def status(self):
        return self._tracker.status()

    def on_exit(self, reason: str) -> None:
        current = self._tracker.status()
        if not current.phase.terminal:
            self._tracker.emit(
                current.seq, SkillPhase.PREEMPTED, reason=reason, sim_time=current.sim_time
            )


class T1WalkSkillPack(_T1SkillPack):
    mode_name = "walk"
    spec = SkillSpec(
        name="walk",
        kind=SkillKind.STREAMING,
        rate_hz=50.0,
        priority=20,
        required_sensors=("proprio", "imu"),
        params={"vx": "m/s", "vy": "m/s", "vtheta": "rad/s"},
        watchdog_s=1.0,
    )

    def __init__(self, context: SkillContext) -> None:
        super().__init__(context)
        self._command = (0.0, 0.0, 0.0)

    def _parse(self, command: SkillCommand, observation: SeatObservation) -> tuple:
        limits = self.asset.velocity_limits
        vx_low, vx_high = limits.get("vx", (-1.5, 3.0))
        vy_low, vy_high = limits.get("vy", (-1.0, 1.0))
        wt_low, wt_high = limits.get("vtheta", (-2.0, 2.0))
        return (
            float_param(command, "vx", default=0.0, low=vx_low, high=vx_high),
            float_param(command, "vy", default=0.0, low=vy_low, high=vy_high),
            float_param(command, "vtheta", default=0.0, low=wt_low, high=wt_high),
        )

    def _apply_command(self, observation: SeatObservation) -> None:
        cmd = self.runtime.command
        cmd.vx, cmd.vy, cmd.vtheta = self._command
        cmd.last_move_cmd_time = float(observation.sim_time)

    def on_enter(self, observation: SeatObservation, command: SkillCommand) -> None:
        self._command = self._parse(command, observation)
        self._apply_command(observation)
        super().on_enter(observation, command)

    def step(self, observation: SeatObservation, command: SkillCommand) -> JointTarget:
        self._command = self._parse(command, observation)
        self._apply_command(observation)
        return super().step(observation, command)


class T1DribbleSkillPack(_T1SkillPack):
    mode_name = "amp_dribble"
    spec = SkillSpec(
        name="dribble",
        kind=SkillKind.STREAMING,
        rate_hz=50.0,
        priority=30,
        required_sensors=("proprio", "imu", "ball"),
        params={"heading_world": "dribble direction, rad", "speed": "m/s"},
        watchdog_s=1.0,
    )

    def __init__(self, context: SkillContext) -> None:
        super().__init__(context)
        self._heading = 0.0
        self._speed = 0.5

    def _parse(self, command: SkillCommand, observation: SeatObservation) -> tuple:
        heading = float_param(
            command, "heading_world", default=float(observation.proprio.base_yaw)
        )
        return heading, float_param(command, "speed", default=0.5, low=0.0, high=2.0)

    def on_enter(self, observation: SeatObservation, command: SkillCommand) -> None:
        self._heading, self._speed = self._parse(command, observation)
        self.runtime.command.dribble_speed = self._speed
        super().on_enter(observation, command)

    def step(self, observation: SeatObservation, command: SkillCommand) -> JointTarget:
        self._heading, self._speed = self._parse(command, observation)
        self.runtime.command.dribble_speed = self._speed
        return super().step(observation, command)

    def _heading_for_mode(self, observation: SeatObservation) -> float:
        return self._heading


class T1PassSkillPack(_T1SkillPack):
    mode_name = "amp_pass"
    spec = SkillSpec(
        name="pass",
        kind=SkillKind.TASK,
        rate_hz=50.0,
        priority=50,
        required_sensors=("proprio", "imu", "ball"),
        params={"heading_world": "pass direction, rad", "speed": "m/s", "duration_s": "budget"},
    )

    def __init__(self, context: SkillContext) -> None:
        super().__init__(context)
        self._heading = 0.0
        self._speed = 1.0
        self._duration = 1.0
        self._started_at: float | None = None

    def _parse(self, command: SkillCommand, observation: SeatObservation) -> tuple:
        heading = float_param(
            command, "heading_world", default=float(observation.proprio.base_yaw)
        )
        speed = float_param(command, "speed", default=1.0, low=0.0, high=4.0)
        duration = float_param(command, "duration_s", default=1.0, low=0.2, high=3.0)
        return heading, speed, duration

    def on_enter(self, observation: SeatObservation, command: SkillCommand) -> None:
        self._heading, self._speed, self._duration = self._parse(command, observation)
        self._started_at = observation.sim_time
        self.runtime.command.pass_speed = self._speed
        super().on_enter(observation, command)

    def step(self, observation: SeatObservation, command: SkillCommand) -> JointTarget:
        self.runtime.command.pass_speed = self._speed
        target = super().step(observation, command)
        started = self._started_at if self._started_at is not None else observation.sim_time
        if observation.sim_time - started >= self._duration:
            self._tracker.emit(
                command.seq,
                SkillPhase.SUCCEEDED,
                reason="duration_elapsed",
                sim_time=observation.sim_time,
            )
        return target

    def _heading_for_mode(self, observation: SeatObservation) -> float:
        return self._heading
