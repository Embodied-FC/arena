"""Build virtual hardware sensor frames independently of their transport."""

from __future__ import annotations

import math

import mujoco
import numpy as np

from .team_pose import team_field_pose
from .transport import VERSION

SIM_CLOCK_ORIGIN_NS = 1_000_000_000
DEFAULT_OBSERVATION_HZ = 15.0
ACCEL_NAME = "hardware_accelerometer"


class SamplingCadence:
    def __init__(self, frequency: float, phase_s: float = 0.0) -> None:
        self.period = 1.0 / frequency if frequency else math.inf
        self.phase_s = phase_s
        self.next = None

    def due(self, now: float) -> bool:
        if not math.isfinite(self.period):
            return False
        if self.next is None:
            self.next = now + self.phase_s
        if now + 1e-9 < self.next:
            return False
        self.next += self.period * (1 + max(0, math.floor((now - self.next + 1e-9) / self.period)))
        return True


class SeatSensorFrames:
    """Sample one robot's body and geometric detector without opening a socket."""

    def __init__(self, plant, team_id, observer, *, auxiliary_state: bool = False) -> None:
        self._team_id = team_id
        self._observer = observer
        self._root = plant.binding.root_body_id
        self._positions = np.asarray(plant.binding.qpos_addresses)
        self._velocities = np.asarray(plant.binding.qvel_addresses)
        self._actuators = np.asarray(plant.binding.actuator_ids)
        self._joint_names = plant.profile.actuator_names
        self._head_indices = tuple(self._joint_names.index(name) for name in plant.profile.head_joints or ())
        prefix, model = plant.binding.prefix, plant.model
        self._orientation = int(model.sensor(prefix + "orientation").id)
        self._gyro = int(model.sensor(prefix + "angular-velocity").id)
        self._accel = int(model.sensor(prefix + ACCEL_NAME).id) if auxiliary_state else None
        self._generation: int | None = None
        self._reference_yaw = 0.0

    def state(self, data, stamp: int, generation: int, *, warmup: bool = False) -> dict:
        raw_quat = data.sensor(self._orientation).data
        if generation != self._generation:
            self._generation = generation
            self._reference_yaw = _rpy(raw_quat)[2]
        half = -self._reference_yaw / 2
        reference_quat = np.array([math.cos(half), 0.0, 0.0, math.sin(half)])
        quat = np.empty(4, dtype=np.float64)
        mujoco.mju_mulQuat(quat, reference_quat, raw_quat)
        positions = data.qpos[self._positions].tolist()
        message = {
            "type": "state", "version": VERSION, "stamp_ns": stamp,
            "sim_time_ns": round(data.time * 1e9), "generation": generation, "warmup": warmup,
            "joint_names": list(self._joint_names),
            "q": positions, "dq": data.qvel[self._velocities].tolist(),
            "head": [positions[index] for index in self._head_indices],
            "rpy": _rpy(quat), "gyro": data.sensor(self._gyro).data.tolist(),
        }
        if self._accel is not None:
            message.update(
                ddq=data.qacc[self._velocities].tolist(), tau_est=data.actuator_force[self._actuators].tolist(),
                quaternion=quat.tolist(), acc=data.sensor(self._accel).data.tolist(),
            )
        return message

    def observation(self, data, stamp: int, generation: int, *, blue_defends: str = "left") -> dict:
        assert self._observer is not None
        payload = self._observer(data)
        x, y = data.xpos[self._root, :2]
        yaw = _rpy(data.xquat[self._root])[2]
        return {
            **payload, "type": "observation", "version": VERSION, "stamp_ns": stamp,
            "sim_time_ns": round(data.time * 1e9), "generation": generation,
            "blue_defends": blue_defends,
            "self_pose": team_field_pose(x, y, yaw, team_id=self._team_id, blue_defends=blue_defends),
        }


def _rpy(quat: np.ndarray) -> list[float]:
    w, x, y, z = quat
    return [
        math.atan2(2 * (w * x + y * z), 1 - 2 * (x * x + y * y)),
        math.asin(max(-1.0, min(1.0, 2 * (w * y - z * x)))),
        math.atan2(2 * (w * z + x * y), 1 - 2 * (y * y + z * z)),
    ]
