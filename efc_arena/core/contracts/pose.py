"""One tracked football opponent in the observing camera's original pixel grid."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Mapping, Sequence


LANDMARKS = ("head", "neck", "pelvis") + tuple(
    f"{side}_{joint}" for side in ("left", "right")
    for joint in ("shoulder", "elbow", "wrist", "hip", "knee", "ankle", "toe")
)
Pixel = tuple[float, float, float]


@dataclass(frozen=True, slots=True)
class Pose2D:
    """Left/right are anatomical. Missing landmarks have no hidden coordinates."""

    exposure_s: float
    size: tuple[int, int]
    points: tuple[Pixel | None, ...]

    def __post_init__(self) -> None:
        w, h = self.size
        if not math.isfinite(self.exposure_s) or min(w, h) <= 0 or len(self.points) != len(LANDMARKS):
            raise ValueError("Invalid pose timestamp, camera size or landmark count")
        for point in self.points:
            if point is not None:
                u, v, score = point
                if not (0 <= u < w and 0 <= v < h and 0 < score <= 1):
                    raise ValueError("Expected in-frame pixel and confidence in (0, 1]")

    @classmethod
    def from_detection(cls, exposure_s: float, size: tuple[int, int],
                       detections: Mapping[str, Sequence[float]]) -> Pose2D:
        """Adapter for one pose estimator result after undoing crop/resize."""
        def pixel(name: str) -> Pixel | None:
            if name in detections:
                u, v, score = map(float, detections[name])
                if 0 <= u < size[0] and 0 <= v < size[1] and 0 < score <= 1:
                    return u, v, score
            return None
        return cls(exposure_s, size, tuple(pixel(name) for name in LANDMARKS))

    def detections(self) -> dict[str, Pixel]:
        return {name: p for name, p in zip(LANDMARKS, self.points) if p is not None}
