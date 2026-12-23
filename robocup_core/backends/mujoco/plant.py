"""MuJoCo embodiment backend.

This is the simulator side of the ``RobotPlant`` contract: it owns the physics
model, reads proprioception from the model's own IMU sensors, and turns a
generic :class:`JointTarget` into actuator torques with the robot asset's PD
gains.  It deliberately does not know about matches, referees or rendering.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Callable, Sequence

import mujoco
import numpy as np

from ...contracts import (
    ActuatorCommand,
    BackendKind,
    HighLevelPassthrough,
    JointTarget,
    ProprioState,
    WorldPose,
)
from ...robot.assets.registry import RobotAsset
from ...contracts.rotation import quat_wxyz_to_matrix, yaw_from_quat


SENSOR_NAMES = ("position", "orientation", "linear-velocity", "angular-velocity")
DEFAULT_EFFORT_CLIPS: tuple[str, ...] = ("default",)


class MujocoPlant:
    """A single articulated robot inside a MuJoCo model."""

    def __init__(
        self,
        asset: RobotAsset,
        *,
        robot_id: str = "blue_1",
        timestep: float | None = None,
        model_path: Path | None = None,
        effort_clip_hooks: dict[str, Callable[[np.ndarray, np.ndarray], np.ndarray]] | None = None,
        model: mujoco.MjModel | None = None,
        data: mujoco.MjData | None = None,
        prefix: str = "",
    ) -> None:
        self.asset = asset
        self.profile = asset.profile
        self._robot_id = robot_id
        self._prefix = prefix
        if model is None:
            xml_path = Path(model_path) if model_path is not None else asset.model_path
            self.model = mujoco.MjModel.from_xml_path(str(xml_path))
            self.model.opt.timestep = float(timestep or self.profile.physics_timestep)
            self.data = mujoco.MjData(self.model)
        else:
            self.model = model
            self.data = data if data is not None else mujoco.MjData(model)
        self.binding = self.profile.bind_model(self.model, prefix)

        self._sensor_ids = {
            name: int(self.model.sensor(f"{prefix}{name}").id) for name in SENSOR_NAMES
        }
        self._actuator_ids = np.asarray(self.binding.actuator_ids, dtype=np.int64)
        self._qpos_adr = np.asarray(self.binding.qpos_addresses, dtype=np.int64)
        self._qvel_adr = np.asarray(self.binding.qvel_addresses, dtype=np.int64)
        # A closed chain includes unactuated hinges/rods that must not retain a
        # previous fall when only this seat is reset in a shared match.
        tree = self.model.body_rootid == self.binding.root_body_id
        self._tree_dofs = np.flatnonzero(tree[self.model.dof_bodyid])
        self._tree_qpos = np.flatnonzero(np.repeat(
            tree[self.model.jnt_bodyid], np.diff(np.append(self.model.jnt_qposadr, self.model.nq))
        ))
        self._head_qpos = None if self.profile.head_joints is None else [
            self._qpos_adr[self.profile.actuator_names.index(name)] for name in self.profile.head_joints
        ]
        limited = self.model.actuator_ctrllimited[self._actuator_ids].astype(bool)
        ctrl_range = self.model.actuator_ctrlrange[self._actuator_ids]
        self._ctrl_low = np.where(limited, ctrl_range[:, 0], -np.inf)
        self._ctrl_high = np.where(limited, ctrl_range[:, 1], np.inf)

        self._default_joints = np.asarray(self.profile.default_joint_positions, dtype=np.float64)
        self._default_kp = np.asarray(self.profile.kp, dtype=np.float64)
        self._default_kd = np.asarray(self.profile.kd, dtype=np.float64)
        self._target = self._default_joints.copy()
        self._kp = self._default_kp.copy()
        self._kd = self._default_kd.copy()
        self._tau_ff = np.zeros(self.profile.dof_count, dtype=np.float64)
        self._clip_mode = "default"
        self._hooks = dict(asset.effort_clip_hooks if effort_clip_hooks is None else effort_clip_hooks)
        self._motor_effort_limit: Callable[[np.ndarray, np.ndarray], np.ndarray] | None = None
        self.supported_effort_clips: tuple[str, ...] = tuple(
            sorted({"default", *self._hooks})
        )
        self.steps = 0
        self.reset_count = 0
        self._control_revision = 0
        self.reset()

    # -- identity --------------------------------------------------------
    @property
    def robot_id(self) -> str:
        return self._robot_id

    @property
    def dof_count(self) -> int:
        return self.profile.dof_count

    @property
    def backend_kind(self) -> BackendKind:
        return BackendKind.MUJOCO

    @property
    def sim_time(self) -> float:
        return float(self.data.time)

    # -- lifecycle -------------------------------------------------------
    def reset(
        self,
        pose: WorldPose | None = None,
        *,
        height: float | None = None,
        joint_qpos: Sequence[float] | None = None,
    ) -> None:
        body_pose = pose or WorldPose(0.0, 0.0, 0.0)
        base_height = float(self.profile.reset_base_height if height is None else height)
        joints = self._default_joints if joint_qpos is None else np.asarray(joint_qpos, dtype=np.float64)
        if joints.shape != (self.profile.dof_count,):
            raise ValueError(
                f"{self.robot_id}: reset pose has {joints.size} joints, expected {self.profile.dof_count}"
            )
        root = self.binding.root_qpos_address
        half = body_pose.yaw * 0.5
        self.data.qpos[self._tree_qpos] = self.model.qpos0[self._tree_qpos]
        self.data.qvel[self._tree_dofs] = 0.0
        self.data.qacc_warmstart[self._tree_dofs] = 0.0
        self.data.qpos[root : root + 7] = (
            body_pose.x,
            body_pose.y,
            base_height,
            math.cos(half),
            0.0,
            0.0,
            math.sin(half),
        )
        self.data.qpos[self._qpos_adr] = joints
        self.data.ctrl[self._actuator_ids] = 0.0
        self._target = joints.copy()
        self._kp = self._default_kp.copy()
        self._kd = self._default_kd.copy()
        self._tau_ff = np.zeros(self.profile.dof_count, dtype=np.float64)
        self._clip_mode = "default"
        self._control_revision += 1
        self.steps = 0
        self.reset_count += 1
        mujoco.mj_forward(self.model, self.data)

    def referee_reset(self, pose: WorldPose, *, height: float | None = None) -> None:
        self.reset(pose, height=height)

    # -- commands --------------------------------------------------------
    def apply_command(self, command: ActuatorCommand) -> None:
        if isinstance(command, HighLevelPassthrough):
            raise NotImplementedError(
                f"{self.robot_id}: high-level passthrough is a real-robot backend feature"
            )
        if not isinstance(command, JointTarget):
            raise TypeError(f"{self.robot_id}: unsupported command type {type(command).__name__}")
        if command.dof_count != self.profile.dof_count:
            raise ValueError(
                f"{self.robot_id}: JointTarget has {command.dof_count} joints, "
                f"asset expects {self.profile.dof_count}"
            )
        if command.effort_clip not in self.supported_effort_clips:
            raise ValueError(
                f"{self.robot_id}: unsupported effort_clip {command.effort_clip!r}; "
                f"this backend implements {self.supported_effort_clips}"
            )
        self._target = np.asarray(command.q_des, dtype=np.float64).copy()
        self._kp = (
            self._default_kp.copy() if command.kp is None else np.asarray(command.kp, dtype=np.float64)
        )
        self._kd = (
            self._default_kd.copy() if command.kd is None else np.asarray(command.kd, dtype=np.float64)
        )
        self._tau_ff = (
            np.zeros(self.profile.dof_count, dtype=np.float64)
            if command.tau_ff is None
            else np.asarray(command.tau_ff, dtype=np.float64)
        )
        self._clip_mode = command.effort_clip
        self._control_revision += 1

    def set_motor_effort_limit(
        self, limit: Callable[[np.ndarray, np.ndarray], np.ndarray] | None,
    ) -> None:
        """Install an actuator envelope independent of command-level effort clips."""
        self._motor_effort_limit = limit
        self._control_revision += 1

    def apply_control(self) -> None:
        """Write this robot's PD torques into the shared control vector."""

        joint_pos = np.asarray(self.data.qpos[self._qpos_adr], dtype=np.float64)
        joint_vel = np.asarray(self.data.qvel[self._qvel_adr], dtype=np.float64)
        effort = self._kp * (self._target - joint_pos) - self._kd * joint_vel + self._tau_ff
        hook = self._hooks.get(self._clip_mode)
        if hook is not None:
            effort = np.asarray(hook(effort, joint_vel), dtype=np.float64)
        if self._motor_effort_limit is not None:
            effort = self._motor_effort_limit(effort, joint_vel)
        if not (self.model.opt.disableflags & mujoco.mjtDisableBit.mjDSBL_CLAMPCTRL):
            effort = np.clip(effort, self._ctrl_low, self._ctrl_high)
        self.data.ctrl[self._actuator_ids] = effort

    def step(self, substeps: int = 1) -> None:
        """Integrate ``substeps`` physics steps with the latest joint target."""

        if substeps <= 0:
            return
        for _ in range(int(substeps)):
            self.apply_control()
            mujoco.mj_step(self.model, self.data)
            self.steps += 1

    def body_position(self) -> tuple[float, float, float]:
        """World position of the robot's root body."""

        position = self.data.xpos[self.binding.root_body_id]
        return (float(position[0]), float(position[1]), float(position[2]))

    # -- sensing ---------------------------------------------------------
    def read_proprio(self) -> ProprioState:
        position = np.asarray(self.data.sensor(self._sensor_ids["position"]).data, dtype=np.float64)
        orientation = np.asarray(
            self.data.sensor(self._sensor_ids["orientation"]).data, dtype=np.float64
        )
        angular_velocity = np.asarray(
            self.data.sensor(self._sensor_ids["angular-velocity"]).data, dtype=np.float64
        )
        rotation = quat_wxyz_to_matrix(orientation)
        projected_gravity = rotation.T @ np.asarray((0.0, 0.0, -1.0), dtype=np.float64)
        head_yaw, head_pitch = (0.0, 0.0) if self._head_qpos is None else self.data.qpos[self._head_qpos]
        return ProprioState(
            sim_time=self.sim_time,
            dof_pos=np.asarray(self.data.qpos[self._qpos_adr], dtype=np.float64),
            dof_vel=np.asarray(self.data.qvel[self._qvel_adr], dtype=np.float64),
            base_ang_vel=angular_velocity,
            projected_gravity=projected_gravity,
            base_yaw=yaw_from_quat(orientation),
            head_yaw=float(head_yaw),
            head_pitch=float(head_pitch),
            upright_cos=float(-projected_gravity[2]),
            world_pose=WorldPose(
                x=float(position[0]),
                y=float(position[1]),
                yaw=yaw_from_quat(orientation),
            ),
        )

    def base_height(self) -> float:
        return float(self.data.qpos[self.binding.root_qpos_address + 2])
