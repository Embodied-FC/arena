"""Camera perception tests: projection, occlusion and how it gates skills."""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

pytest.importorskip("mujoco", reason="camera perception requires mujoco")
pytest.importorskip("torch", reason="T2 policy bundle requires torch")

from robocup_core.backends.mujoco import CameraPerception, MujocoScene, SceneSensorProvider
from robocup_core.contracts import (
    BackendKind,
    BallSource,
    MatchPhase,
    PilotKind,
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


def build_scene(t2_asset, *, ball=(2.0, 0.0, 0.11), other=None) -> MujocoScene:
    scene = MujocoScene()
    scene.add_robot(t2_asset, robot_id="blue_1", team_id=1, pose=WorldPose(0.0, 0.0, 0.0))
    if other is not None:
        scene.add_robot(t2_asset, robot_id="red_1", team_id=2, pose=WorldPose(*other))
    scene.add_ball(position=ball)
    return scene.build()


@pytest.fixture(scope="module")
def clear_scene(t2_asset) -> MujocoScene:
    return build_scene(t2_asset, ball=(2.0, 0.0, 0.11), other=(3.0, 0.0, 0.0))


@pytest.fixture(scope="module")
def occluded_scene(t2_asset) -> MujocoScene:
    # Deliberately close placement: it keeps the occluder inside the ray from
    # the lens to the ball, which is what this test exercises.
    return build_scene(t2_asset, ball=(2.0, 0.0, 0.11), other=(0.55, 0.0, 0.0))


def test_ball_in_view_comes_from_the_camera(clear_scene):
    perception = CameraPerception(clear_scene)
    proprio = clear_scene.plant("blue_1").read_proprio()
    ball = perception.ball("blue_1", proprio)
    assert ball.visible is True
    assert ball.source is BallSource.CAMERA
    assert ball.position_robot == pytest.approx((2.0, 0.0), abs=0.05)
    plant = clear_scene.plant("blue_1")
    lens = plant.binding.camera_site_id
    world = plant.data.site_xpos[lens] + plant.data.site_xmat[lens].reshape(3, 3) @ ball.position_camera_flu
    assert world == pytest.approx((2.0, 0.0, 0.11))


def test_ball_behind_the_robot_is_not_visible(t2_asset):
    scene = build_scene(t2_asset, ball=(-2.0, 0.0, 0.11))
    perception = CameraPerception(scene)
    proprio = scene.plant("blue_1").read_proprio()
    ball = perception.ball("blue_1", proprio)
    assert ball.visible is False
    assert ball.source is BallSource.NONE
    assert ball.position_camera_flu is None


def test_ball_beyond_range_is_not_visible(t2_asset):
    scene = build_scene(t2_asset, ball=(30.0, 0.0, 0.11))
    perception = CameraPerception(scene, max_range_m=16.0)
    proprio = scene.plant("blue_1").read_proprio()
    assert perception.ball("blue_1", proprio).visible is False


def test_occluding_robot_hides_the_ball(occluded_scene):
    perception = CameraPerception(occluded_scene)
    proprio = occluded_scene.plant("blue_1").read_proprio()
    ball = perception.ball("blue_1", proprio)
    assert ball.visible is False
    assert ball.position_camera_flu is None


def test_robot_visibility_follows_the_camera(clear_scene):
    perception = CameraPerception(clear_scene)
    assert perception.visible_robot_ids("blue_1") == ("red_1",)
    # red faces +x with blue behind it.
    assert perception.visible_robot_ids("red_1") == ()


def test_provider_reports_only_what_the_camera_sees(clear_scene, occluded_scene):
    camera = CameraPerception(clear_scene)
    provider = SceneSensorProvider(clear_scene, perception=camera)
    blue = provider.observe("blue_1", clear_scene.plant("blue_1").read_proprio())
    assert blue.ball.visible is True
    assert {player.robot_id for player in blue.players} == {"red_1"}

    blocked = SceneSensorProvider(occluded_scene, perception=CameraPerception(occluded_scene))
    blue_blocked = blocked.observe("blue_1", occluded_scene.plant("blue_1").read_proprio())
    assert blue_blocked.ball.visible is False
    assert {player.robot_id for player in blue_blocked.players} == {"red_1"}


def _gateway(scene, t2_asset, capability_factory):
    packs = default_skill_registry().build(t2_asset, backend=BackendKind.MUJOCO, device="cpu")
    capabilities = capability_factory()
    provider = SceneSensorProvider(
        scene,
        perception=CameraPerception(scene),
        match=PublicMatchState(phase=MatchPhase.PLAY, can_act=True),
    )
    authority = SingleSourceAuthority(capabilities, lease_timeout_s=30.0)
    executor = SkillExecutor(capabilities=capabilities, packs=packs, gate=AllowAllGate())
    gateway = RobotGateway(
        plant=scene.plant("blue_1"),
        sensors=provider,
        capabilities=capabilities,
        authority=authority,
        executor=executor,
    )
    pilot = ScriptedPilot("test:blue_1", PilotKind.SCRIPTED)
    assert gateway.claim(pilot, force=True) is True
    return gateway, pilot


def test_shoot_is_gated_by_what_the_robot_can_see(clear_scene, occluded_scene, t2_asset, capability_factory):
    visible_gateway, visible_pilot = _gateway(clear_scene, t2_asset, capability_factory)
    visible_pilot.push_command(
        SkillCommand("shoot", 1, {"heading_world": 0.0, "speed": 6.0, "duration_s": 0.2})
    )
    visible_gateway.tick()
    assert visible_gateway.active_skill == "shoot"

    blocked_gateway, blocked_pilot = _gateway(occluded_scene, t2_asset, capability_factory)
    blocked_pilot.push_command(
        SkillCommand("shoot", 1, {"heading_world": 0.0, "speed": 6.0, "duration_s": 0.2})
    )
    blocked_gateway.tick()
    receipt = blocked_gateway.latest_receipt
    assert receipt is not None
    assert receipt.phase is SkillPhase.REJECTED
    assert receipt.reason == "ball_not_visible"
    assert blocked_gateway.active_skill == "hold"
