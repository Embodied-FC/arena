"""Rotation helpers shared by simulator and hardware backends."""

import math
from typing import Sequence

import numpy as np


def quat_wxyz_to_matrix(quat: Sequence[float]) -> np.ndarray:
    w, x, y, z = (float(value) for value in quat)
    norm = math.sqrt(w * w + x * x + y * y + z * z)
    if norm <= 1e-9:
        raise ValueError("quaternion norm is zero")
    w, x, y, z = w / norm, x / norm, y / norm, z / norm
    return np.asarray(
        (
            (1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)),
            (2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)),
            (2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)),
        ),
        dtype=np.float64,
    )


def yaw_from_quat(quat: Sequence[float]) -> float:
    w, x, y, z = (float(value) for value in quat)
    return math.atan2(2 * (w * z + x * y), 1 - 2 * (y * y + z * z))
