"""MuJoCo plant contracts and control with a synthetic body."""

import numpy as np
import pytest

mujoco = pytest.importorskip("mujoco", reason="MuJoCo backend requires mujoco")

from efc_arena.core.backends.mujoco import MujocoPlant, MujocoSensorProvider, robot_frame_delta
from efc_arena.core.contracts import JointTarget, ProprioState, WorldPose


@pytest.fixture
def plant(fixture_robot_asset):
    return MujocoPlant(fixture_robot_asset, robot_id="blue_1")


def test_referee_reset_places_the_body(plant):
    plant.referee_reset(WorldPose(x=1.5, y=-2.0, yaw=0.5))
    proprio = plant.read_proprio()
    assert proprio.world_pose is not None
    assert proprio.world_pose.x == pytest.approx(1.5, abs=1e-6)
    assert proprio.world_pose.y == pytest.approx(-2.0, abs=1e-6)
    assert proprio.base_yaw == pytest.approx(0.5, abs=1e-6)


def test_pd_honors_model_control_clamp_flag(plant):
    plant.reset()
    limits = plant._ctrl_high
    idx = np.flatnonzero(np.isfinite(limits))[0]
    actuator = plant._actuator_ids[idx]
    effort = np.zeros(plant.profile.dof_count)
    effort[idx] = limits[idx] + 5
    plant.apply_command(JointTarget(plant.read_proprio().dof_pos, tau_ff=effort))
    original = plant.model.opt.disableflags
    flag = int(mujoco.mjtDisableBit.mjDSBL_CLAMPCTRL)
    try:
        plant.model.opt.disableflags = original & ~flag
        plant.apply_control()
        assert plant.data.ctrl[actuator] == pytest.approx(limits[idx])
        plant.model.opt.disableflags |= flag
        plant.apply_control()
        assert plant.data.ctrl[actuator] == pytest.approx(effort[idx])
    finally:
        plant.model.opt.disableflags = original
        plant.reset()


def test_unknown_effort_clip_is_rejected_on_a_plain_plant(fixture_robot_asset):
    plain = MujocoPlant(fixture_robot_asset, robot_id="fixture")
    assert "unknown-envelope" not in plain.supported_effort_clips
    with pytest.raises(ValueError, match="unsupported effort_clip"):
        plain.apply_command(
            JointTarget(
                q_des=np.zeros(fixture_robot_asset.dof_count), effort_clip="unknown-envelope"
            )
        )


def test_seat_observation_hides_the_ball_without_a_ball_body(plant):
    observation = MujocoSensorProvider(plant).observe("blue_1", plant.read_proprio())
    assert observation.ball.visible is False
    assert observation.ball.source.value == "none"


def test_ball_relative_position_uses_robot_frame():
    proprio = ProprioState(
        sim_time=0.0,
        dof_pos=np.zeros(3),
        dof_vel=np.zeros(3),
        base_ang_vel=np.zeros(3),
        projected_gravity=np.asarray((0.0, 0.0, -1.0)),
        base_yaw=0.0,
        world_pose=WorldPose(x=1.0, y=2.0, yaw=0.0),
    )
    # Ball 2 m in front (+x) and 1 m to the left (+y).
    assert robot_frame_delta(proprio, (3.0, 3.0)) == pytest.approx((2.0, 1.0))
    # Rotate the robot 90 degrees: world +x now points to the robot's left.
    turned = ProprioState(
        sim_time=0.0,
        dof_pos=np.zeros(3),
        dof_vel=np.zeros(3),
        base_ang_vel=np.zeros(3),
        projected_gravity=np.asarray((0.0, 0.0, -1.0)),
        base_yaw=np.pi / 2,
        world_pose=WorldPose(x=1.0, y=2.0, yaw=np.pi / 2),
    )
    assert robot_frame_delta(turned, (3.0, 2.0)) == pytest.approx((0.0, -2.0), abs=1e-6)
