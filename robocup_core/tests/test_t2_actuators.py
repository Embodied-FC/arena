"""Exercise the official joint-side limits without an installed robot model."""

import numpy as np
import pytest

from robocup_core.robot.t2_actuators import T2MotorEnvelope
from robots.t2.motion_bridge import _shot_effort
from robots.t2.profile import T2_PROFILE


@pytest.mark.parametrize("sign", [-1, 1])
def test_virtual_seat_and_shot_use_named_joint_limits(sign):
    names = T2_PROFILE.actuator_names
    effort = np.full(len(names), sign * 200.0)
    velocity = np.zeros(len(names))
    for i, name in enumerate(names):
        if "wrist" in name:
            velocity[i] = -sign * 149.5 * np.pi / 30  # halfway from knee to cutoff
    shot = _shot_effort(effort, velocity)
    reversed_seat = T2MotorEnvelope(names[::-1])
    np.testing.assert_allclose(reversed_seat(effort[::-1].copy(), velocity[::-1])[::-1], shot)
    assert np.all(effort == sign * 200.0)
    limits = dict(zip(names, shot))
    for side in ("left", "right"):
        assert limits[f"{side}_ankle_pitch_joint"] == pytest.approx(sign * 132.0)
        assert limits[f"{side}_ankle_roll_joint"] == pytest.approx(sign * 72.0)
        for axis in ("pitch", "roll", "yaw"):
            assert limits[f"{side}_wrist_{axis}_joint"] == pytest.approx(sign * 11.0)
    np.testing.assert_allclose(_shot_effort(effort, np.full(len(names), 25.0)), 0.0)
