"""Compare exported browser kinematics to actual MuJoCo forward kinematics."""

import base64
from dataclasses import replace
import gzip
import json
import xml.etree.ElementTree as ET

import mujoco
import numpy as np
import pytest

from efc_arena.core.backends.mujoco.scene import MujocoScene
from efc_arena.core.contracts import WorldPose
from efc_arena.core.robot.assets.registry import RobotAsset
from efc_arena.server.rig import browser_rigs, rig_pose


def _matrix(quat):
    quat = np.asarray(quat, dtype=float)
    matrix = np.empty(9)
    mujoco.mju_quat2Mat(matrix, quat / np.linalg.norm(quat))
    return matrix.reshape(3, 3)


def _assert_pose(scene, seat, parts, q):
    """Apply the browser joint contract, comparing each named physical body."""
    poses = []
    prefix = scene.plant(seat).binding.prefix
    for part in parts:
        if part["parent"] < 0:
            pos, rot = q[:3], _matrix(q[3:7])
        else:
            parent_pos, parent_rot = poses[part["parent"]]
            pos, bind = np.asarray(part["pos"]), _matrix(part["quat"])
            rot = bind
            pivot = np.asarray(part.get("pivot", (0, 0, 0)))
            if part["joint"] is not None:
                start = 7 + part["joint"]
                motion = part.get("motion", "hinge")
                amount = q[start] - part.get("ref", 0)
                if motion == "slide":
                    pos = pos + bind @ np.asarray(part["axis"]) * amount
                else:
                    if motion == "ball":
                        delta = q[start:start + 4]
                    else:
                        delta = np.empty(4)
                        mujoco.mju_axisAngle2Quat(delta, np.asarray(part["axis"]), amount)
                    rot = bind @ _matrix(delta)
                    pos = pos + bind @ pivot - rot @ pivot
            pos, rot = parent_pos + parent_rot @ pos, parent_rot @ rot
        poses.append((pos, rot))
        name = part["name"]
        if "/" not in name:
            body = scene.data.body(prefix + name)
            np.testing.assert_allclose(pos, body.xpos, atol=1e-8)
            np.testing.assert_allclose(rot.ravel(), body.xmat, atol=1e-8)


def _scene(assets):
    scene = MujocoScene()
    for i, asset in enumerate(assets):
        scene.add_robot(asset, robot_id=f"seat-{i}", pose=WorldPose(float(i) * 2., 0., i * .42))
    scene.add_ball()
    return scene.build()


def _payload(catalog, seat, level):
    return json.loads(gzip.decompress(catalog.asset(catalog.description["rigs"][seat], level)))


def test_custom_mjcf_keeps_anchors_passive_joints_and_primitive_transforms(
    fixture_robot_asset, tmp_path,
):
    asset = fixture_robot_asset
    model_path = tmp_path / "custom.xml"
    tree = ET.parse(asset.model_path)
    root = tree.find(f"worldbody/body[@name='{asset.profile.root_body_name}']")
    root.remove(root.find("body[@name='segment_0']"))
    root.append(ET.fromstring('''<body name="segment" pos="0 0 -0.12" quat="0.92388 0 0 0.382683">
          <joint name="hinge" axis="0 1 0" pos=".02 0 .01" ref="15"/>
          <joint name="passive" type="slide" axis="0 0 1" ref=".025"/>
          <geom type="box" size=".04 .02 .01" pos=".03 .02 0" rgba=".2 .3 .4 .8"/>
          <geom type="capsule" fromto="0 0 0 .1 0 0" size=".01"/>
          <body name="tip" pos=".12 0 0">
            <joint name="ballJoint" type="ball" pos=".015 0 0"/>
            <geom type="sphere" size=".02"/>
          </body>
        </body>'''))
    tree.write(model_path)
    custom = RobotAsset(replace(asset.profile, model_relpath=model_path), asset.root_dir, policy_dir=None)
    scene = _scene([custom])
    for name, q in (("hinge", [.43]), ("passive", [.087]), ("ballJoint", [.8, .6, 0., 0.])):
        start = int(scene.model.joint(name).qposadr[0])
        scene.data.qpos[start:start + len(q)] = q
    mujoco.mj_forward(scene.model, scene.data)
    rig = browser_rigs(scene)
    assert rig.description["pose_widths"] == {"seat-0": 13}
    parts = _payload(rig, "seat-0", "full")
    box = next(p for p in parts if p["name"] == "segment")
    assert box["rgba"] == pytest.approx([.2, .3, .4, .8])
    assert box["primitive"]["kind"] == "box"
    assert box["primitive"]["pos"] == pytest.approx([.03, .02, 0.])
    extra = next(p for p in parts if p.get("owner") == "segment")
    assert extra["primitive"]["kind"] == "capsule"
    assert extra["primitive"]["pos"] == pytest.approx([.05, 0., 0.])
    _assert_pose(scene, "seat-0", parts, rig_pose(scene.data.qpos, rig.indices["seat-0"]))

    rig_id = rig.description["rigs"]["seat-0"]
    assert base64.b64decode(rig.archive_assets("full")[rig_id]) == rig.asset(rig_id, "full")
