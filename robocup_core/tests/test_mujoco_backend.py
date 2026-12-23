"""MuJoCo backend tests: real physics, real T2 actuators.

The loop is driven exactly like the future runtime will drive it -- gateway tick
for the policy, physics substeps for the plant -- so this is the test that proves
``RobotPlant`` / ``ProprioState`` / ``JointTarget`` map correctly onto MuJoCo.
"""

from __future__ import annotations

import os

import numpy as np
import pytest

os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

mujoco = pytest.importorskip("mujoco", reason="MuJoCo backend requires mujoco")
pytest.importorskip("torch", reason="T2 policy bundle requires torch")

from robocup_core.backends.mujoco import MujocoPlant, MujocoSensorProvider, robot_frame_delta
from robocup_core.contracts import (
    BackendKind,
    HighLevelPassthrough,
    JointTarget,
    MatchPhase,
    PilotKind,
    ProprioState,
    PublicMatchState,
    SkillCommand,
    SkillPhase,
    WorldPose,
)
from robocup_core.robot.authority import SingleSourceAuthority
from robocup_core.robot.executor import SkillExecutor
from robocup_core.robot.gates import AllowAllGate
from robocup_core.robot.gateway import RobotGateway
from robocup_core.robot.skill_registry import default_skill_registry
from robocup_core.testing import ScriptedPilot

DECIMATION = 10  # 50 Hz policy on a 500 Hz physics loop


@pytest.fixture(scope="module")
def plant(t2_asset) -> MujocoPlant:
    return MujocoPlant(t2_asset, robot_id="blue_1")


@pytest.fixture(scope="module")
def packs(t2_asset):
    return default_skill_registry().build(t2_asset, backend=BackendKind.MUJOCO, device="cpu")


@pytest.fixture
def loop(plant, packs, t2_asset, capability_factory):
    for pack in packs.values():
        pack.reset()
    plant.reset()
    capabilities = capability_factory()
    provider = MujocoSensorProvider(
        plant, match=PublicMatchState(phase=MatchPhase.PLAY, can_act=True)
    )
    authority = SingleSourceAuthority(capabilities, lease_timeout_s=30.0)
    executor = SkillExecutor(capabilities=capabilities, packs=packs, gate=AllowAllGate())
    gateway = RobotGateway(
        plant=plant,
        sensors=provider,
        capabilities=capabilities,
        authority=authority,
        executor=executor,
    )
    pilot = ScriptedPilot("human:test", PilotKind.HUMAN)
    assert gateway.claim(pilot, force=True) is True
    return {"gateway": gateway, "plant": plant, "pilot": pilot, "provider": provider}


def drive(loop, ticks: int, command_builder=None) -> None:
    for index in range(ticks):
        if command_builder is not None:
            loop["pilot"].push_command(command_builder(index))
        loop["gateway"].tick()
        loop["plant"].step(DECIMATION)


def test_plant_reads_t2_proprio(plant, t2_asset):
    proprio = plant.read_proprio()
    assert proprio.dof_count == t2_asset.dof_count
    assert np.isfinite(proprio.dof_pos).all()
    assert proprio.upright_cos > 0.99
    assert abs(proprio.base_yaw) < 1e-6
    assert proprio.world_pose is not None
    assert plant.base_height() == pytest.approx(t2_asset.profile.reset_base_height, abs=1e-6)


def test_hold_keeps_the_robot_standing(loop, t2_asset):
    drive(loop, 100)
    proprio = loop["plant"].read_proprio()
    assert proprio.upright_cos > 0.95
    assert loop["plant"].base_height() > 0.9
    receipt = loop["gateway"].latest_receipt
    assert receipt is not None and receipt.skill == "hold"
    assert receipt.reason == "holding:balance"
    assert loop["gateway"].active_skill == "hold"


def test_walk_can_turn_head_without_requesting_body_motion(loop):
    drive(loop, 65, lambda i: SkillCommand("walk", i + 1, {"head_yaw": 0.5, "head_pitch": -0.2}))
    proprio = loop["plant"].read_proprio()
    assert proprio.head_yaw == pytest.approx(0.5, abs=0.1)
    assert proprio.head_pitch == pytest.approx(-0.2, abs=0.1)
    receipt = loop["gateway"].latest_receipt
    assert [receipt.metrics[axis] for axis in ("vx", "vy", "vtheta")] == [0, 0, 0]


def test_walk_moves_the_robot_forward(loop):
    plant = loop["plant"]
    # A pilot re-issues a streaming command every control tick (gamepad / BT).
    drive(loop, 100, lambda i: SkillCommand("walk", i + 1, {"vx": 0.5, "vy": 0.0, "vtheta": 0.0}))
    proprio = plant.read_proprio()
    assert proprio.upright_cos > 0.8
    assert proprio.world_pose is not None
    assert proprio.world_pose.x > 0.6
    assert abs(proprio.world_pose.y) < 0.6


def test_referee_reset_places_the_body(plant):
    plant.referee_reset(WorldPose(x=1.5, y=-2.0, yaw=0.5))
    proprio = plant.read_proprio()
    assert proprio.world_pose is not None
    assert proprio.world_pose.x == pytest.approx(1.5, abs=1e-6)
    assert proprio.world_pose.y == pytest.approx(-2.0, abs=1e-6)
    assert proprio.base_yaw == pytest.approx(0.5, abs=1e-6)


def test_t2_shoot_effort_clip_is_supported(plant, t2_asset):
    """MuJoCo 4 backend owns the released shoot torque/velocity envelope."""

    assert "t2_shoot_dynamic" in plant.supported_effort_clips
    command = JointTarget(
        q_des=np.zeros(t2_asset.dof_count), effort_clip="t2_shoot_dynamic"
    )
    plant.apply_command(command)
    plant.apply_control()
    ctrl = plant.data.ctrl[plant._actuator_ids]
    assert np.isfinite(ctrl).all()
    assert np.all(ctrl <= plant._ctrl_high + 1e-9)
    assert np.all(ctrl >= plant._ctrl_low - 1e-9)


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


def test_unknown_effort_clip_is_rejected_on_a_plain_plant(t1_asset):
    """Only the T2 plant advertises the shoot envelope; others reject it."""

    plain = MujocoPlant(t1_asset, robot_id="t1")
    assert "t2_shoot_dynamic" not in plain.supported_effort_clips
    with pytest.raises(ValueError, match="unsupported effort_clip"):
        plain.apply_command(
            JointTarget(
                q_des=np.zeros(t1_asset.dof_count), effort_clip="t2_shoot_dynamic"
            )
        )


def test_high_level_passthrough_is_not_a_simulator_feature(plant):
    with pytest.raises(NotImplementedError, match="high-level passthrough"):
        plant.apply_command(HighLevelPassthrough(api="booster.move", params={}))


def test_seat_observation_hides_the_ball_without_a_ball_body(loop):
    observation = loop["provider"].observe("blue_1", loop["plant"].read_proprio())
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
