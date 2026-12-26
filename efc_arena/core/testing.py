"""Test doubles shared by unit tests, SDK examples and future backend tests.

These are deliberately small and dependency-free (no torch, no MuJoCo) so the
core loop can be exercised on any machine, including CI without a GPU.
"""

from __future__ import annotations

import numpy as np

from .contracts.control import PilotIdentity, PilotKind, RobotCapabilities
from .contracts.embodiment import (
    ActuatorCommand,
    BackendKind,
    JointTarget,
    ProprioState,
    WorldPose,
)
from .contracts.observation import RobotObservation
from .contracts.skills import SkillCommand, SkillReceipt


class FakePlant:
    """A kinematic stand-in: it instantly follows joint targets.

    Enough to prove command routing, receipt flow and priority; not enough to
    prove policy quality, which is what the MuJoCo backend is for.
    """

    def __init__(self, profile, *, robot_id: str = "blue_1", backend: BackendKind = BackendKind.MUJOCO):
        self.profile = profile
        self._robot_id = robot_id
        self._backend = backend
        self.sim_time = 0.0
        self.dof_pos = np.asarray(profile.default_joint_positions, dtype=np.float64).copy()
        self.dof_vel = np.zeros(profile.dof_count, dtype=np.float64)
        self.base_yaw = 0.0
        self.x = 0.0
        self.y = 0.0
        self.upright_cos = 1.0
        self.base_ang_vel = np.zeros(3, dtype=np.float64)
        self.projected_gravity = np.asarray((0.0, 0.0, -1.0), dtype=np.float64)
        self.commands: list[ActuatorCommand] = []

    @property
    def robot_id(self) -> str:
        return self._robot_id

    @property
    def dof_count(self) -> int:
        return self.profile.dof_count

    @property
    def backend_kind(self) -> BackendKind:
        return self._backend

    def read_proprio(self) -> ProprioState:
        return ProprioState(
            sim_time=self.sim_time,
            dof_pos=self.dof_pos.copy(),
            dof_vel=self.dof_vel.copy(),
            base_ang_vel=self.base_ang_vel.copy(),
            projected_gravity=self.projected_gravity.copy(),
            base_yaw=self.base_yaw,
            upright_cos=self.upright_cos,
            world_pose=WorldPose(x=self.x, y=self.y, yaw=self.base_yaw),
        )

    def apply_command(self, command: ActuatorCommand) -> None:
        self.commands.append(command)
        if isinstance(command, JointTarget):
            delta = command.q_des - self.dof_pos
            self.dof_vel = delta
            self.dof_pos = np.asarray(command.q_des, dtype=np.float64).copy()

    def advance(self, dt: float = 0.002) -> None:
        self.sim_time += float(dt)

    def set_fallen(self) -> None:
        self.upright_cos = 0.2


class ScriptedPilot:
    """A control source that replays a fixed list of commands."""

    def __init__(
        self,
        pilot_id: str = "test:scripted",
        kind: PilotKind = PilotKind.SCRIPTED,
        commands: tuple[SkillCommand, ...] = (),
    ) -> None:
        self._identity = PilotIdentity(pilot_id=pilot_id, kind=kind, display_name=pilot_id)
        self._commands: list[SkillCommand] = list(commands)
        self.claimed_with: RobotCapabilities | None = None
        self.released_reason: str | None = None
        self.seen_receipts: list[SkillReceipt | None] = []
        self.seen_observations: list[RobotObservation] = []

    @property
    def identity(self) -> PilotIdentity:
        return self._identity

    def on_claimed(self, capabilities: RobotCapabilities) -> None:
        self.claimed_with = capabilities

    def on_released(self, reason: str) -> None:
        self.released_reason = reason

    def push_command(self, command: SkillCommand) -> None:
        self._commands.append(command)

    def poll_command(
        self, observation: RobotObservation, receipt: SkillReceipt | None
    ) -> SkillCommand | None:
        self.seen_observations.append(observation)
        self.seen_receipts.append(receipt)
        if not self._commands:
            return None
        return self._commands.pop(0)
