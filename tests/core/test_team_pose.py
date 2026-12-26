import math

import pytest

from efc_arena.core.hardware.team_pose import team_field_pose
from efc_arena.core.hardware.observation import SeatSensorFrames
from efc_arena.core.backends.mujoco import MujocoScene
from efc_arena.core.contracts import WorldPose
from efc_arena.server.analysis import observation_facts


def test_blue_is_identity_and_default():
    pose = (4.25, -1.5, math.pi - 0.25)
    assert team_field_pose(*pose) == list(pose)
    assert team_field_pose(*pose, team_id=1) == list(pose)


def test_red_rotates_own_pose():
    assert team_field_pose(4.25, -1.5, math.pi - 0.25, team_id=2) == pytest.approx(
        [-4.25, 1.5, -0.25]
    )


@pytest.mark.parametrize(
    ("yaw", "expected"),
    [
        (math.pi - 1e-9, -1e-9),
        (-math.pi + 1e-9, 1e-9),
        (1e-9, -math.pi + 1e-9),
        (-1e-9, math.pi - 1e-9),
        (0.0, -math.pi),
    ],
)
def test_red_wrap_boundaries(yaw, expected):
    assert team_field_pose(0, 0, yaw, team_id=2)[2] == pytest.approx(expected, abs=1e-12)


def test_rejects_unknown_team():
    with pytest.raises(ValueError, match="unsupported team_id"):
        team_field_pose(0, 0, 0, team_id=3)


def test_only_explicit_own_pose_is_replaced():
    payload = {"self_pose": [4.25, -1.5, math.pi - 0.25], "ball_robot": [1.0, 2.0]}
    result = {**payload, "self_pose": team_field_pose(*payload["self_pose"], team_id=2)}
    assert result["self_pose"] == pytest.approx([-4.25, 1.5, -0.25])
    assert result["ball_robot"] is payload["ball_robot"]
    assert payload["self_pose"] == [4.25, -1.5, math.pi - 0.25]


def test_hardware_observations_and_analysis_reverse_the_frame_at_half(fixture_robot_asset):
    scene = MujocoScene()
    scene.add_robot(fixture_robot_asset, robot_id="b", team_id=1, pose=WorldPose(-.8, .25, .1))
    scene.add_robot(fixture_robot_asset, robot_id="r", team_id=2, pose=WorldPose(.8, -.25, math.pi + .1))
    scene.build()
    geometry = {
        "width": 320, "height": 240, "k": [], "max_range_m": 10.,
        "camera_pos_footprint": [], "camera_quat_footprint": [], "lines_robot": [],
        "lines_uv": [], "corners_robot": [1., 0.], "objects": [],
    }
    for robot, team in (("b", 1), ("r", 2)):
        frames = SeatSensorFrames(scene.plant(robot), team, lambda _: geometry)
        first = frames.observation(scene.data, 1, 1)
        second = frames.observation(scene.data, 2, 2, blue_defends="right")
        assert first["blue_defends"] == "left" and second["blue_defends"] == "right"
        assert first["self_pose"] == pytest.approx([-.8, .25, .1])
        assert second["self_pose"] == pytest.approx([.8, -.25, .1 - math.pi])
        assert first["corners_robot"] == second["corners_robot"] == geometry["corners_robot"]
        after = observation_facts(team, 2, second)
        before = observation_facts(team, 1, first, blue_defends="left")
        assert after["vision"][0] == pytest.approx(before["vision"][0])
