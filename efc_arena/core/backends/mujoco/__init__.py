"""MuJoCo 4 backend: plant, multi-robot scene and robot sensors."""

from __future__ import annotations

MIN_MUJOCO_VERSION = (4, 0, 0)


def _check_mujoco_version() -> None:
    import mujoco

    parts: list[int] = []
    for chunk in str(mujoco.__version__).split(".")[:3]:
        digits = "".join(character for character in chunk if character.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    version = tuple(parts[: len(MIN_MUJOCO_VERSION)])
    if version and version < MIN_MUJOCO_VERSION:
        raise RuntimeError(
            f"efc_arena.core.backends.mujoco requires MuJoCo >= {'.'.join(map(str, MIN_MUJOCO_VERSION))}, "
            f"found {mujoco.__version__}. This refactor targets MuJoCo 4."
        )


_check_mujoco_version()

from .frames import FakeFrameSource, QueuedFrameSensorProvider
from .perception import CameraPerception
from .plant import MujocoPlant, quat_wxyz_to_matrix, yaw_from_quat
from .scene import MujocoScene, SceneRobotSpec
from .sensors import MujocoSensorProvider, SceneSensorProvider, robot_frame_delta
from .touch import TouchTracker

__all__ = [
    "CameraPerception",
    "FakeFrameSource",
    "QueuedFrameSensorProvider",
    "MIN_MUJOCO_VERSION",
    "MujocoPlant",
    "MujocoScene",
    "MujocoSensorProvider",
    "SceneRobotSpec",
    "SceneSensorProvider",
    "TouchTracker",
    "quat_wxyz_to_matrix",
    "robot_frame_delta",
    "yaw_from_quat",
]
