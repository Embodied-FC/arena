"""Transport layer for a physical robot.

A real backend cannot step physics: the robot does.  These protocols describe the
two things the core needs -- read a state packet, write a command -- so a Booster
SDK adapter, a ROS 2 bridge or a loopback test double are interchangeable.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol

import numpy as np


@dataclass(frozen=True, slots=True)
class RobotStatePacket:
    """One low-state sample, in the asset's joint order."""

    sim_time: float
    q: np.ndarray
    dq: np.ndarray
    quat_wxyz: np.ndarray = field(
        default_factory=lambda: np.asarray((1.0, 0.0, 0.0, 0.0), dtype=np.float64)
    )
    ang_vel: np.ndarray = field(default_factory=lambda: np.zeros(3, dtype=np.float64))

    def __post_init__(self) -> None:
        q = np.asarray(self.q, dtype=np.float64)
        if q.ndim != 1 or q.size == 0:
            raise ValueError("RobotStatePacket.q must be a non-empty vector")
        object.__setattr__(self, "q", q)
        object.__setattr__(self, "dq", np.asarray(self.dq, dtype=np.float64))
        if self.dq.shape != q.shape:
            raise ValueError("RobotStatePacket.dq must match q")
        quat = np.asarray(self.quat_wxyz, dtype=np.float64)
        if quat.shape != (4,):
            raise ValueError("RobotStatePacket.quat_wxyz must have four values")
        object.__setattr__(self, "quat_wxyz", quat)
        object.__setattr__(self, "ang_vel", np.asarray(self.ang_vel, dtype=np.float64))


@dataclass(frozen=True, slots=True)
class LowCmdFrame:
    """Joint command for firmware-side PD (Booster LowCmd style)."""

    q_des: np.ndarray
    kp: np.ndarray
    kd: np.ndarray
    dq_des: np.ndarray | None = None
    tau_ff: np.ndarray | None = None


class RobotTransport(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def supported_effort_clips(self) -> tuple[str, ...]: ...

    def connect(self) -> None: ...

    def close(self) -> None: ...

    def read_state(self) -> RobotStatePacket: ...

    def write_joint_command(self, frame: LowCmdFrame) -> None: ...

    def write_high_level(self, api: str, params: Mapping[str, Any]) -> None: ...


class FakeRobotTransport:
    """Loopback transport with first-order joint dynamics.

    Enough to exercise wiring, rates and command envelopes without hardware.
    """

    def __init__(
        self,
        dof: int = 31,
        *,
        name: str = "fake-robot",
        dt: float = 0.002,
        effort_limit: float = 140.0,
        damping: float = 2.0,
        inertia: float = 0.5,
    ) -> None:
        self._dof = int(dof)
        self._name = name
        self._dt = float(dt)
        self._effort_limit = float(effort_limit)
        self._damping = float(damping)
        self._inertia = float(inertia)
        self._q = np.zeros(self._dof, dtype=np.float64)
        self._dq = np.zeros(self._dof, dtype=np.float64)
        self._quat = np.asarray((1.0, 0.0, 0.0, 0.0), dtype=np.float64)
        self.time = 0.0
        self.commands: list[LowCmdFrame] = []
        self.high_level_calls: list[tuple[str, Mapping[str, Any]]] = []
        self.connected = False

    @property
    def name(self) -> str:
        return self._name

    @property
    def supported_effort_clips(self) -> tuple[str, ...]:
        return ("default",)

    def connect(self) -> None:
        self.connected = True

    def close(self) -> None:
        self.connected = False

    def set_state(self, q, dq=None, *, quat_wxyz=None, ang_vel=None) -> None:
        self._q = np.asarray(q, dtype=np.float64).copy()
        self._dq = np.zeros(self._dof) if dq is None else np.asarray(dq, dtype=np.float64).copy()
        if quat_wxyz is not None:
            self._quat = np.asarray(quat_wxyz, dtype=np.float64)
        self._ang_vel = np.zeros(3) if ang_vel is None else np.asarray(ang_vel, dtype=np.float64)

    def read_state(self) -> RobotStatePacket:
        if not self.connected:
            raise RuntimeError(f"{self._name}: transport is not connected")
        return RobotStatePacket(
            sim_time=self.time,
            q=self._q.copy(),
            dq=self._dq.copy(),
            quat_wxyz=self._quat.copy(),
            ang_vel=getattr(self, "_ang_vel", np.zeros(3)),
        )

    def write_joint_command(self, frame: LowCmdFrame) -> None:
        if not self.connected:
            raise RuntimeError(f"{self._name}: transport is not connected")
        self.commands.append(frame)

    def write_high_level(self, api: str, params: Mapping[str, Any]) -> None:
        if not self.connected:
            raise RuntimeError(f"{self._name}: transport is not connected")
        self.high_level_calls.append((api, dict(params)))

    def step(self) -> None:
        """Advance the loopback dynamics one firmware tick."""

        frame = self.commands[-1] if self.commands else None
        if frame is not None:
            tau = frame.kp * (frame.q_des - self._q) - frame.kd * self._dq
            if frame.tau_ff is not None:
                tau = tau + frame.tau_ff
            tau = np.clip(tau, -self._effort_limit, self._effort_limit)
            acceleration = (tau - self._damping * self._dq) / self._inertia
            self._dq = self._dq + self._dt * acceleration
            self._q = self._q + self._dt * self._dq
        self.time += self._dt
