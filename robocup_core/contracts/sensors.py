"""Sensor contracts.

The robot layer *declares* which sensors an asset has; backends *feed* them.
That keeps a MuJoCo camera model interchangeable with a real ROS 2 detector,
and lets a skill pack refuse to run when a required sensor is missing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Protocol

import numpy as np

from .embodiment import ProprioState
from .observation import BallObservation, SeatObservation, VisibleRobot


class SensorKind(Enum):
    PROPRIO = "proprio"
    ODOMETRY = "odometry"
    BALL = "ball"
    DETECTION = "detection"
    IMAGE = "image"
    DEPTH = "depth"
    TEAM_RADIO = "team_radio"
    MATCH = "match"
    FEEDBACK = "feedback"


@dataclass(frozen=True, slots=True)
class SensorSpec:
    """Static capability description, advertised through ``RobotCapabilities``."""

    name: str
    kind: SensorKind
    rate_hz: float
    frame_id: str = "base_link"
    ground_truth: bool = False
    payload: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("SensorSpec.name must not be empty")
        if self.rate_hz <= 0.0:
            raise ValueError(f"{self.name}.rate_hz must be positive")


@dataclass(frozen=True, slots=True)
class SensorSample:
    """One timed sample from a backend feed."""

    spec: SensorSpec
    seq: int
    sim_time: float
    data: Mapping[str, Any] = field(default_factory=dict)
    wall_time: float = 0.0
    valid: bool = True


@dataclass(frozen=True, slots=True)
class SensorCapability:
    """Runtime availability of a declared sensor."""

    name: str
    kind: SensorKind
    rate_hz: float
    available: bool
    reason: str = ""


class SensorFeed(Protocol):
    """Backend-side producer for one sensor."""

    @property
    def spec(self) -> SensorSpec: ...

    def start(self) -> None: ...

    def stop(self) -> None: ...

    def read(self) -> SensorSample | None: ...


class SensorProvider(Protocol):
    """Assembles a seat-local observation from whatever the backend feeds."""

    def observe(self, robot_id: str, proprio: ProprioState) -> SeatObservation: ...


# -- camera frames (the second perception implementation) --------------------
#
# ``CameraPerception`` projects geometry directly (fast, used by BT/agents).
# The types below are the seam for an image-based implementation: a MuJoCo 4
# Filament (mjrf) async frame source can be plugged in behind
# ``CameraFrameSource`` without changing any skill or pilot protocol.


@dataclass(frozen=True, slots=True)
class CameraFrame:
    """One rendered camera image, stamped with the simulation time it shows."""

    camera_id: str
    sim_time: float
    width: int
    height: int
    rgb: np.ndarray | None = None
    depth: np.ndarray | None = None

    def __post_init__(self) -> None:
        if not self.camera_id:
            raise ValueError("CameraFrame.camera_id must not be empty")
        if self.width <= 0 or self.height <= 0:
            raise ValueError("CameraFrame width/height must be positive")
        if self.rgb is not None:
            rgb = np.asarray(self.rgb)
            if rgb.shape != (self.height, self.width, 3):
                raise ValueError(
                    f"CameraFrame.rgb must be (H, W, 3), got {rgb.shape}"
                )
            object.__setattr__(self, "rgb", rgb)
        if self.depth is not None:
            depth = np.asarray(self.depth)
            if depth.shape != (self.height, self.width):
                raise ValueError(
                    f"CameraFrame.depth must be (H, W), got {depth.shape}"
                )
            object.__setattr__(self, "depth", depth)


@dataclass(frozen=True, slots=True)
class DetectionResult:
    """What one detector saw in one frame, in the seat's own frame."""

    ball: BallObservation = field(default_factory=BallObservation)
    players: tuple[VisibleRobot, ...] = ()


class CameraFrameSource(Protocol):
    """Async producer of camera frames (Filament/mjrf, replay, a fake)."""

    def cameras(self) -> tuple[str, ...]: ...

    def start(self) -> None: ...

    def stop(self) -> None: ...

    def poll(self) -> CameraFrame | None:
        """Return the next frame, or None when no frame is ready (non-blocking)."""
        ...


class FrameDetector(Protocol):
    """Turns one frame into seat-local detections."""

    def detect(self, frame: CameraFrame, proprio: ProprioState) -> DetectionResult: ...
