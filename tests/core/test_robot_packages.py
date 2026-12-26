import hashlib
import json
from dataclasses import replace

import mujoco
import numpy as np
import pytest
import yaml

from efc_arena.core.backends.mujoco.plant import MujocoPlant
from efc_arena.core.backends.mujoco.scene import MujocoScene
from efc_arena.core.contracts import WorldPose
from efc_arena.core.hardware.virtual import configure_virtual_hardware
from efc_arena.core.robot.appearance import tinted_robot_xml
from efc_arena.core.robot.assets import AssetRegistry, RobotAsset, discover
from efc_arena.core.robot.assets.package import register_installed
from tests.robot_fixture import install_body


_MODEL = """\
<mujoco model="test">
  <worldbody>
    <body name="base">
      <freejoint name="floating"/>
      <geom size="0.10"/>
      <site name="imu"/>
      <site name="lens"/>
      <body name="leg" pos="0 0 -0.12">
        <joint name="knee"/>
        <geom size="0.04"/>
      </body>
    </body>
  </worldbody>
  <actuator><motor joint="knee" name="knee" ctrlrange="-6 8"/></actuator>
  <sensor>
    <framepos name="position" objtype="site" objname="imu"/>
    <framequat name="orientation" objtype="site" objname="imu"/>
    <velocimeter name="linear-velocity" site="imu"/>
    <gyro name="angular-velocity" site="imu"/>
  </sensor>
</mujoco>
"""


def _install(library, *, model=_MODEL, configure=None, robot="fixture", version="1.0.0"):
    folder = library / robot
    root = folder / "source" / "robot"
    root.mkdir(parents=True)
    (root / "model.xml").write_text(model)
    document = {
        "schema_version": 1, "robot": robot, "product_version": version, "status": "ready",
        "artifacts": {"model_xml": {
            "root": "repository", "path": "model.xml", "sha256": hashlib.sha256(model.encode()).hexdigest(),
        }},
        "profile": {
            "root_body_name": "base", "root_joint_name": "floating", "head_body_name": "base",
            "imu_site_name": "imu", "actuator_names": ["knee"],
            "default_joint_positions": [0.0], "kp": [12.0], "kd": [0.8],
            "reset_base_height": 0.3, "physics_timestep": 0.002,
            "camera": {
                "parent_body_name": "base", "site_name": "lens",
                "position": [0, 0, 0], "quaternion_wxyz": [1, 0, 0, 0], "head_point": [0, 0, 0],
                "image_size": [640, 360], "intrinsics": [320, 320, 320, 180],
                "optical_to_head": [[0, 0, 1, 0], [-1, 0, 0, 0], [0, -1, 0, 0], [0, 0, 0, 1]],
            },
        },
    }
    if configure is not None:
        configure(document)
    manifest = yaml.safe_dump(document)
    (root / "robot.yaml").write_text(manifest)
    (folder / "install.json").write_text(json.dumps({
        "kind": "robot", "id": robot, "version": version, "name": "Fixture",
        "repository": "local", "revision": "local", "license": "MIT",
        "path": "robot", "sha256": hashlib.sha256(manifest.encode()).hexdigest(),
    }))
    return root


def _load(library):
    return discover(library, assets_dir=library).get("fixture/1.0.0")


def test_discover_merges_project_shared_and_default_libraries(tmp_path, monkeypatch):
    project = tmp_path / "project"
    shared = tmp_path / "shared"
    arena = tmp_path / "arena"
    default = arena / ".efc" / "assets"
    monkeypatch.setenv("EFC_PROJECT_ROBOT_ASSETS", str(project))
    monkeypatch.setenv("EFC_ROBOT_ASSETS", str(shared))
    _install(default, robot="arena-body")
    _install(default, robot="shared-body")
    _install(default)
    shared_body = _install(shared, robot="shared-body")
    _install(shared)
    project_body = _install(project)

    registry = discover(arena)
    assert registry.keys == ("arena-body/1.0.0", "fixture/1.0.0", "shared-body/1.0.0")
    assert registry.get("fixture").root_dir == project_body
    assert registry.get("shared-body").root_dir == shared_body
    assert registry.get("arena-body").root_dir.is_relative_to(default)
    assert discover(arena, assets_dir=tmp_path / "empty").get("fixture").root_dir.is_relative_to(shared)


def test_install_semver_is_distinct_from_body_version(tmp_path):
    root = _install(tmp_path, robot="t2", configure=lambda document: document.update(
        product_version="v1p2-games-2026", package_version="1.0.0",
    ))
    registry = discover(tmp_path, assets_dir=tmp_path)
    assert "t2/v1p2-games-2026" in registry.keys
    assert "t2/1.0.0" not in registry.keys
    asset = registry.get("t2/v1p2-games-2026")
    for alias in ("t2", "t2/v1p2", "t2/1.0.0"):
        assert registry.get(alias) is asset
    assert asset.profile.version == "v1p2-games-2026"
    assert asset.profile.manifest(root).package_version == "1.0.0"
    assert asset.install_dir == tmp_path / "t2"


def test_manifest_resolves_scalars_with_workshop_yaml_12_rules(tmp_path):
    root = _install(tmp_path, configure=lambda document: document.update(
        product_version="on", package_version="1.0.0",
    ))
    _rewrite_manifest(root, lambda content: content.replace("product_version: 'on'", "product_version: on")
                      .replace("schema_version: 1", "schema_version: 1e0")
                      .replace("physics_timestep: 0.002", "physics_timestep: 2e-3"))
    asset = discover(tmp_path, assets_dir=tmp_path).get("fixture/on", verify_manifest=True)
    assert asset.profile.version == "on"
    assert asset.profile.physics_timestep == pytest.approx(0.002)
    assert asset.profile.manifest(root).key == "fixture/on"


def test_incomplete_higher_priority_body_does_not_silently_load_another_copy(tmp_path):
    project = tmp_path / "project"
    arena = tmp_path / "arena"
    default = arena / ".efc" / "assets"
    broken = _install(project)
    (broken / "model.xml").unlink()
    _install(default)
    _install(default, robot="unrelated")

    registry = discover(arena, assets_dir=project)
    with pytest.raises(ValueError, match="model_xml.*is missing"):
        registry.get("fixture")
    assert registry.get("unrelated").root_dir.is_relative_to(default)


@pytest.mark.parametrize("changes", [
    {"robot": "other"},
    {"product_version": "different-release"},
    {"package_version": "2.0.0"},
    {"product_version": "../foreign", "package_version": "1.0.0"},
])
def test_mount_rejects_a_receipt_disagreeing_with_manifest(tmp_path, changes):
    _install(tmp_path, configure=lambda document: document.update(changes))
    with pytest.raises(ValueError, match="mismatched robot manifest"):
        _load(tmp_path)


def test_no_installed_body_explains_how_to_install_without_searching_parents(tmp_path, monkeypatch):
    monkeypatch.delenv("EFC_PROJECT_ROBOT_ASSETS", raising=False)
    monkeypatch.delenv("EFC_ROBOT_ASSETS", raising=False)
    _install(tmp_path / ".efc" / "assets")
    with pytest.raises(ValueError, match="no Workshop robot bodies.*efc robot install"):
        discover(tmp_path / "arena").get("fixture/1.0.0")


def test_strict_mount_rejects_duplicate_receipt_keys(tmp_path):
    root = _install(tmp_path)
    receipt = root.parent.parent / "install.json"
    receipt.write_text(receipt.read_text().replace('"version":', '"version": "1.0.0", "version":'))
    with pytest.raises(ValueError, match="duplicate receipt field 'version'"):
        register_installed(AssetRegistry(tmp_path), tmp_path, strict=True)


def test_a_rewritten_install_receipt_cannot_reverify_a_cached_body(tmp_path):
    root = _install(tmp_path)
    registry = discover(tmp_path, assets_dir=tmp_path)
    registry.get("fixture")
    _rewrite_manifest(root, lambda content: content + "\n# changed\n")
    with pytest.raises(ValueError, match="install.json changed"):
        registry.get("fixture", verify_manifest=True)


@pytest.mark.parametrize("custom_world", [False, True])
def test_scene_floor_belongs_to_the_world_even_for_data_only_bodies(tmp_path, custom_world):
    asset = _load_after_install(tmp_path)
    base = None
    expected_floor = 0.0
    if custom_world:
        expected_floor = 0.2
        base = tmp_path / "world.xml"
        base.write_text(
            '<mujoco><worldbody><geom type="plane" size="0 0 1" pos="0 0 0.2"/></worldbody></mujoco>'
        )
    scene = MujocoScene(base_xml=base)
    scene.add_robot(asset, robot_id="fixture")
    scene.add_ball(position=(2, 2, 0.7))
    scene.build()
    scene.step(500)

    assert int(np.count_nonzero(scene.model.geom_type == mujoco.mjtGeom.mjGEOM_PLANE)) == 1
    assert scene.ball_position()[2] == pytest.approx(expected_floor + 0.11, abs=0.015)


def test_installed_body_reset_does_not_modify_other_robot_or_ball(tmp_path):
    asset = _load_after_install(tmp_path)
    scene = MujocoScene(configure_robot_spec=configure_virtual_hardware)
    scene.add_robot(asset, robot_id="blue_1")
    scene.add_robot(asset, robot_id="red_1", pose=WorldPose(1.0, 0.0, 0.0))
    scene.add_ball(position=(0.5, 0.5, 0.11))
    scene.build()
    first, second = scene.plant("blue_1"), scene.plant("red_1")
    before = scene.data.qpos.copy()
    before_vel = scene.data.qvel.copy()
    knee = second.binding.qvel_addresses[0]
    ctrl = second.binding.actuator_ids[0]
    scene.data.qvel[knee] = before_vel[knee] = 0.4
    scene.data.ctrl[ctrl] = 2

    first.reset(WorldPose(0.1, 0.2, 0.3), joint_qpos=[0.45])

    untouched = np.ones(scene.model.nq, dtype=bool)
    untouched[first.binding.root_qpos_address:first.binding.root_qpos_address + 7] = False
    untouched[list(first.binding.qpos_addresses)] = False
    assert np.array_equal(scene.data.qpos[untouched], before[untouched])
    assert np.array_equal(scene.data.qvel, before_vel)
    assert scene.data.ctrl[ctrl] == 2
    assert first.read_proprio().dof_pos == pytest.approx([0.45])


def test_world_pose_is_independent_of_the_installed_bodys_imu_mount(tmp_path):
    _install(tmp_path, model=_MODEL.replace(
        '<site name="imu"/>', '<site name="imu" pos="0.2 0.1 0" euler="0 25 90"/>',
    ))
    asset = _load(tmp_path)
    pose = WorldPose(-1.0, 1.0, 0.2)
    scene = MujocoScene(configure_robot_spec=configure_virtual_hardware)
    scene.add_robot(asset, robot_id="blue", pose=pose)
    scene.build()
    plant = scene.plant("blue")
    imu_position = scene.data.sensor("position").data[:2]
    assert np.linalg.norm(imu_position - [pose.x, pose.y]) > 0.2
    assert scene.robot_pose("blue").as_tuple() == pytest.approx(pose.as_tuple())
    proprio = plant.read_proprio()
    assert proprio.world_pose.as_tuple() == pytest.approx(pose.as_tuple())
    assert proprio.base_yaw == pytest.approx(pose.yaw)
    assert proprio.upright_cos == pytest.approx(1.0)
    assert proprio.projected_gravity[2] == pytest.approx(-np.cos(np.radians(25)))


def test_installed_profile_can_configure_the_placement_radius(tmp_path):
    _install(tmp_path, configure=lambda document: document["profile"].update(placement_radius_m=0.42))
    asset = _load(tmp_path)
    assert MujocoPlant(asset).placement_radius_m == pytest.approx(0.42)


@pytest.mark.parametrize(("changes", "error"), [
    ({"root_joint_name": "knee"}, "must own the root free joint"),
    ({"root_body_name": "leg"}, "only the declared robot root body"),
    ({"imu_site_name": "lens"}, "wrong type or IMU mount"),
    ({"head_limits": [1.0, -1.0]}, "head_limits bounds are reversed"),
    ({"placement_radius_m": 0.0}, "placement_radius_m must be positive and finite"),
    ({"placement_radius_m": True}, "placement_radius_m must be positive and finite"),
])
def test_unusable_installed_profile_is_rejected(tmp_path, changes, error):
    _install(tmp_path, configure=lambda document: document["profile"].update(changes))
    with pytest.raises(ValueError, match=error):
        _load(tmp_path)


@pytest.mark.parametrize(("before", "after", "error"), [
    ('<freejoint name="floating"/>', '<joint name="floating" type="ball"/>', "must own the root free joint"),
    ('<site name="lens"/>', '<site name="lens" unknown="yes"/>', "unrecognized attribute"),
    ('<site name="lens"/>', '<site name="lens" pos="0 1e400 0"/>', "non-finite MJCF attribute"),
    ('<joint name="knee"/>', '<joint name="knee" range="5 10"/>', "outside the MJCF joint range"),
    ('<worldbody>', '<worldbody><geom type="plane" size="1 1 1"/>', "only the declared robot root body"),
    ('<gyro name="angular-velocity"', '<accelerometer name="angular-velocity"', "wrong type or IMU mount"),
    ('objname="imu"/>', 'objname="imu" reftype="site" refname="lens"/>', "wrong type or IMU mount"),
    ('ctrlrange="-6 8"', 'ctrlrange="-6 8" gear="2"', "unit gear"),
    ('ctrlrange="-6 8"', '', "static MJCF torque limits"),
    ('joint="knee" name="knee"', 'site="imu" name="knee"', "named torque motor"),
    ('<worldbody>', '<include file="extra.xml"/><worldbody>', "unsupported MJCF element: include"),
    ('<worldbody>', '<extension><plugin plugin="test"/></extension><worldbody>', "unsupported MJCF element: extension"),
    ('<worldbody>', '<asset><mesh file="../outside.stl"/></asset><worldbody>', "Invalid robot package path"),
    ('<worldbody>', '<asset><mesh file="unpinned.stl"/></asset><worldbody>', "expected a pinned local mesh"),
])
def test_invalid_mjcf_is_rejected_before_launch(tmp_path, before, after, error):
    _install(tmp_path, model=_MODEL.replace(before, after, 1))
    with pytest.raises(ValueError, match=error):
        _load(tmp_path)


def test_rgbd_payload_must_fit_sdk_frame_limit(tmp_path):
    # Pixels alone fit in a 16 MiB frame; the fixed camera header does not.
    _install(tmp_path, configure=lambda document: document["profile"]["camera"].update(
        image_size=[4090, 586],
    ))
    with pytest.raises(ValueError, match="16 MiB hardware frame limit"):
        _load(tmp_path)


def test_reversed_motor_curve_is_rejected(tmp_path):
    _install(tmp_path, configure=lambda document: document.update(motor_envelope={
        "contract": "pd-v1", "curve": "fixture", "joints": {"knee": [30, 5, 10]},
    }))
    with pytest.raises(ValueError, match="knee speeds below maximum speeds"):
        _load(tmp_path)


@pytest.mark.parametrize("sign", [-1, 1])
def test_motor_envelope_binds_named_curves_in_actuator_order(tmp_path, sign):
    model = _MODEL.replace(
        '<joint name="knee"/>', '<joint name="knee"/><joint name="hip" axis="0 1 0"/>',
    ).replace("</actuator>", '<motor joint="hip" name="hip" ctrlrange="-9 11"/></actuator>')

    def configure(document):
        document["profile"].update(
            actuator_names=["knee", "hip"], default_joint_positions=[0., 0.],
            kp=[12., 8.], kd=[.8, .5],
        )
        # The manifest maps curves by joint name, so its key order is immaterial.
        document["motor_envelope"] = {
            "contract": "pd-v1", "curve": "fixture",
            "joints": {"hip": [18, 24, 8], "knee": [10, 12, 4]},
        }

    _install(tmp_path, model=model, configure=configure)
    factory = _load(tmp_path).motor_envelope_factory
    envelope = factory(("knee", "hip"))
    with pytest.raises(ValueError, match="profile actuator order"):
        factory(("hip", "knee"))

    effort = np.full(2, sign * 100.0)
    for speeds, expected in (((0., 0.), (10., 18.)), ((8., 16.), (5., 9.)), ((12., 24.), (0., 0.))):
        velocity = -sign * np.asarray(speeds)
        assert envelope(effort.copy(), velocity) == pytest.approx(sign * np.asarray(expected))


def test_corrupt_receipts_do_not_prevent_loading_another_body(tmp_path, caplog):
    bad = tmp_path / "another"
    bad.mkdir()
    (bad / "install.json").write_text("{")
    assert _load_after_install(tmp_path).key == "fixture/1.0.0"
    assert "Ignoring Workshop receipt" in caplog.text


def test_robot_model_cannot_be_replaced_with_a_link_outside_the_package(tmp_path):
    root = _install(tmp_path)
    outside = tmp_path / "model.xml"
    model = root / "model.xml"
    model.rename(outside)
    model.symlink_to(outside)
    with pytest.raises(ValueError, match="Symbolic links are not allowed"):
        _load(tmp_path)


def _load_after_install(library):
    _install(library)
    return _load(library)


@pytest.mark.parametrize("cross_binding", ["root", "joint"])
def test_shared_model_refuses_to_bind_another_robots_addresses(tmp_path, cross_binding):
    asset = _load_after_install(tmp_path)
    scene = MujocoScene()
    scene.add_robot(asset, robot_id="blue_1")
    scene.add_robot(asset, robot_id="red_1", prefix="other_")
    scene.build()
    if cross_binding == "root":
        bad_profile = replace(asset.profile, root_joint_name="other_floating")
        error = "must own the root free joint"
    else:
        bad_profile = replace(asset.profile, actuator_names=("other_knee",))
        error = "must belong to the robot's body tree"
    before = scene.data.qpos.copy()
    with pytest.raises(ValueError, match=error):
        MujocoPlant(RobotAsset(bad_profile, asset.root_dir), model=scene.model, data=scene.data)
    assert np.array_equal(scene.data.qpos, before)


def _rewrite_manifest(root, transform):
    path = root / "robot.yaml"
    content = transform(path.read_text())
    path.write_text(content)
    receipt_path = root.parent.parent / "install.json"
    receipt = json.loads(receipt_path.read_text())
    receipt["sha256"] = hashlib.sha256(content.encode()).hexdigest()
    receipt_path.write_text(json.dumps(receipt))


@pytest.fixture
def driver_body(tmp_path):
    install_body(tmp_path, ros_driver=True)
    return tmp_path / "test-fixture/source/robot"


def _driver_asset(library):
    return discover(library, assets_dir=library).get("test-fixture")


def _alter_driver_manifest(root, update):
    def transform(content):
        manifest = json.loads(content)
        update(manifest)
        return json.dumps(manifest)

    _rewrite_manifest(root, transform)


@pytest.mark.parametrize(("changes", "error"), [
    (lambda data: data.update(driver=None), "driver requires package, executable and topics"),
    (lambda data: data["driver"].update(package="vendor/driver"), "driver.package must be a ROS package name"),
    (lambda data: data["driver"].update(executable="../driver"), "driver.executable must be a ROS executable name"),
    (lambda data: data["driver"]["topics"].pop("/vendor/cmd"), "must map both state and command"),
    (lambda data: data["driver"]["topics"]["/vendor/cmd"].update(source="lidar"), "source is unsupported"),
    (lambda data: data["driver"]["topics"]["/vendor/cmd"].update(qos="best_effort"), "qos must be"),
    (lambda data: data["driver"]["topics"]["/vendor/state"].update(type="vendor/State"), "must be a ROS message type"),
    (lambda data: data["driver"]["topics"]["/vendor/state"].update(frequency_hz=900), "requires type, source and qos"),
    (lambda data: data["driver"]["topics"].update({"vendor/state": {}}), "invalid absolute ROS topic"),
    (lambda data: data["artifacts"].pop("driver/package.xml"), "driver/package.xml must be pinned"),
    (lambda data: data["artifacts"].update(model_xml=data["artifacts"]["driver/package.xml"]),
     "unsupported ROS driver path"),
])
def test_rejects_invalid_driver_declarations(tmp_path, driver_body, changes, error):
    _alter_driver_manifest(driver_body, changes)
    with pytest.raises(ValueError, match=error):
        _driver_asset(tmp_path)


@pytest.mark.parametrize(("change", "error"), [
    ("extra", "driver source must be pinned"),
    ("tampered", "sha256 mismatch"),
    ("symlink", "Symbolic links are not allowed"),
    ("hardlink", "Hard links are not allowed"),
    ("executable", "must not be executable"),
    ("missing", "is missing"),
    ("outside", "ROS build files must be inside driver"),
    ("unlisted-code", "only robot data files are supported outside driver"),
    ("nested-package", "only driver/package.xml"),
])
def test_rejects_unverified_driver_source(tmp_path, driver_body, change, error):
    source = driver_body / "driver/setup.py"
    if change == "extra":
        (source.parent / "unlisted.py").write_text("# not pinned")
    elif change == "tampered":
        source.write_text("# changed after install")
    elif change == "symlink":
        outside = tmp_path / "outside.py"
        source.rename(outside)
        source.symlink_to(outside)
    elif change == "hardlink":
        (tmp_path / "outside.py").hardlink_to(source)
    elif change == "executable":
        source.chmod(0o755)
    elif change == "missing":
        source.unlink()
    elif change == "outside":
        (driver_body / "package.xml").write_text("<package/>")
    elif change == "unlisted-code":
        (driver_body / "unlisted.py").write_text("# source belongs inside driver/")
    else:
        (driver_body / "driver/more/package.xml").mkdir(parents=True)
    with pytest.raises(ValueError, match=error):
        _driver_asset(tmp_path)


@pytest.mark.parametrize(("content", "error"), [
    ("<package><name>different_package</name></package>", "name must match driver.package"),
    ('<!DOCTYPE package SYSTEM "outside.xml"><package/>', "document types are not supported"),
])
def test_driver_package_xml_is_verified_data(tmp_path, driver_body, content, error):
    package = driver_body / "driver/package.xml"
    package.write_text(content)
    _alter_driver_manifest(driver_body, lambda data: data["artifacts"]["driver/package.xml"].update(
        sha256=hashlib.sha256(package.read_bytes()).hexdigest(),
    ))
    with pytest.raises(ValueError, match=error):
        _driver_asset(tmp_path)


def test_driver_directory_requires_declaration(tmp_path):
    root = _install(tmp_path)
    (root / "driver").mkdir()
    with pytest.raises(ValueError, match="reserve driver/ for a declared ROS driver"):
        _load(tmp_path)


@pytest.mark.parametrize(("transform", "error"), [
    (lambda text: text + "robot: fixture\n", "duplicate key 'robot'"),
    (lambda text: text.replace("  root_body_name: base",
                               "  root_body_name: base\n  root_body_name: base"),
     "duplicate key 'root_body_name'"),
    (lambda text: text.replace("  kp:\n", "  kp: &gains\n", 1)
                      .replace("  kd:\n  - 0.8", "  kd: *gains", 1),
     "YAML aliases are not allowed"),
])
def test_manifest_rejects_duplicate_keys_and_aliases(tmp_path, transform, error):
    root = _install(tmp_path)
    _rewrite_manifest(root, transform)
    with pytest.raises(ValueError, match=error):
        _load(tmp_path)


def test_tinted_package_without_compiler_resolves_pinned_mesh(tmp_path):
    mesh = ("v 0 0 0\nv 0.1 0 0\nv 0 0.1 0\nv 0 0 0.1\n"
            "f 1 3 2\nf 1 2 4\nf 2 3 4\nf 3 1 4\n")
    model = _MODEL.replace('<worldbody>',
                           '<asset><mesh name="bodymesh" file="body.obj"/></asset><worldbody>', 1)
    model = model.replace('<geom size="0.10"/>',
                          '<geom size="0.10"/><geom type="mesh" mesh="bodymesh"/>', 1)
    root = _install(tmp_path, model=model, configure=lambda document: document['artifacts'].update(
        mesh={'root': 'repository', 'path': 'body.obj',
              'sha256': hashlib.sha256(mesh.encode()).hexdigest()}))
    (root / 'body.obj').write_text(mesh)
    asset = _load(tmp_path)
    tinted = tinted_robot_xml(asset, 1, tmp_path / 'match')

    compiled = mujoco.MjSpec.from_file(str(tinted)).compile()
    assert compiled.nmesh == 1
    assert compiled.mesh('bodymesh').id == 0
