"""The large pitch and T2 camera geometry run without a motion package."""

import math

import pytest

pytest.importorskip("mujoco")

from robocup_core.backends.mujoco import CameraPerception, MujocoScene, SceneSensorProvider
from robocup_core.backends.mujoco.leg_camera import LegCamera
from robocup_core.contracts import WorldPose
from robocup_core.contracts.leg_pose import LANDMARKS
from workbench.app import Workbench, WorkbenchConfig, seats_for_match
from workbench.observations import geometric_pitch_features
from workbench.pitch import FIFA


def test_full_pitch_goal_restart_uses_the_same_dimensions_as_perception(t2_hardware_asset):
    seats = seats_for_match(11, pitch="fifa")
    config = WorkbenchConfig(seats=seats, pitch="fifa")
    app = Workbench(t2_hardware_asset, config)
    try:
        assert len(app.gateways) == 22
        assert app.console.config()["field"]["length"] == 105
        assert app._referee.field.half_length == FIFA.half_length == config.field["half_length"]
        assert len(geometric_pitch_features(FIFA)["field_lines"]) > 64
        assert app.scene.plant("blue_9").read_proprio().world_pose.x == pytest.approx(-1.8)
        app.scene.place_ball((FIFA.half_length + .4, 0., .11))
        result = app.tick()
        assert result.score == (1, 0)
        assert result.referee_call.kind == "goal"
        assert app.scene.ball_position()[:2] == pytest.approx((0., 0.))
        assert app.scene.plant("red_9").read_proprio().world_pose.x == pytest.approx(1.8)
        assert app.engine.set_play_team == 1
        assert app.engine.can_act("red_9") and not app.engine.can_act("blue_9")
    finally:
        app.stop()


def test_leg_pose_is_opt_in_and_respects_occlusion(t2_hardware_asset):
    scene = MujocoScene()
    scene.add_robot(t2_hardware_asset, robot_id="observer", team_id=1)
    scene.add_robot(t2_hardware_asset, robot_id="target", team_id=2, pose=WorldPose(2.5, 0., math.pi))
    scene.add_ball(position=(-2., 0., .11))
    scene.build()
    plant = scene.plant("observer")
    perception = CameraPerception(scene)
    default = SceneSensorProvider(scene, perception=perception)
    assert default.observe("observer", plant.read_proprio()).players[0].pose_2d is None
    enabled = SceneSensorProvider(scene, perception=perception, leg_poses=True)
    seen = enabled.observe("observer", plant.read_proprio()).players[0].pose_2d
    assert seen.exposure_s == 0
    assert "left_knee" in seen.detections()

    camera = LegCamera(scene, "observer", "target")
    origin = scene.data.site_xpos[camera.lens]
    target = scene.data.xpos[camera.markers[LANDMARKS.index("left_knee")][0]]
    scene.place_ball(tuple((origin + target) / 2))
    assert "left_knee" not in camera.capture().detections()
    scene.reset({"target": WorldPose(-2.5, 0., 0.)})
    assert not enabled.observe("observer", plant.read_proprio()).players
