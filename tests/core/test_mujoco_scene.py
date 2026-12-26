"""MuJoCo scene physics with synthetic bodies and a shared ball."""

import math

import numpy as np
import pytest

pytest.importorskip("mujoco", reason="MuJoCo scene requires mujoco")

from efc_arena.core.backends.mujoco import MujocoScene
from efc_arena.core.contracts import WorldPose


def build_scene(asset) -> MujocoScene:
    builder = MujocoScene()
    builder.add_robot(asset, robot_id="blue_1", team_id=1, pose=WorldPose(-1.0, 0.0, 0.0))
    builder.add_robot(asset, robot_id="red_1", team_id=2, pose=WorldPose(1.0, 0.0, math.pi))
    builder.add_ball(position=(0.0, 0.0, 0.11))
    return builder.build()


@pytest.fixture(scope="module")
def scene(fixture_robot_asset):
    return build_scene(fixture_robot_asset)


def test_reset_places_every_body(scene):
    scene.reset()
    blue = scene.robot_pose("blue_1")
    red = scene.robot_pose("red_1")
    assert blue.x == pytest.approx(-1.0, abs=1e-6)
    assert red.x == pytest.approx(1.0, abs=1e-6)
    assert red.yaw == pytest.approx(math.pi, abs=1e-3)
    assert scene.ball_position() == pytest.approx((0.0, 0.0, 0.11), abs=1e-6)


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
