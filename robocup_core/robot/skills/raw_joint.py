"""Controlled escape hatch: direct joint targets.

End-to-end RL policies, controller calibration and low-level debugging need
joint authority, but it must be opt-in, rate-limited and bounded.  Everything
here exists to make that explicitly unsafe surface small and auditable.
"""

from __future__ import annotations

import numpy as np

from ...contracts import (
    BackendKind,
    JointTarget,
    SeatObservation,
    SkillCommand,
    SkillKind,
    SkillPhase,
    SkillSpec,
)
from ..context import SkillContext
from .base import ReceiptTracker, sequence_param

DEFAULT_POSITION_LIMIT_RAD = 3.2


class RawJointSkillPack:
    """Stream joint targets; requires an explicit watchdog from the caller."""

    spec = SkillSpec(
        name="raw_joint",
        kind=SkillKind.STREAMING,
        rate_hz=50.0,
        priority=30,
        required_sensors=("proprio",),
        backends=(BackendKind.MUJOCO, BackendKind.REAL_LOWCMD),
        params={
            "q_des": "joint targets, one per actuator",
            "kp": "optional per-joint stiffness",
            "kd": "optional per-joint damping",
            "limit_rad": "absolute position clamp, default 3.2",
        },
        watchdog_s=0.2,
    )

    def __init__(self, context: SkillContext) -> None:
        self.context = context
        self.profile = context.asset.profile
        self._tracker = ReceiptTracker(self.spec.name)

    def reset(self) -> None:
        self._tracker.reset()

    def can_enter(self, observation: SeatObservation, command: SkillCommand) -> tuple[bool, str]:
        if not self.spec.supports(self.context.backend):
            return False, f"backend_unsupported:{self.context.backend.value}"
        if command.timeout_s is None:
            return False, "raw_joint_requires_timeout"
        try:
            self._target(command)
        except (TypeError, ValueError) as exc:
            return False, f"invalid_params:{exc}"
        return True, ""

    def _target(self, command: SkillCommand) -> JointTarget:
        q_des = sequence_param(command, "q_des", self.profile.dof_count)
        limit = float(command.params.get("limit_rad", DEFAULT_POSITION_LIMIT_RAD))
        if not np.isfinite(limit) or limit <= 0.0:
            raise ValueError("limit_rad must be positive")
        return JointTarget(np.clip(q_des, -limit, limit), kp=self._gains(command, "kp"),
                           kd=self._gains(command, "kd"))

    def _gains(self, command: SkillCommand, name: str) -> np.ndarray | None:
        if name not in command.params:
            return None
        values = sequence_param(command, name, self.profile.dof_count)
        gains = np.asarray(values, dtype=np.float64)
        if np.any(gains < 0.0):
            raise ValueError(f"{name} must not contain negative values")
        return gains

    def on_enter(self, observation: SeatObservation, command: SkillCommand) -> None:
        self._tracker.emit(
            command.seq,
            SkillPhase.RUNNING,
            reason="raw_joint",
            sim_time=observation.sim_time,
            metrics={"max_abs_target": float(np.max(np.abs(self._target(command).q_des)))},
        )

    def step(self, observation: SeatObservation, command: SkillCommand) -> JointTarget:
        self._tracker.emit(
            command.seq,
            SkillPhase.RUNNING,
            reason="raw_joint",
            sim_time=observation.sim_time,
        )
        return self._target(command)

    def status(self):
        return self._tracker.status()

    def on_exit(self, reason: str) -> None:
        current = self._tracker.status()
        if not current.phase.terminal:
            self._tracker.emit(current.seq, SkillPhase.PREEMPTED, reason=reason, sim_time=current.sim_time)
