"""Layer 1 contracts: the embodiment boundary.

A plant is a robot body that can be stepped by a physics backend (MuJoCo today,
a real Booster robot later).  Robot logic only ever sees :class:`ProprioState`
in, :data:`ActuatorCommand` out, so the same skill packs run in simulation and
on hardware.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping, Protocol

import numpy as np


class BackendKind(Enum):
    """Which body a command is delivered to."""

    MUJOCO = "mujoco"
    REAL_LOWCMD = "real_lowcmd"
    REAL_HIGHCMD = "real_highcmd"




def as_vector(value: Any, name: str, size: int | None = None) -> np.ndarray:
    """Coerce ``value`` into a finite 1-D float64 array, validating its length."""

    array = np.asarray(value, dtype=np.float64)
    if array.ndim != 1:
        raise ValueError(f"{name} must be one-dimensional, got shape {array.shape}")
    if size is not None and array.shape != (size,):
        raise ValueError(f"{name} must contain {size} values, got {array.shape[0]}")
    if array.size == 0:
        raise ValueError(f"{name} must not be empty")
    if not np.isfinite(array).all():
        raise ValueError(f"{name} must contain only finite values")
    return array


def as_optional_vector(value: Any, name: str, size: int) -> np.ndarray | None:
    if value is None:
        return None
    return as_vector(value, name, size)


@dataclass(frozen=True, slots=True)
class WorldPose:
    """Planar field pose.  ``yaw`` is the field-frame heading in radians."""

    x: float
    y: float
    yaw: float

    def __post_init__(self) -> None:
        for field_name in ("x", "y", "yaw"):
            value = float(getattr(self, field_name))
            if not np.isfinite(value):
                raise ValueError(f"WorldPose.{field_name} must be finite")
            object.__setattr__(self, field_name, value)

    def as_tuple(self) -> tuple[float, float, float]:
        return (self.x, self.y, self.yaw)


@dataclass(frozen=True, slots=True)
class ProprioState:
    """High-rate body state in the joint order of the robot asset.

    ``dof_pos``/``dof_vel`` are full-body (all actuators a joint), matching
    ``RobotProfile.actuator_names``.  Skill packs do their own joint selection,
    exactly like the real motion modules do.
    """

    sim_time: float
    dof_pos: np.ndarray
    dof_vel: np.ndarray
    base_ang_vel: np.ndarray
    projected_gravity: np.ndarray
    base_yaw: float = 0.0
    head_yaw: float = 0.0
    head_pitch: float = 0.0
    upright_cos: float = 1.0
    world_pose: WorldPose | None = None

    def __post_init__(self) -> None:
        dof_pos = as_vector(self.dof_pos, "dof_pos")
        object.__setattr__(self, "dof_pos", dof_pos)
        object.__setattr__(self, "dof_vel", as_vector(self.dof_vel, "dof_vel", dof_pos.size))
        object.__setattr__(self, "base_ang_vel", as_vector(self.base_ang_vel, "base_ang_vel", 3))
        object.__setattr__(
            self, "projected_gravity", as_vector(self.projected_gravity, "projected_gravity", 3)
        )
        for field_name in ("sim_time", "base_yaw", "head_yaw", "head_pitch", "upright_cos"):
            value = float(getattr(self, field_name))
            if not np.isfinite(value):
                raise ValueError(f"ProprioState.{field_name} must be finite")
            object.__setattr__(self, field_name, value)

    @property
    def dof_count(self) -> int:
        return int(self.dof_pos.size)


@dataclass(frozen=True, slots=True)
class JointTarget:
    """Joint-space command; the only low-level output a skill pack may produce."""

    q_des: np.ndarray
    kp: np.ndarray | None = None
    kd: np.ndarray | None = None
    dq_des: np.ndarray | None = None
    tau_ff: np.ndarray | None = None
    effort_clip: str = "default"

    def __post_init__(self) -> None:
        q_des = as_vector(self.q_des, "q_des")
        object.__setattr__(self, "q_des", q_des)
        size = int(q_des.size)
        object.__setattr__(self, "kp", as_optional_vector(self.kp, "kp", size))
        object.__setattr__(self, "kd", as_optional_vector(self.kd, "kd", size))
        object.__setattr__(self, "dq_des", as_optional_vector(self.dq_des, "dq_des", size))
        object.__setattr__(self, "tau_ff", as_optional_vector(self.tau_ff, "tau_ff", size))
        for name in ("kp", "kd"):
            gains = getattr(self, name)
            if gains is not None and np.any(gains < 0.0):
                raise ValueError(f"JointTarget.{name} must not contain negative values")
        if not isinstance(self.effort_clip, str) or not self.effort_clip.strip():
            raise ValueError("JointTarget.effort_clip must be a nonempty mode name")

    @property
    def dof_count(self) -> int:
        return int(self.q_des.size)


@dataclass(frozen=True, slots=True)
class HighLevelPassthrough:
    """Firmware-level request used when a real robot owns the balance loop."""

    api: str
    params: Mapping[str, Any]

    def __post_init__(self) -> None:
        if not self.api:
            raise ValueError("HighLevelPassthrough.api must not be empty")


ActuatorCommand = JointTarget | HighLevelPassthrough


class RobotPlant(Protocol):
    """A body that can be read and commanded; implemented per backend."""

    @property
    def robot_id(self) -> str: ...

    @property
    def dof_count(self) -> int: ...

    @property
    def backend_kind(self) -> BackendKind: ...

    def read_proprio(self) -> ProprioState: ...

    def apply_command(self, command: ActuatorCommand) -> None: ...


class RefereeResettable(Protocol):
    """Optional capability: place a robot explicitly.  Never exposed to pilots."""

    def referee_reset(self, pose: WorldPose, *, height: float | None = None) -> None: ...
