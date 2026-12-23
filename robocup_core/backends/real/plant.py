"""Real-robot backend: Booster-style LowCmd joint commands or HighCmd passthrough.

The robot owns its own control loop, so this plant never integrates physics.  It
reads low state, maps a :class:`JointTarget` onto firmware PD, and leaves
balance-level commands to the firmware when the pilot runs in HighCmd mode.
"""

from __future__ import annotations

from typing import Any, Mapping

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
from .transport import LowCmdFrame, RobotTransport


class RealPlant:
    """A physical robot behind a transport."""

    def __init__(
        self,
        asset: RobotAsset,
        transport: RobotTransport,
        *,
        robot_id: str = "blue_1",
        backend_kind: BackendKind = BackendKind.REAL_LOWCMD,
    ) -> None:
        if backend_kind is BackendKind.MUJOCO:
            raise ValueError("RealPlant cannot claim the MuJoCo backend")
        self.asset = asset
        self.profile = asset.profile
        self.transport = transport
        self._robot_id = robot_id
        self._backend_kind = backend_kind
        self.supported_effort_clips = tuple(transport.supported_effort_clips)
        transport.connect()

    # -- identity --------------------------------------------------------
    @property
    def robot_id(self) -> str:
        return self._robot_id

    @property
    def dof_count(self) -> int:
        return self.profile.dof_count

    @property
    def backend_kind(self) -> BackendKind:
        return self._backend_kind

    def close(self) -> None:
        self.transport.close()

    # -- sensing ---------------------------------------------------------
    def read_proprio(self) -> ProprioState:
        state = self.transport.read_state()
        if state.q.shape != (self.profile.dof_count,):
            raise ValueError(
                f"{self._robot_id}: robot reported {state.q.size} joints, "
                f"asset expects {self.profile.dof_count}"
            )
        rotation = quat_wxyz_to_matrix(state.quat_wxyz)
        projected_gravity = rotation.T @ np.asarray((0.0, 0.0, -1.0), dtype=np.float64)
        yaw = yaw_from_quat(state.quat_wxyz)
        return ProprioState(
            sim_time=float(state.sim_time),
            dof_pos=np.asarray(state.q, dtype=np.float64),
            dof_vel=np.asarray(state.dq, dtype=np.float64),
            base_ang_vel=np.asarray(state.ang_vel, dtype=np.float64),
            projected_gravity=projected_gravity,
            base_yaw=yaw,
            upright_cos=float(-projected_gravity[2]),
        )

    # -- commands --------------------------------------------------------
    def apply_command(self, command: ActuatorCommand) -> None:
        if isinstance(command, HighLevelPassthrough):
            if self._backend_kind is not BackendKind.REAL_HIGHCMD:
                raise ValueError(
                    f"{self._robot_id}: high-level passthrough requires a REAL_HIGHCMD plant, "
                    f"this one is {self._backend_kind.value}"
                )
            self.transport.write_high_level(command.api, command.params)
            return
        if not isinstance(command, JointTarget):
            raise TypeError(f"{self._robot_id}: unsupported command {type(command).__name__}")
        if self._backend_kind is BackendKind.REAL_HIGHCMD:
            raise ValueError(
                f"{self._robot_id}: the firmware owns balance in REAL_HIGHCMD mode; "
                "send semantic skill commands instead of joint targets"
            )
        if command.dof_count != self.profile.dof_count:
            raise ValueError(
                f"{self._robot_id}: JointTarget has {command.dof_count} joints, "
                f"asset expects {self.profile.dof_count}"
            )
        if command.effort_clip not in self.supported_effort_clips:
            raise ValueError(
                f"{self._robot_id}: the robot firmware does not implement effort_clip "
                f"{command.effort_clip!r}; available {self.supported_effort_clips}"
            )
        kp = np.asarray(self.profile.kp if command.kp is None else command.kp, dtype=np.float64)
        kd = np.asarray(self.profile.kd if command.kd is None else command.kd, dtype=np.float64)
        self.transport.write_joint_command(
            LowCmdFrame(
                q_des=np.asarray(command.q_des, dtype=np.float64),
                kp=kp,
                kd=kd,
                dq_des=command.dq_des,
                tau_ff=command.tau_ff,
            )
        )

    def referee_reset(self, pose: WorldPose, *, height: float | None = None) -> None:
        raise NotImplementedError(
            f"{self._robot_id}: a physical robot is placed by a human, not teleported by the referee API"
        )

    # -- diagnostics -----------------------------------------------------
    def last_high_level_calls(self) -> tuple[tuple[str, Mapping[str, Any]], ...]:
        return tuple(getattr(self.transport, "high_level_calls", ()))
