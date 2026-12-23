"""Safety hold.

Plugins can supply a balance policy. Otherwise hold uses nominal posture PD.

This pack never fails, so the executor can always produce a command: referee
stoppage, lost control source, rejected command, watchdog expiry.
"""

from __future__ import annotations

import numpy as np

from ...contracts import JointTarget, SeatObservation, SkillCommand, SkillKind, SkillPhase, SkillSpec
from ..context import SkillContext
from .base import ReceiptTracker


class HoldSkillPack:
    """Keep the robot standing without moving."""

    spec = SkillSpec(
        name="hold",
        kind=SkillKind.STREAMING,
        rate_hz=50.0,
        priority=90,
        required_sensors=("proprio",),
        params={},
        watchdog_s=1.0,
    )

    def __init__(self, context: SkillContext, *, balance=None) -> None:
        self.context = context
        self.asset = context.asset
        self.profile = context.asset.profile
        self._tracker = ReceiptTracker(self.spec.name)
        self._balance = balance
        self._target = np.asarray(self.profile.default_joint_positions, dtype=np.float64)
        self._kp = np.asarray(self.profile.kp, dtype=np.float64)
        self._kd = np.asarray(self.profile.kd, dtype=np.float64)

    @property
    def mode(self) -> str:
        return "balance" if self._balance is not None else "posture"

    def reset(self) -> None:
        self._tracker.reset()
        if self._balance is not None:
            self._balance.reset()

    def can_enter(self, observation: SeatObservation, command: SkillCommand) -> tuple[bool, str]:
        if observation.proprio.dof_count != self.profile.dof_count:
            return False, (
                f"dof_mismatch: proprio has {observation.proprio.dof_count}, "
                f"asset expects {self.profile.dof_count}"
            )
        if self._balance is not None:
            return self._balance.can_enter(observation, self._zero_command(command, observation))
        return True, ""

    def on_enter(self, observation: SeatObservation, command: SkillCommand) -> None:
        self._tracker.emit(
            command.seq,
            SkillPhase.RUNNING,
            reason=f"holding:{self.mode}",
            sim_time=observation.sim_time,
            metrics={"upright_cos": observation.proprio.upright_cos},
        )

    def step(self, observation: SeatObservation, command: SkillCommand) -> JointTarget:
        metrics = {"upright_cos": observation.proprio.upright_cos}
        if self._balance is not None:
            target = self._balance.step(observation, self._zero_command(command, observation))
            self._tracker.emit(
                command.seq,
                SkillPhase.RUNNING,
                reason="holding:balance",
                sim_time=observation.sim_time,
                metrics=metrics,
            )
            return target
        self._tracker.emit(
            command.seq,
            SkillPhase.RUNNING,
            reason="holding:posture",
            sim_time=observation.sim_time,
            metrics=metrics,
        )
        return JointTarget(q_des=self._target, kp=self._kp, kd=self._kd)

    def status(self):
        return self._tracker.status()

    def on_exit(self, reason: str) -> None:
        current = self._tracker.status()
        if not current.phase.terminal:
            self._tracker.emit(current.seq, SkillPhase.PREEMPTED, reason=reason, sim_time=current.sim_time)

    def _zero_command(self, command: SkillCommand, observation: SeatObservation) -> SkillCommand:
        return SkillCommand(
            skill="walk",
            seq=command.seq,
            params={"vx": 0.0, "vy": 0.0, "vtheta": 0.0},
            issued_sim_time=observation.sim_time,
            issuer="hold",
        )
