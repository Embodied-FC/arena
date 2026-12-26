"""Create a small robot body without downloading any assets."""

from hashlib import sha256
import json
import os
from pathlib import Path

MIXED_MATCH_BODIES = {"blue_1": "test-fixture/1.0.0", "red_1": "test-fixture-alt/1.0.0"}


def mixed_match_bodies(library: Path) -> dict[str, str]:
    return {
        "blue_1": install_body(library, motor_envelope=True),
        "red_1": install_body(library, name="test-fixture-alt", joint_names=("lift", "swing"), camera_size=(96, 64)),
    }


def mixed_match_environment(tmp_path: Path) -> dict[str, str]:
    if os.environ.get("EFC_TEST_ARCHIVED_BODIES") == "1":
        return {**os.environ, "EFC_ROBOT_ASSETS": os.environ["EFC_ROBOT_ASSETS"]}
    library = tmp_path / "assets"
    assert mixed_match_bodies(library) == MIXED_MATCH_BODIES
    return {**os.environ, "EFC_ROBOT_ASSETS": str(library)}


def install_body(
    library: Path, *,
    name: str = "test-fixture",
    joint_names: tuple[str, ...] = ("hinge",),
    camera_size: tuple[int, int] = (100, 100),
    motor_envelope: bool = False,
    ros_driver: bool = False,
) -> str:
    folder = library / name
    root = folder / "source" / "robot"
    root.mkdir(parents=True)
    segments = "".join(
        f'<body name="segment_{i}" pos="0 {i * .10} -0.12">'
        f'<joint name="{joint}" axis="0 1 0" range="-45 45"/>'
        '<geom pos="0 0 -0.055" size="0.04"/></body>'
        for i, joint in enumerate(joint_names)
    )
    motors = "".join(f'<motor name="{joint}" joint="{joint}" ctrlrange="-8 10"/>' for joint in joint_names)
    model = f"""\
<mujoco model="{name}">
  <worldbody>
    <body name="base" pos="0 0 0.4">
      <freejoint name="free"/>
      <geom size="0.1"/>
      <site name="lens"/>
      <site name="imu"/>
      {segments}
    </body>
  </worldbody>
  <actuator>{motors}</actuator>
  <sensor>
    <framepos name="position" objtype="site" objname="imu"/>
    <framequat name="orientation" objtype="site" objname="imu"/>
    <velocimeter name="linear-velocity" site="imu"/>
    <gyro name="angular-velocity" site="imu"/>
  </sensor>
</mujoco>
"""
    (root / "model.xml").write_text(model, encoding="utf-8")
    version = "1.0.0"
    width, height = camera_size
    count = len(joint_names)
    manifest = {
        "schema_version": 1, "robot": name, "product_version": version, "status": "ready",
        "artifacts": {"model_xml": {
            "root": "repository", "path": "model.xml", "sha256": sha256(model.encode()).hexdigest(),
        }},
        "profile": {
            "root_body_name": "base", "root_joint_name": "free", "head_body_name": "base",
            "imu_site_name": "imu", "actuator_names": list(joint_names),
            "default_joint_positions": [0.0] * count, "kp": [10.0] * count, "kd": [1.0] * count,
            "reset_base_height": 0.4, "physics_timestep": 0.002,
            "camera": {
                "parent_body_name": "base", "site_name": "lens", "position": [0, 0, 0],
                "quaternion_wxyz": [1, 0, 0, 0], "head_point": [0, 0, 0],
                "image_size": [width, height], "intrinsics": [width / 2, width / 2, width / 2, height / 2],
                "optical_to_head": [[0, 0, 1, 0], [-1, 0, 0, 0], [0, -1, 0, 0], [0, 0, 0, 1]],
            },
        },
    }
    if motor_envelope:
        manifest["motor_envelope"] = {
            "contract": "fixture-pd-v1", "curve": "fixture-curve",
            "joints": {joint: [9, 20, 10] for joint in joint_names},
        }
    if ros_driver:
        manifest["driver"] = {
            "package": "fixture_driver",
            "executable": "seat_driver",
            "topics": {
                "/vendor/state": {"type": "fixture_interface/msg/State", "source": "state", "qos": "sensor_data"},
                "/vendor/cmd": {"type": "fixture_interface/msg/Command", "source": "command", "qos": "reliable"},
                "/vendor/imu": {"type": "sensor_msgs/msg/Imu", "source": "imu", "qos": "reliable"},
                "/vendor/clock": {"type": "rosgraph_msgs/msg/Clock", "source": "clock", "qos": "sensor_data"},
                "/vendor/observations": {
                    "type": "fixture_interface/msg/Observation", "source": "observation", "qos": "sensor_data",
                },
                "/vendor/color": {"type": "sensor_msgs/msg/Image", "source": "camera", "qos": "sensor_data"},
            },
        }
        for path, text in {
            "driver/package.xml": '<package format="3"><name>fixture_driver</name></package>',
            "driver/setup.py": 'raise AssertionError("Arena must never import or execute driver code")',
            "driver/resource/fixture_driver": "",
            "driver/msg/Contract.msg": "uint32 generation\n",
        }.items():
            data = text.encode()
            file = root / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(data)
            manifest["artifacts"][path] = {"path": path, "sha256": sha256(data).hexdigest()}
    content = json.dumps(manifest).encode()
    (root / "robot.yaml").write_bytes(content)
    (folder / "install.json").write_text(json.dumps({
        "kind": "robot", "id": name, "version": version, "name": name,
        "repository": "local", "revision": "local", "license": "MIT",
        "path": "robot", "sha256": sha256(content).hexdigest(),
    }), encoding="utf-8")
    return f"{name}/{version}"
