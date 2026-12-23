"""Image-based perception seam (the second ``SensorProvider`` implementation).

The geometric :class:`CameraPerception` stays the default: it is deterministic,
cheap and does not need a renderer.  When an end-to-end visual policy needs real
pixels, a ``CameraFrameSource`` (for example MuJoCo 4 Filament/mjrf) feeds this
provider and a ``FrameDetector`` turns frames into seat-local detections.  Skill
packs, the executor and every pilot protocol are unchanged.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Iterable, Mapping

from ...contracts.observation import (
    BallObservation,
    BallSource,
    PublicMatchState,
    SeatObservation,
)
from ...contracts.sensors import (
    CameraFrame,
    CameraFrameSource,
    DetectionResult,
    FrameDetector,
    SensorProvider,
)


class FakeFrameSource:
    """Queue-backed source used by tests, replay and offline evaluation."""

    def __init__(self, frames: Iterable[CameraFrame] = (), *, camera_ids: tuple[str, ...] = ("head",)) -> None:
        self._frames = list(frames)
        self._camera_ids = tuple(camera_ids)
        self.started = False

    def cameras(self) -> tuple[str, ...]:
        return self._camera_ids

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.started = False

    def push(self, frame: CameraFrame) -> None:
        self._frames.append(frame)

    def poll(self) -> CameraFrame | None:
        return self._frames.pop(0) if self._frames else None


class QueuedFrameSensorProvider:
    """Seat observation built from the newest frame per camera."""

    def __init__(
        self,
        source: CameraFrameSource,
        *,
        seat_camera: Mapping[str, str],
        detector: FrameDetector,
        match: PublicMatchState | None = None,
        stale_after_s: float = 0.4,
    ) -> None:
        if stale_after_s <= 0.0:
            raise ValueError("stale_after_s must be positive")
        self._source = source
        self._seat_camera = dict(seat_camera)
        self._detector = detector
        self._match = match or PublicMatchState()
        self._stale_after = float(stale_after_s)
        self._latest: dict[str, CameraFrame] = {}
        self._source.start()

    def set_match(self, match: PublicMatchState) -> None:
        self._match = match

    def close(self) -> None:
        self._source.stop()

    def observe(self, robot_id: str, proprio) -> SeatObservation:
        self._drain()
        camera_id = self._seat_camera.get(robot_id)
        frame = None if camera_id is None else self._latest.get(camera_id)
        if frame is None:
            return SeatObservation(
                seat=robot_id, sim_time=proprio.sim_time, proprio=proprio, match=self._match
            )
        age = float(proprio.sim_time) - float(frame.sim_time)
        if age > self._stale_after or age < 0.0:
            # A stale frame is not perception: report "cannot see" instead of
            # replaying the last good detection.
            return SeatObservation(
                seat=robot_id,
                sim_time=proprio.sim_time,
                proprio=proprio,
                ball=BallObservation(),
                match=self._match,
            )
        result = self._detector.detect(frame, proprio)
        ball = replace(
            result.ball,
            age_s=age,
            source=BallSource.CAMERA if result.ball.visible else BallSource.NONE,
        )
        return SeatObservation(
            seat=robot_id,
            sim_time=proprio.sim_time,
            proprio=proprio,
            ball=ball,
            match=self._match,
            players=result.players,
        )

    def _drain(self) -> None:
        while True:
            frame = self._source.poll()
            if frame is None:
                return
            self._latest[frame.camera_id] = frame
