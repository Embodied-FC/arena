"""Image-based perception seam: frame source + queued provider."""

from __future__ import annotations

import numpy as np
import pytest

from efc_arena.core.backends.mujoco.frames import FakeFrameSource, QueuedFrameSensorProvider
from efc_arena.core.contracts import (
    BallObservation,
    CameraFrame,
    DetectionResult,
    ProprioState,
    PublicMatchState,
    RobotObservation,
)


def make_proprio(sim_time: float) -> ProprioState:
    return ProprioState(
        sim_time=sim_time,
        dof_pos=np.zeros(4),
        dof_vel=np.zeros(4),
        base_ang_vel=np.zeros(3),
        projected_gravity=np.asarray((0.0, 0.0, -1.0)),
    )


class RecordingDetector:
    def __init__(self) -> None:
        self.frames: list[CameraFrame] = []

    def detect(self, frame: CameraFrame, proprio: ProprioState) -> DetectionResult:
        self.frames.append(frame)
        return DetectionResult(
            ball=BallObservation(visible=True, position_robot=(1.0, 0.2), confidence=1.0)
        )


def frame(sim_time: float, camera_id: str = "head") -> CameraFrame:
    return CameraFrame(
        camera_id=camera_id, sim_time=sim_time, width=64, height=48, rgb=np.zeros((48, 64, 3), np.uint8)
    )


def test_frame_validation():
    with pytest.raises(ValueError, match="rgb"):
        CameraFrame(camera_id="head", sim_time=0.0, width=4, height=4, rgb=np.zeros((5, 4, 3)))
    with pytest.raises(ValueError, match="depth"):
        CameraFrame(camera_id="head", sim_time=0.0, width=4, height=4, depth=np.zeros((3, 4)))
    with pytest.raises(ValueError, match="camera_id"):
        CameraFrame(camera_id="", sim_time=0.0, width=4, height=4)


def test_queued_provider_uses_the_newest_frame():
    source = FakeFrameSource([frame(1.0), frame(1.05)])
    detector = RecordingDetector()
    provider = QueuedFrameSensorProvider(
        source, robot_camera={"blue_1": "head"}, detector=detector
    )
    observation = provider.observe("blue_1", make_proprio(1.1))
    assert observation.ball.visible is True
    assert observation.ball.source.value == "camera"
    assert observation.ball.age_s == pytest.approx(0.05)
    assert detector.frames[-1].sim_time == pytest.approx(1.05)


def test_stale_frames_report_no_ball():
    source = FakeFrameSource([frame(1.0)])
    provider = QueuedFrameSensorProvider(
        source, robot_camera={"blue_1": "head"}, detector=RecordingDetector(), stale_after_s=0.2
    )
    assert provider.observe("blue_1", make_proprio(1.1)).ball.visible is True
    stale = provider.observe("blue_1", make_proprio(1.5))
    assert stale.ball.visible is False
    assert stale.ball.source.value == "none"


def test_seat_without_a_camera_sees_nothing():
    source = FakeFrameSource([frame(1.0)])
    provider = QueuedFrameSensorProvider(
        source, robot_camera={"blue_1": "head"}, detector=RecordingDetector()
    )
    observation = provider.observe("red_1", make_proprio(1.0))
    assert observation.ball.visible is False
    assert observation.players == ()


def test_match_state_is_forwarded():
    source = FakeFrameSource([frame(1.0)])
    provider = QueuedFrameSensorProvider(
        source,
        robot_camera={"blue_1": "head"},
        detector=RecordingDetector(),
        match=PublicMatchState(set_play="corner", set_play_team=0),
    )
    observation = provider.observe("blue_1", make_proprio(1.0))
    assert observation.match.set_play == "corner"
