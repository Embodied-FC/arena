"""Data declarations for seat-side ROS drivers, independent of the plant and ROS."""

from __future__ import annotations

import re
from dataclasses import dataclass


_PACKAGE = re.compile(r"[a-z][a-z0-9_]{0,62}")
_EXECUTABLE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
_TOPIC = re.compile(r"/(?:[A-Za-z_][A-Za-z0-9_]*/)*[A-Za-z_][A-Za-z0-9_]*")
_MSG = re.compile(r"[a-z][a-z0-9_]*/msg/[A-Za-z][A-Za-z0-9_]*")
_SOURCES = {"state", "command", "imu", "clock", "observation", "camera"}
_QOS = {"sensor_data", "reliable"}


@dataclass(frozen=True, slots=True)
class DriverTopic:
    name: str
    type: str
    source: str
    qos: str = "sensor_data"


@dataclass(frozen=True, slots=True)
class RosDriver:
    package: str
    executable: str
    topics: tuple[DriverTopic, ...]
    sha256: str | None = None


_EFC_DRIVER = RosDriver("efc_arena_driver", "driver", (
    DriverTopic("/low_state", "efc_interfaces/msg/LowState", "state"),
    DriverTopic("/low_cmd", "efc_interfaces/msg/LowCmd", "command", "reliable"),
    DriverTopic("/clock", "rosgraph_msgs/msg/Clock", "clock"),
    DriverTopic("/imu", "sensor_msgs/msg/Imu", "imu"),
    DriverTopic("/observation", "efc_interfaces/msg/Observation", "observation"),
    DriverTopic("/camera/color", "sensor_msgs/msg/Image", "camera"),
    DriverTopic("/camera/depth", "sensor_msgs/msg/Image", "camera"),
    DriverTopic("/camera/camera_info", "sensor_msgs/msg/CameraInfo", "camera"),
    DriverTopic("/camera/metadata", "efc_interfaces/msg/Observation", "camera"),
))


def parse_driver(data: object, manifest_sha256: str) -> RosDriver:
    if not isinstance(data, dict) or data.keys() != {"package", "executable", "topics"}:
        raise ValueError("driver requires package, executable and topics")

    package, executable, topics = data["package"], data["executable"], data["topics"]
    if not isinstance(package, str) or not _PACKAGE.fullmatch(package):
        raise ValueError("driver.package must be a ROS package name")
    if not isinstance(executable, str) or not _EXECUTABLE.fullmatch(executable):
        raise ValueError("driver.executable must be a ROS executable name")
    if not isinstance(topics, dict):
        raise ValueError("driver.topics must be a mapping of absolute ROS topic names")

    declarations = []
    for name, spec in topics.items():
        if not isinstance(name, str) or not _TOPIC.fullmatch(name):
            raise ValueError(f"driver.topics has an invalid absolute ROS topic name: {name!r}")
        if not isinstance(spec, dict) or spec.keys() != {"type", "source", "qos"}:
            raise ValueError(f"driver.topics[{name!r}] requires type, source and qos")
        msg, source, qos = spec["type"], spec["source"], spec["qos"]
        if not isinstance(msg, str) or not _MSG.fullmatch(msg):
            raise ValueError(f"driver.topics[{name!r}].type must be a ROS message type (package/msg/Message)")
        if not isinstance(source, str) or source not in _SOURCES:
            raise ValueError(f"driver.topics[{name!r}].source is unsupported")
        if not isinstance(qos, str) or qos not in _QOS:
            raise ValueError(f"driver.topics[{name!r}].qos must be sensor_data or reliable")
        declarations.append(DriverTopic(name, msg, source, qos))

    if not {"state", "command"}.issubset(topic.source for topic in declarations):
        raise ValueError("driver.topics must map both state and command sources")
    return RosDriver(package, executable, tuple(declarations), manifest_sha256)


def project_driver(hardware: dict, driver: RosDriver | None) -> dict:
    """Project available wire streams to the selected driver's ROS interface."""
    timing, sensors = hardware["timing"], hardware["sensors"]
    state_hz = timing["state_hz"]
    source_rates = {
        "state": state_hz,
        # At most one command can be forwarded for each state sample.
        "command": min(state_hz, timing["control_hz"]),
        "clock": state_hz,
        "imu": sensors["imu"]["frequency_hz"],
    }
    camera = sensors.get("head_camera", {})
    for output in camera.get("output_rates", {}).values():
        source_rates[output["wire_type"]] = output["frequency_hz"]

    ros = driver or _EFC_DRIVER
    topics = {
        topic.name: {
            "type": topic.type,
            "direction": "subscribe" if topic.source == "command" else "publish",
            "frequency_hz": source_rates[topic.source],
            "qos": topic.qos,
        }
        for topic in ros.topics if topic.source in source_rates
    }
    result = dict(hardware, topics=topics)
    if driver is not None:
        result["driver"] = {
            "package": driver.package, "executable": driver.executable, "sha256": driver.sha256,
        }
    return result
