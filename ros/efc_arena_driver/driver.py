#!/usr/bin/env python3
"""Bridge one assigned Arena seat to ROS 2. Requires rclpy, efc_interfaces and msgpack."""

from __future__ import annotations

import asyncio
from array import array
import json
import os
import signal
import sys

if __package__:
    # The repository's tests run the same sources without a colcon install.
    from .efc_arena_transport import ArenaTransport, ENV_NAME, IMU_FIELDS, JOINT_STATE_FIELDS, PD_FIELDS
    from .efc_arena_transport import init_ros, integer, load_assignment, number, require, shutdown_ros, vector
else:
    from efc_arena_transport import ArenaTransport, ENV_NAME, IMU_FIELDS, JOINT_STATE_FIELDS, PD_FIELDS
    from efc_arena_transport import init_ros, integer, load_assignment, number, require, shutdown_ros, vector


STATE_FIELDS = frozenset((
    "type", "version", "generation", "stamp_ns", "sim_time_ns", "permission_epoch",
    "restricted", "warmup", "joint_names", "head", *JOINT_STATE_FIELDS, *IMU_FIELDS,
))
TOPIC_TYPES = {
    "/low_state": "efc_interfaces/msg/LowState",
    "/low_cmd": "efc_interfaces/msg/LowCmd",
    "/clock": "rosgraph_msgs/msg/Clock",
    "/imu": "sensor_msgs/msg/Imu",
    "/observation": "efc_interfaces/msg/Observation",
    "/camera/color": "sensor_msgs/msg/Image",
    "/camera/depth": "sensor_msgs/msg/Image",
    "/camera/camera_info": "sensor_msgs/msg/CameraInfo",
    "/camera/metadata": "efc_interfaces/msg/Observation",
}


def assignment(raw):
    seat = load_assignment(raw)
    hardware = seat["hardware"]
    require("driver" not in hardware, "seat requires a body-specific ROS driver")
    imu = hardware["sensors"]["imu"]
    require(isinstance(imu["frame"], str) and imu["frame"], "invalid IMU frame")
    camera = hardware["sensors"].get("head_camera", {})
    outputs = set(camera.get("outputs", ()))
    expected = {"/low_state", "/low_cmd", "/clock", "/imu"}
    if "observation" in outputs:
        expected.add("/observation")
    if outputs & {"rgb8", "depth_f32"}:
        require({"rgb8", "depth_f32"} <= outputs, "expected both color and depth outputs")
        expected.update(topic for topic in TOPIC_TYPES if topic.startswith("/camera/"))
    if camera:
        require(all(integer(camera.get(key), (1 << 32) - 1) and camera[key] > 0
                    for key in ("width", "height")), "invalid camera dimensions")
        vector(camera["intrinsics"], 4)
    topics = hardware["topics"]
    require(isinstance(topics, dict) and expected == topics.keys(), "hardware.topics do not match the seat sensors")
    for topic, record in topics.items():
        command = topic == "/low_cmd"
        require(record["direction"] == ("subscribe" if command else "publish")
                and record["type"] == TOPIC_TYPES[topic]
                and record["qos"] == ("reliable" if command else "sensor_data")
                and number(record["frequency_hz"]) and record["frequency_hz"] > 0, f"unsupported declaration for {topic}")
    return seat


def ros_stamp(stamp_ns):
    from builtin_interfaces.msg import Time

    sec, nanosec = divmod(stamp_ns, 10**9)
    require(sec < (1 << 31), "Arena stamp is outside ROS Time range")
    return Time(sec=sec, nanosec=nanosec)


class SeatDriver:
    def __init__(self, node, seat):
        from efc_interfaces.msg import LowCmd, LowState, Observation
        from rclpy.qos import QoSProfile, ReliabilityPolicy
        from rosgraph_msgs.msg import Clock
        from sensor_msgs.msg import CameraInfo, Image, Imu

        hardware = seat["hardware"]
        self.imu_frame = hardware["sensors"]["imu"]["frame"]
        self.camera = hardware["sensors"].get("head_camera", {})
        self.transport = ArenaTransport(
            seat, on_state=self.state,
            on_observation=lambda frame: self.observation("/observation", frame),
            on_camera=self.rgbd, log=node.get_logger(),
        )
        classes = {cls.__name__: cls for cls in (LowCmd, LowState, Observation, Clock, CameraInfo, Image, Imu)}
        self.messages = {topic: classes[record["type"].rsplit("/", 1)[-1]] for topic, record in hardware["topics"].items()}
        self.publishers = {}
        for topic, cls in self.messages.items():
            # Topic declarations are relative to the node's namespace, which is / by default.
            if topic == "/low_cmd":
                self.subscription = node.create_subscription(cls, topic[1:], self.on_command, 1)
            else:
                qos = QoSProfile(depth=2, reliability=ReliabilityPolicy.BEST_EFFORT)
                self.publishers[topic] = node.create_publisher(cls, topic[1:], qos)

    def on_command(self, message):
        self.transport.submit_command({
            field: getattr(message, field)
            for field in ("generation", "permission_epoch", "restricted", "source_stamp_ns", *PD_FIELDS)
        })

    def publish(self, topic, **fields):
        message = self.messages[topic](**fields)
        self.publishers[topic].publish(message)

    def state(self, frame):
        from sensor_msgs.msg import Imu
        from std_msgs.msg import Header

        stamp = ros_stamp(frame["stamp_ns"])
        self.publish("/clock", clock=stamp)
        self.publish(
            "/low_state", generation=frame["generation"], stamp_ns=frame["stamp_ns"], sim_time_ns=frame["sim_time_ns"],
            permission_epoch=frame["permission_epoch"], restricted=frame["restricted"], warmup=frame["warmup"],
            joint_names=frame["joint_names"], head=frame["head"],
            **{key: frame[key] for key in (*JOINT_STATE_FIELDS, *IMU_FIELDS)},
            extra_json=json.dumps({key: value for key, value in frame.items() if key not in STATE_FIELDS},
                                  separators=(",", ":"), allow_nan=False),
        )
        imu = Imu(header=Header(stamp=stamp, frame_id=self.imu_frame))
        imu.orientation.w, imu.orientation.x, imu.orientation.y, imu.orientation.z = frame["quaternion"]
        imu.angular_velocity.x, imu.angular_velocity.y, imu.angular_velocity.z = frame["gyro"]
        imu.linear_acceleration.x, imu.linear_acceleration.y, imu.linear_acceleration.z = frame["acc"]
        self.publishers["/imu"].publish(imu)

    def observation(self, topic, fields):
        self.publish(topic, generation=fields["generation"], stamp_ns=fields["stamp_ns"],
                     sim_time_ns=fields["sim_time_ns"], data_json=json.dumps(fields, separators=(",", ":"), allow_nan=False))

    def rgbd(self, frame):
        from std_msgs.msg import Header

        width, height = self.camera["width"], self.camera["height"]
        fx, fy, cx, cy = self.camera["intrinsics"]
        k = [fx, 0.0, cx, 0.0, fy, cy, 0.0, 0.0, 1.0]
        width_bytes = (width * 3, width * 4)
        header = Header(stamp=ros_stamp(frame["stamp_ns"]), frame_id=self.camera["frame"])
        for topic, field, step, encoding in zip(
            ("/camera/color", "/camera/depth"), ("rgb", "depth"), width_bytes, ("rgb8", "32FC1"),
        ):
            self.publish(topic, header=header, width=width, height=height, encoding=encoding,
                         is_bigendian=0, step=step, data=array("B", frame[field]))
        self.publish("/camera/camera_info", header=header, width=width, height=height,
                     distortion_model="plumb_bob", d=[0.0] * 5, k=k,
                     r=[1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0],
                     p=[fx, 0.0, cx, 0.0, 0.0, fy, cy, 0.0, 0.0, 0.0, 1.0, 0.0])
        self.observation("/camera/metadata", {key: value for key, value in frame.items() if key not in ("rgb", "depth")})


async def run():
    loop = asyncio.get_running_loop()
    running = asyncio.current_task()
    stopping = False
    polling = False

    def stop():
        nonlocal stopping
        if not stopping:
            stopping = True
            if not polling:
                # Until the transport starts polling, its TLS connection can be blocked.
                running.cancel()

    import rclpy
    from rclpy.executors import SingleThreadedExecutor

    seat = assignment(os.environ.get(ENV_NAME))
    node = executor = None
    initialized = False
    try:
        # Keep ROS valid while the transport finishes polling, closing and logging.
        # On Foxy (no SignalHandlerOptions), install asyncio's handlers after init
        # so they replace rclpy's default handlers cleanly.
        init_ros(rclpy)
        initialized = True
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop)
        node = rclpy.create_node("efc_arena_driver")
        executor = SingleThreadedExecutor(context=node.context)
        executor.add_node(node)
        driver = SeatDriver(node, seat)

        def ok():
            nonlocal polling
            polling = True
            return not stopping and node.context.ok()

        await driver.transport.run(poll=lambda: executor.spin_once(timeout_sec=0), ok=ok)
    except asyncio.CancelledError:
        if not stopping:
            raise
    finally:
        if executor is not None:
            executor.shutdown()
        if node is not None:
            node.destroy_node()
        if initialized:
            shutdown_ros(rclpy)


def main():
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        return 0
    except (ValueError, KeyError, TypeError, OSError) as exc:
        print(f"EFC ROS driver error: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
