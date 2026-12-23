"""Compare the pitch plane shortcut with the native line ray path."""

import math

import numpy as np
import pytest

mujoco = pytest.importorskip("mujoco")

from robocup_core.backends.mujoco import MujocoScene
from robocup_core.contracts import WorldPose
from robocup_core.hardware import GeometricObserver
from workbench.observations import geometric_pitch_features
from workbench.pitch import build_pitch_only_xml, demo_field_dimensions

pytestmark = pytest.mark.skipif(mujoco.mj_version() != 4_001_000, reason="shortcut requires MuJoCo 4.1.0")


def test_pitch_shortcut_preserves_lines_and_reduces_native_rays(t2_hardware_asset, tmp_path, monkeypatch):
    field = demo_field_dimensions(14.0, 9.0, 2.6)
    scene = MujocoScene(base_xml=build_pitch_only_xml(field, tmp_path))
    scene.add_robot(t2_hardware_asset, robot_id="blue", team_id=1, pose=WorldPose(-2.0, 0.0, 0.0))
    scene.add_robot(t2_hardware_asset, robot_id="red", team_id=2, pose=WorldPose(2.0, 1.0, math.pi))
    scene.build()
    features = geometric_pitch_features(field, model=scene.model)
    fast = GeometricObserver(scene, "blue", **features)
    native = GeometricObserver(scene, "blue", **features)
    native._line_planes = ()
    cast = mujoco.mj_multiRay
    counts = []

    def count(*args):
        counts.append(args[10])
        return cast(*args)

    monkeypatch.setattr(mujoco, "mj_multiRay", count)
    for pose in (WorldPose(-2.0, 0.0, 0.0), WorldPose(1.0, -1.0, 0.8)):
        scene.reset({"blue": pose})
        counts.clear()
        expected = native(scene.data)
        assert expected["lines_robot"]
        assert fast(scene.data) == expected
        assert len(counts) == 2 and 0 < counts[1] < counts[0]


def test_uncertain_plane_rays_and_mixed_paint_stay_on_native_path(t2_hardware_asset, tmp_path):
    xml = tmp_path / "plane.xml"
    xml.write_text(
        '<mujoco><worldbody>'
        '<geom name="turf_visual" type="plane" pos="0 0 .5" size=".5 .5 1" group="1"/>'
        '<geom name="paint" type="box" pos="0 0 -1" size=".1 .1 .1" group="1"/>'
        '</worldbody></mujoco>'
    )
    scene = MujocoScene(base_xml=xml)
    scene.add_robot(t2_hardware_asset, robot_id="blue", team_id=1)
    scene.build()
    observer = GeometricObserver(scene, "blue")
    origin = np.array([0.0, 0.0, 1.0])
    # Clear hit, rectangle edge, 5 mm occlusion boundary, and a backface.
    directions = np.array([[0., 0., -1.], [1., 0., -1.], [0., 0., -1.], [0., 0., 1.]])
    directions[1] /= math.sqrt(2)
    distances = np.array([1.0, 2.0, 0.505, 1.0])
    assert observer._plane_blocked_line_rays(scene.data, origin, directions, distances).tolist() == [
        True, False, False, False,
    ]
    paint = scene.model.geom("paint").id
    mixed = GeometricObserver(scene, "blue", paint_geom_ids=[paint])
    assert mixed._plane_blocked_line_rays(scene.data, origin, directions, distances) is None
