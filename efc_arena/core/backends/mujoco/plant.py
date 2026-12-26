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
    JointTarget,
    ProprioState,
    WorldPose,
)
from ...robot.assets.registry import EffortClip, RobotAsset
from ...robot.profile import RobotModelBinding
from ...contracts.rotation import quat_wxyz_to_matrix, yaw_from_quat


_PROPRIO_SENSORS = (
    ("position", mujoco.mjtSensor.mjSENS_FRAMEPOS, 3),
    ("orientation", mujoco.mjtSensor.mjSENS_FRAMEQUAT, 4),
    ("linear-velocity", mujoco.mjtSensor.mjSENS_VELOCIMETER, 3),
    ("angular-velocity", mujoco.mjtSensor.mjSENS_GYRO, 3),
)
DEFAULT_EFFORT_CLIPS: tuple[str, ...] = ("default",)


def bind_proprio_sensors(model: mujoco.MjModel, binding: RobotModelBinding) -> dict[str, int]:
    """Resolve the four proprioceptive channels before they are sampled."""
    imu_name = binding.profile.imu_site_name
    imu_id = None if imu_name is None else int(model.site(binding.prefix + imu_name).id)
    sensors = {}
    for name, sensor_type, dimension in _PROPRIO_SENSORS:
        full_name = binding.prefix + name
        try:
            sensor_id = int(model.sensor(full_name).id)
        except KeyError as exc:
            raise ValueError(f"required proprioceptive sensor {full_name!r} is missing") from exc
        site_id = model.sensor_objid[sensor_id]
        if (model.sensor_type[sensor_id] != sensor_type or model.sensor_dim[sensor_id] != dimension
                or model.sensor_objtype[sensor_id] != mujoco.mjtObj.mjOBJ_SITE or site_id < 0
                or model.sensor_refid[sensor_id] != -1
                or model.body_rootid[model.site_bodyid[site_id]] != binding.root_body_id
                or (imu_id is not None and site_id != imu_id)):
            raise ValueError(f"proprioceptive sensor {full_name!r} has the wrong type or IMU mount")
        sensors[name] = sensor_id
    return sensors


def validate_hardware_actuators(
    model: mujoco.MjModel, binding: RobotModelBinding, robot_id: str,
) -> None:
    """Hardware PD outputs must be applied as bounded torques on the bound joint."""
    actuators = np.asarray(binding.actuator_ids)
    joints = np.asarray(binding.joint_ids)
    scalar = np.isin(model.jnt_type[joints], (mujoco.mjtJoint.mjJNT_HINGE, mujoco.mjtJoint.mjJNT_SLIDE))
    transmission = np.isin(model.actuator_trntype[actuators], (
        mujoco.mjtTrn.mjTRN_JOINT, mujoco.mjtTrn.mjTRN_JOINTINPARENT,
    ))
    direct = model.actuator_trnid[actuators, 0] == joints
    if not (valid := scalar & transmission & direct).all():
        names = ", ".join(name for name, ok in zip(binding.profile.actuator_names, valid) if not ok)
        raise ValueError(f"{robot_id}: actuator transmission must target its bound scalar joint: {names}")

    ctrl_limits = model.actuator_ctrlrange[actuators]
    if (model.opt.disableflags & mujoco.mjtDisableBit.mjDSBL_CLAMPCTRL
            or not model.actuator_ctrllimited[actuators].all() or not np.isfinite(ctrl_limits).all()
            or not ((ctrl_limits[:, 0] < 0) & (ctrl_limits[:, 1] > 0)).all()):
        raise ValueError("hardware control requires enabled, finite static MJCF torque limits")
    if (not (model.actuator_gear[actuators, 0] == 1).all()
            or not (model.actuator_dyntype[actuators] == mujoco.mjtDyn.mjDYN_NONE).all()
            or not (model.actuator_gaintype[actuators] == mujoco.mjtGain.mjGAIN_FIXED).all()
            or not (model.actuator_gainprm[actuators, 0] == 1).all()
            or not (model.actuator_biastype[actuators] == mujoco.mjtBias.mjBIAS_NONE).all()):
        raise ValueError("hardware control requires direct joint torque motors with unit gear")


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

        self._sensor_ids = bind_proprio_sensors(self.model, self.binding)
        self._actuator_ids = np.asarray(self.binding.actuator_ids, dtype=np.int64)
        self._qpos_adr = np.asarray(self.binding.qpos_addresses, dtype=np.int64)
        self._qvel_adr = np.asarray(self.binding.qvel_addresses, dtype=np.int64)
        # A closed chain includes unactuated hinges/rods that must not retain a
        # previous fall when only this robot is reset in a shared match.
        tree = self.model.body_rootid == self.binding.root_body_id
        self._tree_dofs = np.flatnonzero(tree[self.model.dof_bodyid])
        self._tree_qpos = np.flatnonzero(np.repeat(
            tree[self.model.jnt_bodyid], np.diff(np.append(self.model.jnt_qposadr, self.model.nq))
        ))
        self._tree_accelerometers: list[tuple[int, int, float]] = []
        for sensor in np.flatnonzero(self.model.sensor_type == mujoco.mjtSensor.mjSENS_ACCELEROMETER):
            site = int(self.model.sensor_objid[sensor])
            if tree[self.model.site_bodyid[site]]:
                self._tree_accelerometers.append((
                    site, int(self.model.sensor_adr[sensor]), float(self.model.sensor_cutoff[sensor]),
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
        self.placement_radius_m = self.profile.placement_radius_m
        if self.placement_radius_m is None:
            self.placement_radius_m = self._estimate_placement_radius(tree)

    def _estimate_placement_radius(self, tree: np.ndarray) -> float:
        """Conservative horizontal radius around the root in the reset stance."""
        model, data = self.model, self.data
        solid = (model.geom_contype | model.geom_conaffinity) != 0
        geoms = np.flatnonzero(tree[model.geom_bodyid] & solid)
        offsets = data.geom_xpos[geoms, :2] - data.xpos[self.binding.root_body_id, :2]
        radii = np.linalg.norm(offsets, axis=1) + model.geom_rbound[geoms]
        return float(np.max(radii, initial=0.0))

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

    def _capture_pose(self) -> np.ndarray:
        return self.data.qpos[self._tree_qpos].copy()

    def _enforce_pose_hold(self, qpos: np.ndarray) -> None:
        """Pin the complete articulation without resetting the controller."""
        self.data.qpos[self._tree_qpos] = qpos
        self.data.qvel[self._tree_dofs] = 0.0
        self.data.qacc_warmstart[self._tree_dofs] = 0.0
        self.data.ctrl[self._actuator_ids] = 0.0

    def _sample_pose_hold(self, data: mujoco.MjData) -> None:
        # mj_forward evaluates unconstrained dynamics; the pose support
        # cancels that acceleration. A stationary accelerometer measures
        # the opposite of gravity in its own frame.
        data.qacc[self._tree_dofs] = 0.0
        flags = self.model.opt.disableflags
        if flags & mujoco.mjtDisableBit.mjDSBL_SENSOR:
            return
        for site, adr, cutoff in self._tree_accelerometers:
            acc = (
                0.0 if flags & mujoco.mjtDisableBit.mjDSBL_GRAVITY
                else data.site_xmat[site].reshape(3, 3).T @ -self.model.opt.gravity
            )
            data.sensordata[adr:adr + 3] = np.clip(acc, -cutoff, cutoff) if cutoff > 0.0 else acc

    # -- commands --------------------------------------------------------
    def apply_command(self, command: ActuatorCommand) -> None:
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
        hook, motor_limit = self._effort_clips()
        if hook is not None:
            effort = np.asarray(hook(effort, joint_vel), dtype=np.float64)
        if motor_limit is not None:
            effort = motor_limit(effort, joint_vel)
        if not (self.model.opt.disableflags & mujoco.mjtDisableBit.mjDSBL_CLAMPCTRL):
            effort = np.clip(effort, self._ctrl_low, self._ctrl_high)
        self.data.ctrl[self._actuator_ids] = effort

    def _effort_clips(self) -> tuple[EffortClip | None, EffortClip | None]:
        # Command clip first, actuator envelope second, before the MJCF range.
        return self._hooks.get(self._clip_mode), self._motor_effort_limit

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

    def world_pose(self) -> WorldPose:
        """Ground-plane position and heading of the body, independent of its IMU mount."""
        root = self.binding.root_body_id
        x, y = self.data.xpos[root, :2]
        return WorldPose(x, y, yaw_from_quat(self.data.xquat[root]))

    # -- sensing ---------------------------------------------------------
    def read_proprio(self) -> ProprioState:
        orientation = np.asarray(
            self.data.sensor(self._sensor_ids["orientation"]).data, dtype=np.float64
        )
        angular_velocity = np.asarray(
            self.data.sensor(self._sensor_ids["angular-velocity"]).data, dtype=np.float64
        )
        rotation = quat_wxyz_to_matrix(orientation)
        projected_gravity = rotation.T @ np.asarray((0.0, 0.0, -1.0), dtype=np.float64)
        head_yaw, head_pitch = (0.0, 0.0) if self._head_qpos is None else self.data.qpos[self._head_qpos]
        pose = self.world_pose()
        return ProprioState(
            sim_time=self.sim_time,
            dof_pos=np.asarray(self.data.qpos[self._qpos_adr], dtype=np.float64),
            dof_vel=np.asarray(self.data.qvel[self._qvel_adr], dtype=np.float64),
            base_ang_vel=angular_velocity,
            projected_gravity=projected_gravity,
            base_yaw=pose.yaw,
            head_yaw=float(head_yaw),
            head_pitch=float(head_pitch),
            upright_cos=float(self.data.xmat[self.binding.root_body_id, 8]),
            world_pose=pose,
        )

    def base_height(self) -> float:
        return float(self.data.qpos[self.binding.root_qpos_address + 2])
