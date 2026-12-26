import json
from hashlib import sha256

import pytest

mujoco = pytest.importorskip("mujoco")

from efc_arena.core.backends.mujoco import MujocoScene
from efc_arena.core.contracts import WorldPose
from efc_arena.core.hardware.descriptor import describe_hardware
from efc_arena.core.hardware.geometric import GeometricObserver
from efc_arena.core.hardware.observation import SeatSensorFrames
from efc_arena.core.hardware.virtual import configure_virtual_hardware
from efc_arena.core.robot.assets import discover
from tests.robot_fixture import install_body


def test_descriptor_reflects_each_compiled_body_and_its_wire_layout(repo_root, tmp_path):
    library = tmp_path / "assets"
    blue_id = install_body(library, joint_names=("lift", "swing"), camera_size=(96, 64))
    red_id = install_body(library, name="fixture-red", motor_envelope=True)
    assets = discover(repo_root, assets_dir=library)
    blue, red = assets.get(blue_id), assets.get(red_id)

    def configure(spec, robot):
        configure_virtual_hardware(spec, robot)
        if robot.robot_id == "blue_1":
            name, unbounded_name = robot.asset.profile.actuator_names[:2]
            joint, actuator = spec.joint(name), spec.actuator(name)
            joint.type = mujoco.mjtJoint.mjJNT_SLIDE
            joint.range = [-0.12, 0.21]
            actuator.ctrlrange = [-15, 16]
            actuator.forcelimited = mujoco.mjtLimited.mjLIMITED_TRUE
            actuator.forcerange = [-11, 9]
            joint.actfrclimited = mujoco.mjtLimited.mjLIMITED_TRUE
            joint.actfrcrange = [-8, 12]
            spec.joint(unbounded_name).limited = mujoco.mjtLimited.mjLIMITED_FALSE

    scene = MujocoScene(timestep=0.0015, configure_robot_spec=configure)
    scene.add_robot(blue, robot_id="blue_1", team_id=1, pose=WorldPose(-2, 0, 0))
    scene.add_robot(red, robot_id="red_1", team_id=2, pose=WorldPose(2, 0, 3.14))
    scene.add_ball()
    scene.build()

    for team, name, asset in ((1, "blue_1", blue), (2, "red_1", red)):
        plant = scene.plant(name)
        rgbd = team == 2
        descriptor = describe_hardware(
            plant, control_step_s=0.021, state_hz=80, observation_hz=12,
            rgbd_hz=0.75 if rgbd else None, rgbd_wall_clock=rgbd,
            motor_envelope=rgbd, referee_balance=rgbd,
        )
        assert json.loads(json.dumps(descriptor, allow_nan=False)) == descriptor
        assert (descriptor["schema_version"], descriptor["robot_id"], descriptor["body_id"]) == (
            1, name, asset.key,
        )
        assert descriptor["timing"] == pytest.approx({
            "physics_hz": 1 / 0.0015, "control_hz": 1 / 0.021, "state_hz": 80,
        })
        expected_topics = {
            "/low_state": ("efc_interfaces/msg/LowState", "publish", 80, "sensor_data"),
            "/low_cmd": ("efc_interfaces/msg/LowCmd", "subscribe", 1 / 0.021, "reliable"),
            "/clock": ("rosgraph_msgs/msg/Clock", "publish", 80, "sensor_data"),
            "/imu": ("sensor_msgs/msg/Imu", "publish", 80, "sensor_data"),
            "/observation": ("efc_interfaces/msg/Observation", "publish", 12, "sensor_data"),
        }
        if rgbd:
            expected_topics.update({
                "/camera/color": ("sensor_msgs/msg/Image", "publish", 0.75, "sensor_data"),
                "/camera/depth": ("sensor_msgs/msg/Image", "publish", 0.75, "sensor_data"),
                "/camera/camera_info": ("sensor_msgs/msg/CameraInfo", "publish", 0.75, "sensor_data"),
                "/camera/metadata": ("efc_interfaces/msg/Observation", "publish", 0.75, "sensor_data"),
            })
        assert descriptor["topics"] == {
            name: dict(zip(("type", "direction", "frequency_hz", "qos"), spec, strict=True))
            for name, spec in expected_topics.items()
        }
        assert "driver" not in descriptor
        frames = SeatSensorFrames(plant, team, GeometricObserver(scene, name), auxiliary_state=True)
        state = frames.state(scene.data, 0, 0)
        observation = frames.observation(scene.data, 0, 0)
        joints = descriptor["joints"]
        assert [joint["name"] for joint in joints] == state["joint_names"]
        assert [joint["default_position"] for joint in joints] == state["q"]
        assert [joint["default_kp"] for joint in joints] == list(asset.profile.kp)
        assert [joint["default_kd"] for joint in joints] == list(asset.profile.kd)
        assert descriptor["sensors"]["imu"] == {
            "frame": asset.profile.imu_site_name, "frequency_hz": 80, "clock": "simulation",
            "outputs": ["rpy", "quaternion", "gyro", "acc"],
        }
        assert set(descriptor["sensors"]["imu"]["outputs"]) <= state.keys()
        camera = descriptor["sensors"]["head_camera"]
        assert (camera["width"], camera["height"]) == (observation["width"], observation["height"])
        assert camera["intrinsics"] == [observation["k"][i] for i in (0, 4, 2, 5)]
        assert camera["joint_names"] == list(asset.profile.head_joints or ())
        assert len(camera["joint_names"]) == len(state["head"])
        assert camera["frequency_hz"] == 12 and camera["clock"] == "simulation"
        actuation = descriptor["actuation"]
        assert actuation["modes"] == ["joint_pd"]
        assert actuation["mode_codes"] == {"joint_pd": 1}

        if rgbd:
            assert camera["outputs"] == ["observation", "rgb8", "depth_f32"]
            assert camera["output_rates"]["rgb8"] == {
                "frequency_hz": 0.75, "clock": "wall", "wire_type": "camera", "wire_field": "rgb",
            }
            assert camera["output_rates"]["depth_f32"] == {
                "frequency_hz": 0.75, "clock": "wall", "wire_type": "camera", "wire_field": "depth",
                "unit": "m", "measure": "optical_axis",
            }
            assert actuation["motor_envelope"] == {
                "contract": asset.motor_envelope_contract, "curve": asset.motor_envelope_curve,
            }
            assert actuation["referee_balance_fields"] == ["permission_epoch", "restricted", "source_stamp_ns"]
        else:
            assert camera["outputs"] == ["observation"]
            assert "motor_envelope" not in actuation and "referee_balance_fields" not in actuation
            assert joints[0]["type"] == "slide" and joints[0]["unit"] == "m"
            assert joints[0]["position_limits"] == [-0.12, 0.21]
            assert joints[0]["effort_limits"] == [-8, 9]
            assert joints[1]["type"] == "hinge" and joints[1]["unit"] == "rad"
            assert joints[1]["position_limits"] is None


def test_descriptor_uses_configured_outputs_and_can_omit_camera(fixture_robot_asset):
    scene = MujocoScene(configure_robot_spec=configure_virtual_hardware)
    scene.add_robot(fixture_robot_asset, robot_id="blue_1")
    plant = scene.build().plant("blue_1")
    rates = {"control_step_s": 0.020, "state_hz": 100, "observation_hz": 0}
    bare = describe_hardware(plant, **rates)
    assert "head_camera" not in bare["sensors"]
    assert set(bare["topics"]) == {"/low_state", "/low_cmd", "/clock", "/imu"}
    slow = describe_hardware(plant, **{**rates, "state_hz": 15})
    assert slow["timing"]["control_hz"] == 50
    assert slow["topics"]["/low_cmd"]["frequency_hz"] == 15
    rgbd = describe_hardware(plant, **rates, rgbd_hz=4)
    assert rgbd["topics"].keys() - bare["topics"].keys() == {
        "/camera/color", "/camera/depth", "/camera/camera_info", "/camera/metadata",
    }
    camera = rgbd["sensors"]["head_camera"]
    assert camera["outputs"] == ["rgb8", "depth_f32"]
    assert camera["frequency_hz"] == 4 and camera["clock"] == "simulation"


@pytest.mark.parametrize(("observation_hz", "rgbd_hz"), [(0, None), (12, None), (0, 3), (12, 3)])
def test_body_driver_projects_only_available_streams(tmp_path, observation_hz, rgbd_hz):
    custom_body = install_body(tmp_path, ros_driver=True)
    default_body = install_body(tmp_path, name="without-driver")
    registry = discover(tmp_path, assets_dir=tmp_path)
    scene = MujocoScene(configure_robot_spec=configure_virtual_hardware)
    scene.add_robot(registry.get(custom_body), robot_id="blue_1", pose=WorldPose(-2, 0, 0))
    scene.add_robot(registry.get(default_body), robot_id="red_1", pose=WorldPose(2, 0, 0))
    scene.build()
    rates = dict(control_step_s=0.020, state_hz=80, observation_hz=observation_hz, rgbd_hz=rgbd_hz)
    custom = describe_hardware(scene.plant("blue_1"), **rates)
    default = describe_hardware(scene.plant("red_1"), **rates)
    manifest = tmp_path / "test-fixture/source/robot/robot.yaml"
    assert custom["driver"] == {
        "package": "fixture_driver",
        "executable": "seat_driver",
        "sha256": sha256(manifest.read_bytes()).hexdigest(),
    }
    for field in ("joints", "timing", "sensors", "actuation"):
        assert custom[field] == default[field]
    assert custom["topics"]["/vendor/cmd"] == {
        "type": "fixture_interface/msg/Command", "direction": "subscribe", "frequency_hz": 50, "qos": "reliable",
    }
    assert custom["topics"]["/vendor/state"] == {
        "type": "fixture_interface/msg/State", "direction": "publish", "frequency_hz": 80, "qos": "sensor_data",
    }
    assert custom["topics"]["/vendor/imu"]["qos"] == "reliable"
    assert {name: spec["frequency_hz"] for name, spec in custom["topics"].items()} == {
        "/vendor/cmd": 50, "/vendor/state": 80, "/vendor/clock": 80, "/vendor/imu": 80,
        **({"/vendor/observations": observation_hz} if observation_hz else {}),
        **({"/vendor/color": rgbd_hz} if rgbd_hz is not None else {}),
    }


def test_simulation_sensor_rates_cannot_exceed_compiled_physics_clock(fixture_robot_asset):
    scene = MujocoScene(timestep=0.002, configure_robot_spec=configure_virtual_hardware)
    scene.add_robot(fixture_robot_asset, robot_id="blue_1")
    plant = scene.build().plant("blue_1")
    rates = {"control_step_s": 0.020, "state_hz": 500, "observation_hz": 10}
    assert describe_hardware(plant, **rates)["timing"]["state_hz"] == 500
    for name in ("state_hz", "observation_hz", "rgbd_hz"):
        with pytest.raises(ValueError, match=rf"{name}=501 exceeds physics_hz=500"):
            describe_hardware(plant, **{**rates, name: 501})
