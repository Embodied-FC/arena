"""Booster T2 joint-side torque-speed curves for virtual hardware and motion.

Parameter source: booster_train (Apache-2.0), copyright 2025 Booster Robotics
Technology Co., Ltd., revision
83037fde138c49cd8d6459a4b592538e6e979ffb, assets/robots/{actuator,booster_t2}.py.
These are dynamic simulation limits; the plant also enforces the MJCF limits.
"""

import math

import numpy as np


T2_CURVE_ID = "booster_train@83037fde:t2-31dof"
RPM_TO_RAD_PER_SEC = 2.0 * math.pi / 60.0
# Motor-side (effort in N m, maximum rpm, knee rpm).
_B4522_35 = (22.0, 177.0, 122.0)
_B6030_24 = (74.0, 224.0, 110.0)
_B6025_24 = (60.0, 227.0, 123.0)
_B7629_22 = (135.0, 200.0, 59.0)


def _parallel(effort_ratio: float, speed_ratio: float) -> tuple[float, float, float]:
    # Both speed thresholds use the same ratio in the T2 waist and ankle wrappers.
    effort, maximum, knee = _B6025_24
    return effort * effort_ratio, maximum * speed_ratio, knee * speed_ratio


_CURVES = {
    "aa_head_yaw_joint": _B4522_35,
    "head_pitch_joint": _B4522_35,
    "waist_pitch_joint": _parallel(2.3, 0.5),
    "waist_roll_joint": _parallel(2.4, 0.4),
    "waist_yaw_joint": _B7629_22,
}
for _side in ("left", "right"):
    _CURVES.update({
        f"{_side}_shoulder_pitch_joint": _B6030_24,
        f"{_side}_shoulder_roll_joint": _B6025_24,
        f"{_side}_elbow_pitch_joint": _B6025_24,
        f"{_side}_elbow_yaw_joint": _B6025_24,
        f"{_side}_wrist_pitch_joint": _B4522_35,
        f"{_side}_wrist_yaw_joint": _B4522_35,
        f"{_side}_wrist_roll_joint": _B4522_35,
        f"{_side}_hip_pitch_joint": _B7629_22,
        f"{_side}_hip_roll_joint": _B7629_22,
        f"{_side}_hip_yaw_joint": _B7629_22,
        f"{_side}_knee_pitch_joint": _B7629_22,
        f"{_side}_ankle_pitch_joint": _parallel(2.2, 0.7),
        f"{_side}_ankle_roll_joint": _parallel(1.2, 1.0),
    })

T2_ENVELOPE_JOINT_NAMES = tuple(_CURVES)
T2_EFFORT_LIMIT, _MAX_RPM, _KNEE_RPM = np.asarray(tuple(_CURVES.values()), dtype=np.float64).T
T2_VELOCITY_LIMIT = _MAX_RPM * RPM_TO_RAD_PER_SEC
T2_KNEE_POINT_VELOCITY = _KNEE_RPM * RPM_TO_RAD_PER_SEC


def clip_t2_effort(effort: np.ndarray, joint_velocity: np.ndarray) -> np.ndarray:
    """Clip effort for joints in ``T2_ENVELOPE_JOINT_NAMES`` order."""
    velocity_abs = np.abs(np.asarray(joint_velocity, dtype=np.float64))
    denominator = np.maximum(T2_VELOCITY_LIMIT - T2_KNEE_POINT_VELOCITY, 1.0e-6)
    linear_limit = T2_EFFORT_LIMIT * (T2_VELOCITY_LIMIT - velocity_abs) / denominator
    dynamic_limit = np.clip(linear_limit, 0.0, T2_EFFORT_LIMIT)
    return np.clip(np.asarray(effort, dtype=np.float64), -dynamic_limit, dynamic_limit)


class T2MotorEnvelope:
    """Apply the serial T2 envelope in a plant's actuator order."""

    def __init__(self, joint_names: tuple[str, ...]) -> None:
        self.indices = np.array([joint_names.index(name) for name in T2_ENVELOPE_JOINT_NAMES])
        self.indices.flags.writeable = False

    def __call__(self, effort: np.ndarray, joint_vel: np.ndarray) -> np.ndarray:
        effort[self.indices] = clip_t2_effort(effort[self.indices], joint_vel[self.indices])
        return effort
