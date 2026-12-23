"""Geometric hardware camera tests against actual MuJoCo fixtures."""

from __future__ import annotations

import math

import numpy as np
import pytest

mujoco = pytest.importorskip("mujoco", reason="geometric camera requires mujoco")

from robocup_core.backends.mujoco import MujocoScene
from robocup_core.contracts import WorldPose
from robocup_core.hardware import GeometricObserver
from workbench.observations import geometric_pitch_features
from workbench.pitch import build_pitch_only_xml, demo_field_dimensions


def _build(asset, *, pose=WorldPose(0., 0., 0.), ball=None, opponent=None, base=None):
    scene = MujocoScene(base_xml=base)
    scene.add_robot(asset, robot_id="blue", team_id=1, pose=pose)
    if opponent is not None:
        scene.add_robot(asset, robot_id="red", team_id=2, pose=WorldPose(*opponent))
    if ball is not None:
        scene.add_ball(position=ball, name="named_ball")
    return scene.build()


def test_camera_uses_forwarded_frame_and_has_no_images_or_world_truth(t2_hardware_asset, monkeypatch):
    def no_renderer(*args, **kwargs):
        pytest.fail("geometric observations must not create a renderer")

    monkeypatch.setattr(mujoco, "Renderer", no_renderer)
    scene = _build(
        t2_hardware_asset, pose=WorldPose(5., 3., math.pi / 2), ball=(5., 5., 0.11),
        opponent=(7., 2., 0.),
    )
    observe = GeometricObserver(scene, "blue")
    frame = observe(scene.data)
    assert not {"rgb", "depth", "self_pose", "world_pose"} & frame.keys()
    assert frame["max_range_m"] == 16.0
    corners = np.array(frame["corners_robot"]).reshape(4, 2)
    origin = frame["camera_pos_footprint"]
    assert corners[0, 0] > corners[3, 0] and corners[1, 0] > corners[2, 0]
    assert np.all(np.linalg.norm(np.column_stack((corners, np.zeros(4))) - origin, axis=1) <= 16.0001)
    assert len(frame["objects"]) == 1
    ball = frame["objects"][0]
    assert ball["label"] == "Ball"
    assert ball["position_robot"] == pytest.approx([2., 0., 0.11])
    assert not {"robot_id", "position_world", "velocity_world"} & ball.keys()
    # The same class can publish at the hardware sampler's privately forwarded timestamp.
    scratch = mujoco.MjData(scene.model)
    mujoco.mj_copyData(scratch, scene.model, scene.data)
    ball_joint = int(scene.model.body_jntadr[scene.ball_body_id])
    address = int(scene.model.jnt_qposadr[ball_joint])
    scratch.qpos[address + 1] = 1.0
    mujoco.mj_forward(scene.model, scratch)
    assert observe(scratch)["objects"] == []
    assert scene.ball_position() == pytest.approx((5., 5., .11))


def test_camera_excludes_occluded_balls_and_balls_beyond_range(t2_hardware_asset):
    scene = _build(t2_hardware_asset, ball=(2., 0., .11), opponent=(.55, 0., 0.))
    observe = GeometricObserver(scene, "blue")
    assert [item["label"] for item in observe(scene.data)["objects"]] == ["Opponent"]
    scene.reset({"red": WorldPose(-2., 0., 0.)})
    assert [item["label"] for item in observe(scene.data)["objects"]] == ["Ball"]
    scene.place_ball((17., 0., .11))
    assert observe(scene.data)["objects"] == []


def test_own_arm_can_occlude_an_otherwise_visible_ball(t2_hardware_asset):
    scene = _build(t2_hardware_asset, ball=(.82304344, .75171577, .11))
    observe = GeometricObserver(scene, "blue")
    assert [item["label"] for item in observe(scene.data)["objects"]] == ["Ball"]
    names = ("left_shoulder_pitch_joint", "left_shoulder_roll_joint",
             "left_elbow_pitch_joint", "left_elbow_yaw_joint")
    addresses = [int(scene.model.joint(name).qposadr[0]) for name in names]
    scene.data.qpos[addresses] = (-1.6, -1.5, -1.5, -1.8)
    mujoco.mj_forward(scene.model, scene.data)
    assert observe(scene.data)["objects"] == []


def test_camera_splits_a_line_behind_an_occluder(t2_hardware_asset, tmp_path):
    xml = tmp_path / "obstruction.xml"
    xml.write_text(
        '<mujoco><worldbody><geom type="box" pos="1 0 .75" size=".08 .18 .75"/>'
        '</worldbody></mujoco>'
    )
    scene = _build(t2_hardware_asset, base=xml)
    observe = GeometricObserver(scene, "blue", field_lines=[((2., -1.2, 0.), (2., 1.2, 0.))])
    frame = observe(scene.data)
    xy = np.array(frame["lines_robot"]).reshape(-1, 4)
    uv = np.array(frame["lines_uv"]).reshape(-1, 4)
    assert xy.shape == uv.shape == (2, 4)
    assert xy[0, 3] < -.25 and xy[1, 1] > .25
    assert np.all(xy[:, (0, 2)] == 2.0)
    assert np.all((uv[:, (0, 2)] >= 0) & (uv[:, (0, 2)] < frame["width"]))
    assert np.all((uv[:, (1, 3)] >= 0) & (uv[:, (1, 3)] < frame["height"]))


def test_dressed_pitch_markings_and_only_facing_goal_posts_are_visible(t2_hardware_asset, tmp_path):
    field = demo_field_dimensions(8., 6., 2.)
    scene = _build(t2_hardware_asset, base=build_pitch_only_xml(field, tmp_path))
    features = geometric_pitch_features(field, model=scene.model)
    assert features["paint_geom_ids"]
    frame = GeometricObserver(scene, "blue", **features)(scene.data)
    posts = [item for item in frame["objects"] if item["label"] == "Goalpost"]
    assert len(posts) == 2 and frame["lines_robot"]
    assert [post["position_robot"][0] for post in posts] == pytest.approx([4., 4.])
