"""Real-robot backend tests with a loopback transport (no hardware)."""

from __future__ import annotations

import os

import numpy as np
import pytest

os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

from robocup_core.backends.real import FakeRobotTransport, RealPlant
from robocup_core.contracts import (
    BackendKind,
    HighLevelPassthrough,
    JointTarget,
    MatchPhase,
    PilotKind,
    PublicMatchState,
    SkillCommand,
    WorldPose,
)
from robocup_core.robot.authority import SingleSourceAuthority
from robocup_core.robot.executor import SkillExecutor
from robocup_core.robot.gates import AllowAllGate
from robocup_core.robot.gateway import RobotGateway
from robocup_core.robot.sensors.providers import ScriptedSensorProvider
from robocup_core.robot.skill_registry import default_skill_registry
from robocup_core.testing import ScriptedPilot


@pytest.fixture
def transport(t2_asset) -> FakeRobotTransport:
    transport = FakeRobotTransport(t2_asset.dof_count)
    transport.set_state(np.asarray(t2_asset.profile.default_joint_positions))
    return transport


@pytest.fixture
def plant(t2_asset, transport) -> RealPlant:
    return RealPlant(t2_asset, transport, robot_id="blue_1")


def test_read_proprio_matches_the_asset(plant, t2_asset):
    proprio = plant.read_proprio()
    assert proprio.dof_count == t2_asset.dof_count
    assert proprio.upright_cos == pytest.approx(1.0)
    assert proprio.base_yaw == pytest.approx(0.0)
    assert np.isfinite(proprio.dof_pos).all()


def test_joint_target_becomes_a_firmware_command(plant, transport, t2_asset):
    target = np.asarray(t2_asset.profile.default_joint_positions, dtype=np.float64) + 0.1
    plant.apply_command(JointTarget(q_des=target))
    assert len(transport.commands) == 1
    frame = transport.commands[-1]
    assert frame.q_des == pytest.approx(target)
    assert frame.kp == pytest.approx(np.asarray(t2_asset.profile.kp))
    assert frame.kd == pytest.approx(np.asarray(t2_asset.profile.kd))


def test_wrong_joint_count_is_rejected(plant):
    with pytest.raises(ValueError, match="joints"):
        plant.apply_command(JointTarget(q_des=np.zeros(3)))


def test_firmware_effort_envelope_is_enforced(plant, t2_asset):
    assert plant.supported_effort_clips == ("default",)
    with pytest.raises(ValueError, match="effort_clip"):
        plant.apply_command(
            JointTarget(
                q_des=np.zeros(t2_asset.dof_count), effort_clip="t2_shoot_dynamic"
            )
        )


def test_high_level_passthrough_requires_a_high_cmd_plant(plant):
    with pytest.raises(ValueError, match="REAL_HIGHCMD"):
        plant.apply_command(HighLevelPassthrough(api="booster.move", params={"vx": 0.3}))


def test_high_cmd_plant_accepts_passthrough_and_rejects_joints(t2_asset):
    transport = FakeRobotTransport(t2_asset.dof_count)
    transport.set_state(np.asarray(t2_asset.profile.default_joint_positions))
    high_cmd = RealPlant(
        t2_asset, transport, robot_id="blue_2", backend_kind=BackendKind.REAL_HIGHCMD
    )
    high_cmd.apply_command(HighLevelPassthrough(api="booster.get_up", params={}))
    assert transport.high_level_calls == [("booster.get_up", {})]
    with pytest.raises(ValueError, match="firmware owns balance"):
        high_cmd.apply_command(JointTarget(q_des=np.zeros(t2_asset.dof_count)))


def test_referee_cannot_teleport_a_physical_robot(plant):
    with pytest.raises(NotImplementedError, match="not teleported"):
        plant.referee_reset(WorldPose(1.0, 2.0, 0.0))


def test_transport_must_be_connected(t2_asset):
    transport = FakeRobotTransport(t2_asset.dof_count)
    transport.set_state(np.asarray(t2_asset.profile.default_joint_positions))
    with pytest.raises(RuntimeError, match="not connected"):
        transport.read_state()


def test_gateway_loop_on_a_loopback_robot(plant, transport, t2_asset, capability_factory):
    capabilities = capability_factory(
        backend=BackendKind.REAL_LOWCMD, backend_name="real_lowcmd", robot_id="blue_1"
    )
    packs = default_skill_registry().build(
        t2_asset, backend=BackendKind.REAL_LOWCMD, device="cpu"
    )
    provider = ScriptedSensorProvider(match=PublicMatchState(phase=MatchPhase.PLAY, can_act=True))
    gateway = RobotGateway(
        plant=plant,
        sensors=provider,
        capabilities=capabilities,
        authority=SingleSourceAuthority(capabilities, lease_timeout_s=30.0),
        executor=SkillExecutor(capabilities=capabilities, packs=packs, gate=AllowAllGate()),
    )
    pilot = ScriptedPilot("test:real", PilotKind.SCRIPTED)
    assert gateway.claim(pilot, force=True) is True
    pilot.push_command(SkillCommand("hold", 1, {}))

    for _ in range(50):
        gateway.tick()
        transport.step()

    receipt = gateway.latest_receipt
    assert receipt is not None and receipt.skill == "hold"
    assert len(transport.commands) >= 50
    proprio = plant.read_proprio()
    assert proprio.upright_cos == pytest.approx(1.0)
    assert np.isfinite(proprio.dof_pos).all()
    assert gateway.active_skill == "hold"
