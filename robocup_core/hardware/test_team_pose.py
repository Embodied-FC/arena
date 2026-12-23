import math

import pytest

from robocup_core.hardware.team_pose import team_field_pose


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
