"""Multi-robot MuJoCo scene tests (MuJoCo 4 ``MjSpec``).

Proves that two seats share one physics world: both stand under their own
balance policy, each seat's observation is computed from the shared scene, and a
referee placement only moves the seat it names.
"""

from __future__ import annotations

import math
import os

import numpy as np
import pytest

os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

mujoco = pytest.importorskip("mujoco", reason="MuJoCo scene requires mujoco")
pytest.importorskip("torch", reason="T2 policy bundle requires torch")

from robocup_core.backends.mujoco import MujocoScene, SceneSensorProvider
from robocup_core.contracts import (
    BackendKind,
    MatchPhase,
    PilotKind,
    PublicMatchState,
    WorldPose,
)
from robocup_core.robot.authority import SingleSourceAuthority
from robocup_core.robot.executor import SkillExecutor
from robocup_core.robot.gates import AllowAllGate
from robocup_core.robot.gateway import RobotGateway
from robocup_core.robot.skill_registry import default_skill_registry
from robocup_core.testing import ScriptedPilot

DECIMATION = 10


@pytest.fixture(scope="module")
def scene(t2_asset) -> MujocoScene:
    builder = MujocoScene()
    builder.add_robot(t2_asset, robot_id="blue_1", team_id=1, pose=WorldPose(-1.0, 0.0, 0.0))
    builder.add_robot(t2_asset, robot_id="red_1", team_id=2, pose=WorldPose(1.0, 0.0, math.pi))
    builder.add_ball(position=(0.0, 0.0, 0.11))
    return builder.build()


@pytest.fixture
def seats(scene, t2_asset, capability_factory):
    scene.reset()
    gateways: dict[str, RobotGateway] = {}
    pilots: dict[str, ScriptedPilot] = {}
    match = PublicMatchState(phase=MatchPhase.PLAY, can_act=True)
    for robot_id in ("blue_1", "red_1"):
        packs = default_skill_registry().build(t2_asset, backend=BackendKind.MUJOCO, device="cpu")
        capabilities = capability_factory(robot_id=robot_id)
        provider = SceneSensorProvider(scene, match=match)
        authority = SingleSourceAuthority(capabilities, lease_timeout_s=60.0)
        executor = SkillExecutor(capabilities=capabilities, packs=packs, gate=AllowAllGate())
        gateway = RobotGateway(
            plant=scene.plant(robot_id),
            sensors=provider,
            capabilities=capabilities,
            authority=authority,
            executor=executor,
        )
        pilot = ScriptedPilot(f"test:{robot_id}", PilotKind.SCRIPTED)
        assert gateway.claim(pilot, force=True) is True
        gateways[robot_id] = gateway
        pilots[robot_id] = pilot
    return gateways, pilots


def test_scene_shares_one_physics_world(scene, t2_asset):
    assert set(scene.plants) == {"blue_1", "red_1"}
    assert scene.model.nq == 38 * 2 + 7  # two T2 free+31 joints, one free ball
    assert scene.model.nu == 62
    assert scene.ball_position() is not None
    assert scene.team_of("blue_1") == 1
    assert scene.team_of("red_1") == 2
    source = mujoco.MjSpec.from_file(str(t2_asset.model_path))
    source.dedup_assets()
    assert scene.model.nmesh == len(source.meshes)


def test_reset_places_every_body(scene):
    scene.reset()
    blue = scene.robot_pose("blue_1")
    red = scene.robot_pose("red_1")
    assert blue.x == pytest.approx(-1.0, abs=1e-6)
    assert red.x == pytest.approx(1.0, abs=1e-6)
    assert red.yaw == pytest.approx(math.pi, abs=1e-3)
    assert scene.ball_position() == pytest.approx((0.0, 0.0, 0.11), abs=1e-6)


def test_two_seats_hold_balance(scene, seats):
    gateways, _pilots = seats
    for _ in range(100):
        for gateway in gateways.values():
            gateway.tick()
        scene.step(DECIMATION)

    for robot_id in ("blue_1", "red_1"):
        proprio = scene.plant(robot_id).read_proprio()
        assert proprio.upright_cos > 0.9, robot_id
        assert scene.plant(robot_id).base_height() > 0.9, robot_id
        receipt = gateways[robot_id].latest_receipt
        assert receipt is not None and receipt.skill == "hold"


def test_each_seat_gets_its_own_observation(scene, seats):
    gateways, _pilots = seats
    for gateway in gateways.values():
        gateway.tick()

    blue = gateways["blue_1"].observation
    red = gateways["red_1"].observation
    assert blue is not None and red is not None
    assert blue.ball.visible and red.ball.visible
    # Ball sits between them: both see it ~1 m ahead in their own frame.
    assert blue.ball.position_robot == pytest.approx((1.0, 0.0), abs=0.05)
    assert red.ball.position_robot == pytest.approx((1.0, 0.0), abs=0.05)
    assert {player.robot_id for player in blue.players} == {"red_1"}
    assert {player.robot_id for player in red.players} == {"blue_1"}
    assert blue.players[0].team_id == 2


def test_ball_drop_settles_on_the_floor(scene):
    scene.reset()
    scene.place_ball((3.0, 3.0, 0.6))
    scene.step(600)
    position = scene.ball_position()
    assert position is not None
    assert position[2] == pytest.approx(0.11, abs=0.02)
    velocity = scene.ball_velocity()
    assert velocity is not None
    assert abs(velocity[2]) < 0.05
    assert all(np.isfinite(value) for value in position)


def test_ball_drag_refreshes_each_substep_and_clears_on_placement(scene):
    scene.reset()
    scene.place_ball((0.0, 3.0, 0.6), velocity=(0.3, 0.4, 1.0))
    drag = scene.data.xfrc_applied[scene.model.body("ball").id, :3]
    vx, vy = 0.3, 0.4

    def check_drag():
        nonlocal vx, vy
        speed = math.hypot(vx, vy)
        scale = -0.45 * (0.001 * 9.81 + 0.5 / (speed + 0.05) ** 0.43) / speed
        assert drag == pytest.approx((scale * vx, scale * vy, 0.0))
        vx, vy, _ = scene.ball_velocity()

    scene.step(3, after_step=check_drag)
    scene.place_ball((0.0, 3.0, 0.6), velocity=(1e-5, 0.0, 1.0))
    assert drag == pytest.approx((0.0, 0.0, 0.0))
    scene.step()
    assert drag == pytest.approx((0.0, 0.0, 0.0))


@pytest.mark.parametrize(("speed", "max_distance"), [(0.6, 0.5), (1.0, 1.3)])
def test_ball_rolling_on_turf_stops_nearby(scene, speed, max_distance):
    scene.reset()
    radius = scene.model.geom("ball_geom").size[0]
    scene.place_ball((0.0, 3.0, radius), velocity=(speed, 0.0, 0.0))
    address = scene.model.joint("ball_free").dofadr[0]
    # Start with rolling, not the transient sliding of a ball with zero spin.
    scene.data.qvel[address + 4] = speed / radius
    scene.step(round(3.0 / scene.model.opt.timestep))

    x, y, _ = scene.ball_position()
    vx, vy, _ = scene.ball_velocity()
    assert 0.0 < x < max_distance
    assert y == pytest.approx(3.0, abs=0.005)
    assert math.hypot(vx, vy) < 0.005


def test_referee_reset_moves_only_the_named_robot(scene):
    scene.reset()
    scene.reset({"blue_1": WorldPose(0.0, 1.5, 0.0)})
    blue = scene.robot_pose("blue_1")
    red = scene.robot_pose("red_1")
    assert (blue.x, blue.y) == pytest.approx((0.0, 1.5), abs=1e-6)
    assert (red.x, red.y) == pytest.approx((1.0, 0.0), abs=1e-6)
    assert scene.ball_position() == pytest.approx((0.0, 0.0, 0.11), abs=1e-6)
