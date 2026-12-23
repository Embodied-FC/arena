"""Chase skill tests: planner logic on a fake body, physics on a real scene."""

from __future__ import annotations

import os

import numpy as np
import pytest

os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

pytest.importorskip("torch", reason="chase uses the walk policy")

from robocup_core.contracts import (
    BackendKind,
    BallObservation,
    BallSource,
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
def seat_packs(t2_asset):
    return default_skill_registry().build(t2_asset, backend=BackendKind.MUJOCO, device="cpu")


@pytest.fixture
def fake_seat(t2_asset, capability_factory, seat_packs):
    def build(ball: BallObservation):
        for pack in seat_packs.values():
            pack.reset()
        plant = FakePlant(t2_asset.profile)
        capabilities = capability_factory()
        provider = ScriptedSensorProvider(
            ball=ball, match=PublicMatchState(phase=MatchPhase.PLAY, can_act=True)
        )
        gateway = RobotGateway(
            plant=plant,
            sensors=provider,
            capabilities=capabilities,
            authority=SingleSourceAuthority(capabilities, lease_timeout_s=30.0),
            executor=SkillExecutor(capabilities=capabilities, packs=seat_packs, gate=AllowAllGate()),
        )
        pilot = ScriptedPilot("test:chase", PilotKind.SCRIPTED)
        assert gateway.claim(pilot, force=True)
        return gateway, plant, pilot

    return build


def visible_ball(x: float, y: float = 0.0) -> BallObservation:
    return BallObservation(visible=True, position_robot=(x, y), confidence=1.0, source=BallSource.CAMERA)


def test_chase_emits_a_walk_joint_target(fake_seat):
    gateway, plant, pilot = fake_seat(visible_ball(2.0))
    pilot.push_command(SkillCommand("chase", 1, {}))
    plant.advance(0.02)
    gateway.tick()

    assert gateway.active_skill == "chase"
    command = plant.commands[-1]
    assert hasattr(command, "q_des") and command.q_des.shape == (plant.dof_count,)
    receipt = gateway.latest_receipt
    assert receipt is not None and receipt.skill == "chase"
    assert receipt.phase is SkillPhase.RUNNING
    assert receipt.metrics["vx"] > 0.0  # ball is straight ahead


def test_chase_succeeds_when_the_ball_is_in_kick_range(fake_seat):
    gateway, plant, pilot = fake_seat(visible_ball(0.2))
    pilot.push_command(SkillCommand("chase", 1, {}))
    plant.advance(0.02)
    gateway.tick()
    receipt = gateway.latest_receipt
    assert receipt is not None
    assert receipt.phase is SkillPhase.SUCCEEDED
    assert receipt.reason == "in_kick_range"


def test_chase_without_a_visible_ball_is_rejected(fake_seat):
    gateway, plant, pilot = fake_seat(BallObservation())
    pilot.push_command(SkillCommand("chase", 1, {}))
    plant.advance(0.02)
    gateway.tick()
    receipt = gateway.latest_receipt
    assert receipt is not None
    assert receipt.phase is SkillPhase.REJECTED
    assert receipt.reason == "ball_not_visible"


def test_world_waypoint_uses_chase_without_a_visible_ball(fake_seat):
    gateway, plant, pilot = fake_seat(BallObservation())
    plant.x, plant.y, plant.base_yaw = 4.0, -2.0, np.pi / 2
    pilot.push_command(SkillCommand("chase", 1, {"target_x": 4.0, "target_y": -1.1}))
    plant.advance(0.02)
    gateway.tick()
    assert gateway.active_skill == "chase"
    receipt = gateway.latest_receipt
    assert (receipt.phase, receipt.reason) == (SkillPhase.RUNNING, "moving_to_target")
    assert receipt.metrics["vx"] == pytest.approx(0.81)
    assert receipt.metrics["vy"] == pytest.approx(0.0)

    pilot.push_command(SkillCommand("chase", 2, {"target_x": 4.0, "target_y": -1.5}))
    plant.advance(0.02)
    gateway.tick()
    assert gateway.latest_receipt.seq == 2
    plant.y = -1.48
    plant.advance(0.02)
    gateway.tick()
    receipt = gateway.latest_receipt
    assert (receipt.seq, receipt.phase, receipt.reason) == (2, SkillPhase.SUCCEEDED, "arrived")

    pilot.push_command(SkillCommand("chase", 3, {}))
    plant.advance(0.02)
    gateway.tick()
    assert (gateway.latest_receipt.seq, gateway.latest_receipt.reason) == (3, "ball_not_visible")


def test_far_waypoint_retarget_runs_the_actor_immediately(fake_seat, seat_packs, monkeypatch):
    targets = []

    class Actor:
        def infer(self, state, history, previous):
            targets.append(tuple(history[-1, :3]))
            return 0.5, 0.0, float(np.sign(history[-1, 1]))

    gateway, plant, pilot = fake_seat(BallObservation())
    monkeypatch.setattr(seat_packs["chase"].controller, "_actor_checked", True)
    monkeypatch.setattr(seat_packs["chase"].controller, "_actor", Actor())
    for seq, y in ((1, 1.0), (2, -1.0)):
        pilot.push_command(SkillCommand("chase", seq, {"target_x": 3.0, "target_y": y}))
        plant.advance(0.02)
        gateway.tick()
        receipt = gateway.latest_receipt
        assert (receipt.seq, receipt.metrics["vtheta"]) == (seq, y)
    assert targets == [(3.0, 1.0, 1.0), (3.0, -1.0, 1.0)]


@pytest.mark.parametrize(
    ("params", "error"),
    [({"target_x": 1.0}, "target_y"), ({"target_x": 10**400, "target_y": 0.0}, "must be finite")],
)
def test_world_waypoint_rejects_invalid_coordinates(fake_seat, params, error):
    gateway, plant, pilot = fake_seat(BallObservation())
    pilot.push_command(SkillCommand("chase", 1, params))
    plant.advance(0.02)
    gateway.tick()
    assert gateway.latest_receipt.phase is SkillPhase.REJECTED
    assert error in gateway.latest_receipt.reason


def test_losing_the_ball_is_not_mistaken_for_reaching_it(fake_seat, monkeypatch):
    gateway, plant, pilot = fake_seat(visible_ball(0.4))
    pilot.push_command(SkillCommand("chase", 1, {}))
    gateway.tick()
    assert gateway.control_frame.step_receipt.metrics["vx"] > 0
    obs = gateway.observation
    provider = ScriptedSensorProvider(ball=BallObservation(), match=obs.match)
    monkeypatch.setattr(gateway, "_sensors", provider)
    plant.advance(0.02)
    gateway.tick()
    assert gateway.latest_receipt.phase is SkillPhase.RUNNING
    assert all(gateway.control_frame.step_receipt.metrics[k] == 0 for k in ("vx", "vy", "vtheta"))
    plant.advance(0.6)
    gateway.tick()
    assert gateway.latest_receipt.phase is SkillPhase.FAILED
    assert gateway.latest_receipt.reason == "ball_lost"


def test_chase_times_out_when_the_ball_never_arrives(fake_seat):
    gateway, plant, pilot = fake_seat(visible_ball(3.0))
    pilot.push_command(SkillCommand("chase", 1, {"max_seconds": 0.5}))
    for _ in range(60):
        plant.advance(0.02)
        gateway.tick()
        receipt = gateway.latest_receipt
        if receipt is not None and receipt.skill == "chase" and receipt.phase.terminal:
            break
    receipt = gateway.latest_receipt
    assert receipt is not None
    assert receipt.phase is SkillPhase.FAILED
    assert receipt.reason == "chase_timeout"


def test_chase_moves_the_real_robot_towards_the_ball(t2_asset, capability_factory, seat_packs):
    pytest.importorskip("mujoco", reason="physics chase requires mujoco")
    from robocup_core.backends.mujoco import MujocoScene, SceneSensorProvider
    from robocup_core.backends.mujoco.perception import CameraPerception
    from robocup_core.contracts import WorldPose

    for pack in seat_packs.values():
        pack.reset()
    scene = MujocoScene()
    scene.add_robot(t2_asset, robot_id="blue_1", team_id=1, pose=WorldPose(0.0, 0.0, 0.0))
    scene.add_ball(position=(3.0, 0.0, 0.11))
    scene.build()

    capabilities = capability_factory(robot_id="blue_1")
    provider = SceneSensorProvider(
        scene, match=PublicMatchState(phase=MatchPhase.PLAY, can_act=True), perception=CameraPerception(scene),
    )
    gateway = RobotGateway(
        plant=scene.plant("blue_1"),
        sensors=provider,
        capabilities=capabilities,
        authority=SingleSourceAuthority(capabilities, lease_timeout_s=60.0),
        executor=SkillExecutor(capabilities=capabilities, packs=seat_packs, gate=AllowAllGate()),
    )
    pilot = ScriptedPilot("test:chase", PilotKind.SCRIPTED)
    assert gateway.claim(pilot, force=True)
    pilot.push_command(SkillCommand("chase", 1, {"max_seconds": 30.0}))

    start_distance = float(np.linalg.norm(np.asarray(scene.ball_position()[:2])))
    for _ in range(225):
        gateway.tick()
        scene.step(10)
    end_distance = float(
        np.linalg.norm(
            np.asarray(scene.ball_position()[:2])
            - np.asarray([scene.robot_pose("blue_1").x, scene.robot_pose("blue_1").y])
        )
    )
    assert gateway.active_skill == "chase"
    assert scene.plant("blue_1").read_proprio().upright_cos > 0.8
    assert end_distance < start_distance - 0.3
