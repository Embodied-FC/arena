"""T1 motion packs: released policies behind the same skill contract as T2."""

from __future__ import annotations

import os

import numpy as np
import pytest

os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

pytest.importorskip("torch", reason="T1 policies are TorchScript modules")

from robocup_core.contracts import (
    BallObservation,
    BackendKind,
    JointTarget,
    MatchPhase,
    PilotKind,
    PublicMatchState,
    SkillCommand,
    SkillPhase,
)
from robocup_core.robot.authority import SingleSourceAuthority
from robocup_core.robot.executor import SkillExecutor
from robocup_core.robot.gates import AllowAllGate
from robocup_core.robot.gateway import RobotGateway
from robocup_core.robot.sensors.providers import ScriptedSensorProvider
from robocup_core.robot.skill_registry import default_skill_registry
from robocup_core.testing import FakePlant, ScriptedPilot


@pytest.fixture(scope="module")
def t1_packs(t1_asset):
    return default_skill_registry().build(t1_asset, backend=BackendKind.MUJOCO, device="cpu")


def make_seat(t1_asset, capability_factory, t1_packs, *, ball: BallObservation | None = None):
    for pack in t1_packs.values():
        pack.reset()
    capabilities = capability_factory(t1_asset, robot_id="t1")
    plant = FakePlant(t1_asset.profile, robot_id="t1")
    gateway = RobotGateway(
        plant=plant,
        sensors=ScriptedSensorProvider(
            ball=ball or BallObservation(),
            match=PublicMatchState(phase=MatchPhase.PLAY, can_act=True),
        ),
        capabilities=capabilities,
        authority=SingleSourceAuthority(capabilities, lease_timeout_s=30.0),
        executor=SkillExecutor(capabilities=capabilities, packs=t1_packs, gate=AllowAllGate()),
    )
    pilot = ScriptedPilot("t1:test", PilotKind.SCRIPTED)
    assert gateway.claim(pilot, force=True)
    return gateway, plant, pilot


def test_t1_walk_pack_emits_a_target(t1_asset, capability_factory, t1_packs):
    gateway, plant, pilot = make_seat(t1_asset, capability_factory, t1_packs)
    pilot.push_command(SkillCommand("walk", 1, {"vx": 0.3}))
    plant.advance(0.02)
    gateway.tick()

    assert gateway.active_skill == "walk"
    command = plant.commands[-1]
    assert isinstance(command, JointTarget)
    assert command.q_des.shape == (t1_asset.dof_count,)
    assert np.isfinite(command.q_des).all()
    receipt = gateway.latest_receipt
    assert receipt is not None and receipt.skill == "walk"


def test_t1_walk_rejects_out_of_envelope(t1_asset, capability_factory, t1_packs):
    gateway, plant, pilot = make_seat(t1_asset, capability_factory, t1_packs)
    pilot.push_command(SkillCommand("walk", 1, {"vx": 9.0}))
    plant.advance(0.02)
    gateway.tick()
    receipt = gateway.latest_receipt
    assert receipt is not None
    assert receipt.phase is SkillPhase.REJECTED
    assert "invalid_params" in receipt.reason


def test_t1_dribble_pack_runs(t1_asset, capability_factory, t1_packs):
    ball = BallObservation(visible=True, position_robot=(0.4, 0.0), confidence=1.0)
    gateway, plant, pilot = make_seat(t1_asset, capability_factory, t1_packs, ball=ball)
    pilot.push_command(SkillCommand("dribble", 1, {"heading_world": 0.0, "speed": 0.4}))
    plant.advance(0.02)
    gateway.tick()
    assert gateway.active_skill == "dribble"
    command = plant.commands[-1]
    assert isinstance(command, JointTarget)
    assert command.q_des.shape == (t1_asset.dof_count,)


def test_t1_pass_completes_after_its_budget(t1_asset, capability_factory, t1_packs):
    ball = BallObservation(visible=True, position_robot=(0.5, 0.1), confidence=1.0)
    gateway, plant, pilot = make_seat(t1_asset, capability_factory, t1_packs, ball=ball)
    pilot.push_command(
        SkillCommand("pass", 1, {"heading_world": 0.2, "speed": 1.5, "duration_s": 0.2})
    )
    receipt = None
    for _ in range(30):
        plant.advance(0.02)
        gateway.tick()
        receipt = gateway.latest_receipt
        if receipt is not None and receipt.skill == "pass" and receipt.phase.terminal:
            break
    assert receipt is not None
    assert receipt.skill == "pass"
    assert receipt.phase is SkillPhase.SUCCEEDED


def test_t1_walk_moves_in_mujoco(t1_asset, capability_factory, t1_packs):
    pytest.importorskip("mujoco", reason="T1 physics requires mujoco")
    from robocup_core.backends.mujoco import MujocoPlant

    for pack in t1_packs.values():
        pack.reset()
    capabilities = capability_factory(t1_asset, robot_id="t1")
    plant = MujocoPlant(t1_asset, robot_id="t1")
    gateway = RobotGateway(
        plant=plant,
        sensors=ScriptedSensorProvider(match=PublicMatchState(phase=MatchPhase.PLAY, can_act=True)),
        capabilities=capabilities,
        authority=SingleSourceAuthority(capabilities, lease_timeout_s=60.0),
        executor=SkillExecutor(capabilities=capabilities, packs=t1_packs, gate=AllowAllGate()),
    )
    pilot = ScriptedPilot("t1:test", PilotKind.SCRIPTED)
    assert gateway.claim(pilot, force=True)

    start_x = plant.read_proprio().world_pose.x
    for index in range(100):
        pilot.push_command(SkillCommand("walk", index + 1, {"vx": 0.3}))
        gateway.tick()
        plant.step(10)
    proprio = plant.read_proprio()
    assert gateway.active_skill == "walk"
    assert proprio.world_pose.x - start_x > 0.2
    assert proprio.upright_cos > 0.6
