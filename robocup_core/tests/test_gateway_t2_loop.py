"""End-to-end single-robot loop with the real T2 policy bundle.

This is the stage-1 acceptance test: a pilot claims the seat, walks, shoots and
recovers, and every transition is visible through one receipt stream.  It loads
the released T2 TorchScript/Eigen weights, so it is the test that would catch a
broken asset path or a policy-input regression.
"""

from __future__ import annotations

import os

import numpy as np
import pytest

os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

pytest.importorskip("torch", reason="T2 policy bundle requires torch")

from robocup_core.contracts import (
    BackendKind,
    BallObservation,
    BallSource,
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
def t2_packs(t2_asset):
    return default_skill_registry().build(t2_asset, backend=BackendKind.MUJOCO, device="cpu")


@pytest.fixture
def loop(t2_asset, capability_factory, t2_packs):
    for pack in t2_packs.values():
        pack.reset()
    capabilities = capability_factory()
    plant = FakePlant(t2_asset.profile)
    provider = ScriptedSensorProvider(
        ball=BallObservation(visible=True, position_robot=(0.8, 0.0), confidence=1.0, source=BallSource.CAMERA),
        match=PublicMatchState(phase=MatchPhase.PLAY, can_act=True),
    )
    authority = SingleSourceAuthority(capabilities, lease_timeout_s=30.0)
    executor = SkillExecutor(capabilities=capabilities, packs=t2_packs, gate=AllowAllGate())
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


def test_walk_emits_a_full_body_joint_target(loop, t2_asset):
    gateway, plant, pilot = loop["gateway"], loop["plant"], loop["pilot"]
    pilot.push_command(SkillCommand("walk", 1, {"vx": 0.4, "vy": 0.0, "vtheta": 0.0}))
    for _ in range(3):
        plant.advance(0.02)
        gateway.tick()

    assert gateway.active_skill == "walk"
    command = plant.commands[-1]
    assert isinstance(command, JointTarget)
    assert command.q_des.shape == (t2_asset.dof_count,)
    assert np.isfinite(command.q_des).all()
    assert command.kp is not None and command.kd is not None
    receipt = gateway.latest_receipt
    assert receipt is not None and receipt.skill == "walk"
    assert receipt.phase is SkillPhase.RUNNING


def test_streaming_walk_survives_without_new_commands(loop):
    gateway, plant, pilot = loop["gateway"], loop["plant"], loop["pilot"]
    pilot.push_command(SkillCommand("walk", 1, {"vx": 0.3}))
    plant.advance(0.02)
    gateway.tick()
    for _ in range(5):
        plant.advance(0.02)
        gateway.tick()
    assert gateway.active_skill == "walk"


def test_shoot_runs_as_a_task_and_reports_completion(loop):
    gateway, plant, pilot = loop["gateway"], loop["plant"], loop["pilot"]
    pilot.push_command(
        SkillCommand("shoot", 2, {"heading_world": 0.0, "speed": 6.0, "duration_s": 0.2})
    )
    plant.advance(0.02)
    gateway.tick()
    assert gateway.active_skill == "shoot"
    assert isinstance(plant.commands[-1], JointTarget)

    for _ in range(20):
        plant.advance(0.02)
        gateway.tick()
    receipt = gateway.latest_receipt
    assert receipt is not None
    assert receipt.skill == "shoot"
    assert receipt.phase is SkillPhase.SUCCEEDED
    assert gateway.control_frame.step_receipt.skill == "hold"


def test_shoot_step_exposes_controller_world_direction_and_foot(loop):
    gateway, plant, pilot = loop["gateway"], loop["plant"], loop["pilot"]
    pilot.push_command(SkillCommand("shoot", 6, {"heading_robot": .25, "preferred_foot": 2}))
    for yaw in (1., -.8):
        plant.base_yaw = yaw
        plant.advance(.02)
        gateway.tick()
        metrics = gateway.control_frame.step_receipt.metrics
        assert metrics["heading_world"] == pytest.approx(yaw + .25)
        assert metrics["speed"] == 6 and metrics["foot"] == 2


def test_held_shot_updates_direction_and_speed_then_hands_back_to_walk(loop, t2_packs):
    gateway, plant, pilot = loop["gateway"], loop["plant"], loop["pilot"]

    def send(skill, seq, params):
        pilot.push_command(SkillCommand(skill, seq, params))
        plant.advance(0.02)
        gateway.tick()

    send("shoot_stream", 1, {"heading_world": 0.0, "speed": 2.5})
    assert gateway.active_skill == "shoot_stream"
    policy = t2_packs["shoot_stream"].controller.runtime.shoot
    assert policy.target_speed == 2.5
    steps = policy.count
    send("shoot_stream", 2, {"heading_world": 0.7, "speed": 8.0})
    assert policy.target_yaw_world == pytest.approx(0.7)
    assert gateway.control_frame.step_receipt.metrics["heading_world"] == pytest.approx(.7)
    assert policy.target_speed == 8.0
    assert policy.count == steps + 1
    send("walk", 3, {"vx": 0.2})
    assert gateway.active_skill == "walk"
    assert plant.commands[-1].effort_clip == "default"

    send("shoot_stream", 4, {"heading_world": 0.0, "speed": 2.5})
    for _ in range(16):
        plant.advance(0.02)
        gateway.tick()
    assert gateway.active_skill == "hold"

    loop["provider"].set_ball(BallObservation(visible=False))
    send("shoot_stream", 5, {"heading_world": 0.0, "speed": 9.0})
    assert gateway.active_skill != "shoot_stream"
    assert gateway.latest_receipt.reason == "ball_not_visible"


def test_fall_triggers_get_up_and_returns_to_normal_control(loop, t2_packs):
    gateway, plant, pilot = loop["gateway"], loop["plant"], loop["pilot"]
    pilot.push_command(SkillCommand("walk", 1, {"vx": 0.3}))
    plant.advance(0.02)
    gateway.tick()

    plant.set_fallen()
    for _ in range(12):
        plant.advance(0.02)
        gateway.tick()
    assert gateway.active_skill == "get_up"
    receipt = gateway.latest_receipt
    assert receipt is not None and receipt.skill == "get_up"

    # The fake plant is kinematic and never actually stands up, so the real
    # get-up policy must report failure rather than a fake success.
    for _ in range(500):
        plant.advance(0.02)
        gateway.tick()
        receipt = gateway.latest_receipt
        if receipt is not None and receipt.skill == "get_up" and receipt.phase.terminal:
            break
    receipt = gateway.latest_receipt
    assert receipt is not None
    assert receipt.phase is SkillPhase.FAILED
    assert receipt.reason in {"still_not_upright", "recovery_timeout"}
    runtime = t2_packs["walk"].controller.runtime
    assert runtime.walk_count > 1
    plant.advance(.02)
    gateway.tick()
    # The first zero-velocity BalancedHold tick starts a new walk history.
    assert gateway.control_frame.executing.skill == "hold"
    assert runtime.walk_count == 1
    assert gateway.control_frame.recovery["failure"] == receipt.reason


def test_shoot_uses_the_released_shoot_gains(loop, t2_asset):
    """The shoot joints must run on THUShoot gains, not the walk gains."""

    from t2_motion.policies.t2_policy import SHOOT_KD, SHOOT_KP

    gateway, plant, pilot = loop["gateway"], loop["plant"], loop["pilot"]
    pilot.push_command(
        SkillCommand("shoot", 3, {"heading_world": 0.0, "speed": 6.0, "duration_s": 0.2})
    )
    plant.advance(0.02)
    gateway.tick()
    command = plant.commands[-1]
    assert isinstance(command, JointTarget)
    assert command.effort_clip == "t2_shoot_dynamic"
    indices = np.asarray((0, 1, *t2_asset.profile.policy_joint_indices), dtype=np.int64)
    assert command.kp is not None and command.kd is not None
    assert command.kp[indices] == pytest.approx(SHOOT_KP)
    assert command.kd[indices] == pytest.approx(SHOOT_KD)
    # Non-shoot joints keep their asset gains.
    other = np.setdiff1d(np.arange(t2_asset.dof_count), indices)
    assert command.kp[other] == pytest.approx(np.asarray(t2_asset.profile.kp)[other])


def test_control_authority_survives_a_takeover(loop):
    gateway, pilot = loop["gateway"], loop["pilot"]
    other = ScriptedPilot("agent:qwen", PilotKind.LLM_AGENT)
    assert gateway.claim(other) is False
    assert gateway.claim(other, force=True) is True
    assert pilot.released_reason == "preempted"
    assert gateway.active_pilot is not None
    assert gateway.active_pilot.pilot_id == "agent:qwen"
    assert gateway.release("agent:qwen", "test_done") is True
    assert gateway.active_pilot is None
