"""Joint effort limits applied after a position PD command."""

from dataclasses import dataclass
from typing import Sequence

import numpy as np


@dataclass(frozen=True, slots=True, eq=False, init=False)
class TorqueSpeedEnvelope:
    """Symmetric torque cap with full effort through the knee, then linear decay."""

    indices: np.ndarray
    effort_limit: np.ndarray
    velocity_limit: np.ndarray
    denominator: np.ndarray

    def __init__(
        self,
        indices: Sequence[int],
        effort_limit: Sequence[float],
        velocity_limit: Sequence[float],
        knee_velocity: Sequence[float],
    ) -> None:
        local = np.asarray(indices)
        if (local.ndim != 1 or local.dtype.kind not in "iu" or np.any(local < 0)
                or np.any(local > np.iinfo(np.intp).max)
                or len(np.unique(local)) != len(local)):
            raise ValueError("torque envelope needs distinct nonnegative joint indices")
        effort, velocity, knee = (
            np.asarray(row, dtype=np.float64)
            for row in (effort_limit, velocity_limit, knee_velocity)
        )
        if (any(row.shape != local.shape or not np.all(np.isfinite(row))
                or np.any(row < 0.0) for row in (effort, velocity, knee))
                or np.any(knee > velocity)):
            raise ValueError("torque envelope needs finite limits and knee speeds below maximum speeds")
        for name, row in (
            ("indices", local.astype(np.intp)), ("effort_limit", effort),
            ("velocity_limit", velocity), ("denominator", np.maximum(velocity - knee, 1.0e-6)),
        ):
            # A shared descriptor stays valid while cached by the native path.
            object.__setattr__(self, name, np.frombuffer(row.tobytes(), dtype=row.dtype))

    def __call__(self, effort: np.ndarray, joint_vel: np.ndarray) -> np.ndarray:
        linear = self.effort_limit * (self.velocity_limit - np.abs(joint_vel[self.indices]))
        dynamic = np.clip(linear / self.denominator, 0.0, self.effort_limit)
        effort[self.indices] = np.clip(effort[self.indices], -dynamic, dynamic)
        return effort
