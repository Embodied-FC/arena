import asyncio
import json
import math
import os
from pathlib import Path
import shutil
import signal
import struct
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import msgpack

from ros.efc_arena_driver.driver import SeatDriver, assignment
from ros.efc_arena_driver.efc_arena_transport import (
    HEADER, SOURCE_TIMEOUT, ArenaTransport, StateWindow, _await_with_timeout,
    encode, init_ros, load_assignment, read_frame, shutdown_ros,
)


def command(stamp, generation=0, epoch=0, restricted=False, **fields):
    return {
        "source_stamp_ns": stamp, "generation": generation, "permission_epoch": epoch, "restricted": restricted,
        "q": [0.3, 0.4], "dq": [0.0, 0.0], "tau": [0.0, 0.0], "kp": [8.0, 9.0], "kd": [1.0, 2.0],
        **fields,
    }


class StateWindowTests(unittest.TestCase):
    def test_gate_uses_original_state_and_preserves_watchdog(self):
        window = StateWindow(["left", "right"], referee_balance=True)
        source = {"generation": 0, "stamp_ns": 1_000, "permission_epoch": 0, "restricted": False}
        with self.assertRaisesRegex(ValueError, "no state"):
            window.command(command(1_000), 0.0)
        self.assertTrue(window.add(source, 0.0))
        self.assertFalse(window.add(source, SOURCE_TIMEOUT + 1))
        with self.assertRaisesRegex(ValueError, "stale, repeated or unknown"):
            window.command(command(1_000), SOURCE_TIMEOUT)
        source.update(stamp_ns=2_000)
        window.add(source, 1.00)
        with self.assertRaisesRegex(ValueError, "length|non-finite"):
            window.command(command(2_000, kp=[1.0, math.nan]), 1.01)
        with self.assertRaisesRegex(ValueError, "negative joint gain"):
            window.command(command(2_000, kd=[1.0, -2.0]), 1.01)
        with self.assertRaisesRegex(ValueError, "exceeds wire limits"):
            window.command(command(2_000, tau=[0.0, 100_001.0]), 1.01)
        with self.assertRaisesRegex(ValueError, "stale, repeated or unknown"):
            window.command(command(2_001), 1.05)
        accepted = window.command(command(2_000), 1.05)
        self.assertEqual((accepted["permission_epoch"], accepted["source_stamp_ns"]), (0, 2_000))
        self.assertEqual((accepted["mode"], accepted["weight"]), ([1, 1], [1.0, 1.0]))
        with self.assertRaisesRegex(ValueError, "stale, repeated or unknown"):
            window.command(command(2_000), 1.06)
        self.assertTrue(window.add(dict(source, permission_epoch=1, restricted=True), 1.07))
        with self.assertRaisesRegex(ValueError, "stale generation or permission"):
            window.command(command(2_000), 1.08)
        with self.assertRaisesRegex(ValueError, "stale generation or permission"):
            window.command(command(2_000, epoch=1, restricted=False), 1.08)
        self.assertFalse(window.add(source, 1.09))
        self.assertTrue(window.command(command(2_000, epoch=1, restricted=True), 1.09)["restricted"])
        self.assertTrue(window.add(dict(source, generation=1, stamp_ns=500, permission_epoch=2), 2.0))
        with self.assertRaisesRegex(ValueError, "stale generation or permission"):
            window.command(command(2_000, epoch=1, restricted=True), 2.01)
        self.assertEqual(window.command(command(500, generation=1, epoch=2), 2.01)["generation"], 1)

    def test_disabled_referee_balance_keeps_deterministic_metadata(self):
        window = StateWindow(["left", "right"], referee_balance=False)
        window.add({"generation": 3, "stamp_ns": 123}, 0.0)
        self.assertEqual(window.context, (3, 0, False))
        wire = window.command(command(123, generation=3), 0.05)
        self.assertFalse(wire["restricted"])
        self.assertEqual(wire["source_stamp_ns"], 123)

    def test_debug_uses_wall_during_warmup_then_simulation_time(self):
        window = StateWindow(["left", "right"], referee_balance=False, command_clock="simulation")
        source = {"generation": 0, "stamp_ns": 1, "sim_time_ns": 0, "warmup": True}
        window.add(source, 0.0)
        with self.assertRaisesRegex(ValueError, "stale, repeated or unknown"):
            window.command(command(1), SOURCE_TIMEOUT)
        window.add(dict(source, stamp_ns=2), 2.0)
        live = dict(source, stamp_ns=3, sim_time_ns=10**9, warmup=False)
        window.add(live, 2.01)
        with self.assertRaisesRegex(ValueError, "stale, repeated or unknown"):
            window.command(command(2), 2.02)
        self.assertEqual(window.command(command(3), 200.0)["source_stamp_ns"], 3)

        window.add(dict(live, stamp_ns=4, sim_time_ns=1_010_000_000), 200.01)
        window.add(dict(live, stamp_ns=5, sim_time_ns=1_211_000_000), 200.02)
        with self.assertRaisesRegex(ValueError, "stale, repeated or unknown"):
            window.command(command(4), 200.02)


class BlockedWriter:
    def __init__(self):
        self.started = asyncio.Event()
        self.aborted = asyncio.Event()
        self.transport = SimpleNamespace(abort=self.aborted.set)
        self.write = Mock()

    async def drain(self):
        self.started.set()
        await self.aborted.wait()
        raise ConnectionResetError("queued command aborted")


class SendTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.transport = ArenaTransport(sample_seat(), on_state=Mock(), log=Mock())
        self.transport.submit_command(command(1))
        self.writer = BlockedWriter()

    async def send(self):
        await self.transport.send(lambda: None, lambda: True, self.writer)

    @unittest.skipUnless(shutil.which("openssl"), "requires openssl to issue temporary seat identities")
    async def test_paused_peer_needs_no_second_state_to_drain_a_command(self):
        from launcher.seat_identity import issue, server_options

        with TemporaryDirectory() as temp:
            root = Path(temp) / "match"
            issue(root, ["blue_1"])
            tls = server_options(root, ["blue_1"])["blue_1"]["tls_context"]
            connected = asyncio.get_running_loop().create_future()
            server = await asyncio.start_server(
                lambda reader, writer: connected.set_result((reader, writer)), "127.0.0.1", 0, ssl=tls,
            )
            seat = sample_seat()
            seat.update(identity_dir=str(root / "clients/blue_1"), host="127.0.0.1",
                        port=server.sockets[0].getsockname()[1], command_clock="simulation")
            seat["hardware"]["topics"] = {"/motor_target": {"type": "vendor_msgs/msg/Target", "frequency_hz": 50,
                                                           "direction": "subscribe", "qos": "reliable"}}
            seat["hardware"]["driver"] = {"package": "vendor_driver", "executable": "driver", "sha256": "a" * 64}

            def on_state(frame):
                transport.submit_command(command(frame["stamp_ns"], frame["generation"],
                                                 frame["permission_epoch"], frame["restricted"]))

            transport = ArenaTransport(load_assignment(json.dumps(seat)), on_state=on_state)
            async with server:
                running = asyncio.create_task(transport.run(poll=lambda: None, ok=lambda: True))
                peer = None
                try:
                    reader, peer = await _await_with_timeout(connected, 3)
                    peer.write(encode(dict(type="state", version=1, generation=1, stamp_ns=1,
                                           sim_time_ns=1000, warmup=False, permission_epoch=3, restricted=True,
                                           joint_names=["left", "right"], head=[0.3], q=[0.2, 0.3], dq=[0.1, 0.2],
                                           ddq=[0.4, 0.5], tau_est=[0.6, 0.7], rpy=[0.1, 0.2, 0.3],
                                           quaternion=[0.5, 0.1, 0.2, 0.3], gyro=[4., 5., 6.], acc=[7., 8., 9.])))
                    size, = HEADER.unpack(await _await_with_timeout(reader.readexactly(HEADER.size), 3))
                    wire = msgpack.unpackb(await _await_with_timeout(reader.readexactly(size), 3), raw=False)
                    self.assertEqual((wire["generation"], wire["permission_epoch"], wire["restricted"],
                                      wire["source_stamp_ns"], wire["q"]), (1, 3, True, 1, [0.3, 0.4]))
                    # No more packets arrive during a pause, including after
                    # the wall-time limit on a genuinely blocked TLS write.
                    await asyncio.sleep(SOURCE_TIMEOUT * 1.5)
                    if running.done():
                        await running
                        self.fail("driver disconnected while the simulation was paused")
                    self.assertEqual(transport.counts["command"], 1)
                finally:
                    if peer is not None:
                        peer.close()
                    running.cancel()
                    await asyncio.gather(running, return_exceptions=True)

    async def test_drain_stops_at_the_source_deadline(self):
        self.transport.window = StateWindow(["left", "right"], referee_balance=False)
        self.transport.window.add({"generation": 0, "stamp_ns": 1}, 0.0)
        with (patch("ros.efc_arena_driver.efc_arena_transport.monotonic", return_value=SOURCE_TIMEOUT - 0.02),
              patch("ros.efc_arena_driver.efc_arena_transport.asyncio.timeout", wraps=asyncio.timeout) as timeout):
            with self.assertRaises(TimeoutError):
                await self.send()
        self.assertAlmostEqual(timeout.call_args.args[0], 0.02)
        self.writer.write.assert_called_once()
        self.assertTrue(self.writer.aborted.is_set())
        self.assertEqual(self.transport.counts["command"], 0)

    async def test_python38_and_310_timeout_fallback_aborts_drain_and_receive(self):
        self.transport.window = StateWindow(["left", "right"], referee_balance=False)
        self.transport.window.add({"generation": 0, "stamp_ns": 1}, 0.0)
        with (patch("ros.efc_arena_driver.efc_arena_transport.monotonic", return_value=SOURCE_TIMEOUT - 0.02),
              patch.object(asyncio, "timeout", None, create=True)):
            with self.assertRaises(TimeoutError):
                await self.send()
        self.writer.write.assert_called_once()
        self.assertTrue(self.writer.aborted.is_set())
        self.assertEqual(self.transport.counts["command"], 0)

        reader = asyncio.StreamReader()
        with (patch("ros.efc_arena_driver.efc_arena_transport.CONNECT_TIMEOUT", 0.02),
              patch.object(asyncio, "timeout", None, create=True)):
            with self.assertRaisesRegex(ValueError, "timed out waiting for the first Arena state"):
                await self.transport.receive(reader)

    async def test_advancing_sim_time_aborts_a_buffered_command(self):
        self.transport.window = StateWindow(["left", "right"], referee_balance=False, command_clock="simulation")
        source = {"generation": 0, "stamp_ns": 1, "sim_time_ns": 10**9, "warmup": False}
        self.transport.accept_state_source(source)
        sending = asyncio.create_task(self.send())
        await asyncio.wait_for(self.writer.started.wait(), timeout=1.0)
        self.transport.accept_state_source(dict(source, stamp_ns=2, sim_time_ns=1_201_000_000))
        with self.assertRaises(ConnectionResetError):
            await sending
        self.assertTrue(self.writer.aborted.is_set())
        self.assertEqual(self.transport.counts["command"], 0)


class ReadFrameTests(unittest.IsolatedAsyncioTestCase):
    async def test_fragmented_header_and_coalesced_msgpack_frames(self):
        reader = asyncio.StreamReader()
        first = {"type": "state", "version": 1, "stamp_ns": 101, "sim_time_ns": 3, "generation": 2}
        second = dict(first, type="camera", rgb=b"\x00\x80\xff")
        packet = encode(first) + encode(second)
        reading = asyncio.create_task(read_frame(reader))
        reader.feed_data(packet[:2])
        await asyncio.sleep(0)
        self.assertFalse(reading.done())
        reader.feed_data(packet[2:])
        reader.feed_eof()
        self.assertEqual(await reading, first)
        self.assertEqual(await read_frame(reader), second)
        self.assertIsNone(await read_frame(reader))

    async def test_truncated_frame_is_not_clean_eof(self):
        for packet, reason in ((b"\x00\x01", "header"), (HEADER.pack(8) + b"\x00", "body")):
            with self.subTest(reason=reason):
                reader = asyncio.StreamReader()
                reader.feed_data(packet)
                reader.feed_eof()
                with self.assertRaisesRegex(ValueError, reason):
                    await read_frame(reader)


def sample_seat():
    topics = {
        "/low_cmd": ("efc_interfaces/msg/LowCmd", 50),
        "/low_state": ("efc_interfaces/msg/LowState", 100), "/imu": ("sensor_msgs/msg/Imu", 100),
        "/clock": ("rosgraph_msgs/msg/Clock", 100), "/observation": ("efc_interfaces/msg/Observation", 15),
        "/camera/color": ("sensor_msgs/msg/Image", 5), "/camera/depth": ("sensor_msgs/msg/Image", 5),
        "/camera/camera_info": ("sensor_msgs/msg/CameraInfo", 5),
        "/camera/metadata": ("efc_interfaces/msg/Observation", 5),
    }
    return {
        "robot_id": "blue_1", "host": "arena", "port": 4242, "identity_dir": "/identity", "transport": "mtls",
        "hardware": {
            "schema_version": 1, "robot_id": "blue_1", "joints": [{"name": "left"}, {"name": "right"}],
            "sensors": {
                "imu": {"frame": "base_imu"},
                "head_camera": {"joint_names": ["right"], "outputs": ["observation", "rgb8", "depth_f32"],
                                "frame": "optical", "width": 2, "height": 1, "intrinsics": [4., 5., 1., 0.5]},
            },
            "actuation": {"mode_codes": {"joint_pd": 1}, "cmd_type": 1, "command_constants": {"weight": 1.0},
                          "referee_balance_fields": ["permission_epoch", "restricted", "source_stamp_ns"]},
            "topics": {key: {"type": kind, "frequency_hz": rate,
                             "direction": "subscribe" if key == "/low_cmd" else "publish",
                             "qos": "reliable" if key == "/low_cmd" else "sensor_data"}
                       for key, (kind, rate) in topics.items()},
        },
    }


class AssignmentTests(unittest.TestCase):
    def test_custom_driver_is_refused_by_default_mapping(self):
        seat = sample_seat()
        seat["hardware"]["driver"] = {"package": "vendor_driver", "executable": "driver", "sha256": "a" * 64}
        with self.assertRaisesRegex(ValueError, "body-specific ROS driver"):
            assignment(json.dumps(seat))

    def test_assignment_validates_the_seat_command_clock(self):
        seat = dict(sample_seat(), command_clock="simulation")
        self.assertEqual(assignment(json.dumps(seat))["command_clock"], "simulation")
        with self.assertRaisesRegex(ValueError, "command_clock"):
            assignment(json.dumps(dict(seat, command_clock="ros")))

    def test_assignment_requires_mtls_and_checks_optional_topics(self):
        seat = sample_seat()
        seat["transport"] = "tcp"
        with self.assertRaisesRegex(ValueError, "mTLS"):
            assignment(json.dumps(seat))
        seat["transport"] = "mtls"
        seat["hardware"]["topics"].pop("/camera/metadata")
        with self.assertRaisesRegex(ValueError, "topics"):
            assignment(json.dumps(seat))
        del seat["hardware"]["sensors"]["head_camera"]
        for topic in list(seat["hardware"]["topics"]):
            if topic == "/observation" or topic.startswith("/camera/"):
                del seat["hardware"]["topics"][topic]
        self.assertEqual(assignment(json.dumps(seat)), seat)


class RosLifecycleCompatTests(unittest.TestCase):
    def test_foxy_without_signal_handler_options_or_try_shutdown(self):
        calls = []
        ok_state = [True]

        def fake_init(**kwargs):
            calls.append(("init", kwargs))

        def fake_shutdown():
            calls.append(("shutdown",))
            ok_state[0] = False

        fake_rclpy = SimpleNamespace(init=fake_init, ok=lambda: ok_state[0], shutdown=fake_shutdown)
        with patch.dict(sys.modules, {"rclpy.signals": None}):
            self.assertFalse(init_ros(fake_rclpy, args=[]))
        self.assertEqual(calls, [("init", {"args": []})])
        shutdown_ros(fake_rclpy)
        shutdown_ros(fake_rclpy)
        self.assertEqual(calls, [("init", {"args": []}), ("shutdown",)])

    def test_humble_and_newer_use_signal_handler_options_and_try_shutdown(self):
        calls = []
        sentinel = object()
        fake_signals = SimpleNamespace(SignalHandlerOptions=SimpleNamespace(NO=sentinel))
        fake_rclpy = SimpleNamespace(
            init=lambda **kwargs: calls.append(("init", kwargs)),
            try_shutdown=lambda: calls.append(("try_shutdown",)),
        )
        with patch.dict(sys.modules, {"rclpy.signals": fake_signals}):
            self.assertTrue(init_ros(fake_rclpy))
        shutdown_ros(fake_rclpy)
        self.assertEqual(calls, [("init", {"signal_handler_options": sentinel}), ("try_shutdown",)])


try:
    import rclpy
    import efc_interfaces.msg
except ImportError:
    rclpy = None


@unittest.skipIf(rclpy is None, "requires ROS runtime and generated efc_interfaces")
@unittest.skipUnless(shutil.which("openssl"), "requires openssl to issue temporary seat identities")
class RosShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_stop_while_connecting_and_after_first_state(self):
        from launcher.seat_identity import issue, server_options

        with TemporaryDirectory() as temp:
            identity = Path(temp) / "match"
            issue(identity, ["blue_1"])
            tls = server_options(identity, ["blue_1"])["blue_1"]["tls_context"]
            driver = Path(__file__).resolve().parents[1] / "efc_arena_driver" / "driver.py"
            seat = dict(sample_seat(), host="127.0.0.1", identity_dir=str(identity / "clients/blue_1"))
            for sig in (signal.SIGINT, signal.SIGTERM):
                for ready in (False, True):
                    with self.subTest(signal=sig.name, state_received=ready):
                        connected = asyncio.get_running_loop().create_future()
                        server = await asyncio.start_server(
                            lambda reader, writer: connected.set_result((reader, writer)), seat["host"], 0,
                            ssl=tls if ready else None,
                        )
                        async with server:
                            seat["port"] = server.sockets[0].getsockname()[1]
                            env = dict(os.environ, EFC_ARENA_ROBOT=json.dumps(seat),
                                       RCUTILS_LOGGING_USE_STDOUT="0", ROS_LOG_DIR=temp)
                            proc = await asyncio.create_subprocess_exec(
                                sys.executable, "-B", str(driver), env=env, stderr=asyncio.subprocess.PIPE,
                            )
                            peer = None
                            try:
                                reader, peer = await _await_with_timeout(connected, 5)
                                if ready:
                                    peer.write(encode(dict(
                                        type="state", version=1, generation=1, stamp_ns=1, sim_time_ns=1,
                                        warmup=False, permission_epoch=0, restricted=False,
                                        joint_names=["left", "right"], head=[0.0], q=[0.0, 0.0], dq=[0.0, 0.0],
                                        ddq=[0.0, 0.0], tau_est=[0.0, 0.0], rpy=[0.0, 0.0, 0.0],
                                        quaternion=[1.0, 0.0, 0.0, 0.0], gyro=[0.0, 0.0, 0.0], acc=[0.0, 0.0, 0.0],
                                    )))
                                    while line := await _await_with_timeout(proc.stderr.readline(), 5):
                                        if b"EFC ROS seat ready" in line:
                                            break
                                    else:
                                        self.fail("driver exited before accepting the first state")
                                proc.send_signal(sig)
                                _, stderr = await _await_with_timeout(proc.communicate(), 2)
                                await _await_with_timeout(reader.read(), 2)  # The peer sees EOF, even during the TLS handshake.
                                self.assertEqual(proc.returncode, 0, stderr.decode())
                                for error in (b"Traceback", b"context is invalid", b"wait set"):
                                    self.assertNotIn(error, stderr)
                                if ready:
                                    self.assertIn(b"EFC ROS seat totals: {'state': 1}", stderr)
                            finally:
                                if peer is not None:
                                    peer.close()
                                if proc.returncode is None:
                                    proc.kill()
                                    await proc.communicate()


@unittest.skipIf(rclpy is None, "requires ROS runtime and generated efc_interfaces")
class RosMappingTests(unittest.TestCase):
    def test_live_ros_receives_imu_clock_rgbd_and_typed_command(self):
        from rclpy.context import Context
        from rclpy.executors import SingleThreadedExecutor
        from rclpy.qos import qos_profile_sensor_data

        context = Context()
        rclpy.init(context=context)
        node = rclpy.create_node("driver", context=context)
        client = rclpy.create_node("consumer", context=context)
        executor = SingleThreadedExecutor(context=context)
        executor.add_node(node)
        executor.add_node(client)
        try:
            driver = SeatDriver(node, assignment(json.dumps(sample_seat())))
            received = {}

            def capture(topic):
                def callback(msg):
                    received[topic] = msg
                return callback

            for topic, cls in driver.messages.items():
                if topic != "/low_cmd":
                    client.create_subscription(cls, topic, capture(topic), qos_profile_sensor_data)
            low_cmd = driver.messages["/low_cmd"]
            cmd_pub = client.create_publisher(low_cmd, "/low_cmd", 1)

            def spin_until(done):
                deadline = monotonic() + 3.0
                while not done() and monotonic() < deadline:
                    executor.spin_once(timeout_sec=0.01)
                self.assertTrue(done())

            spin_until(lambda: cmd_pub.get_subscription_count() == 1
                       and all(pub.get_subscription_count() == 1 for pub in driver.publishers.values()))
            stamp = 10**9 + 7
            tags = {"generation": 4, "stamp_ns": stamp, "sim_time_ns": 123, "version": 1}
            state = dict(tags, type="state", permission_epoch=3, restricted=True, warmup=True,
                         joint_names=["left", "right"], head=[0.3], q=[0.2, 0.3], dq=[0.1, 0.2], ddq=[0.4, 0.5],
                         tau_est=[0.6, 0.7], rpy=[0.1, 0.2, 0.3], quaternion=[0.5, 0.1, 0.2, 0.3],
                         gyro=[4., 5., 6.], acc=[7., 8., 9.], removal_epoch=8)
            obs = dict(tags, type="observation", self_pose=[1., 2., 3.])
            camera = dict(tags, type="camera", width=2, height=1, k=[4., 0., 1., 0., 5., 0.5, 0., 0., 1.],
                          rgb=b"\x00\x99\xff\x11\x22\x33", depth=struct.pack("<2f", 1., 2.),
                          camera_pos_robot=[0.1, 0.2, 0.3])
            for sequence in (state, dict(obs, generation=3), obs, camera):
                driver.transport.dispatch(sequence)
            spin_until(lambda: received.keys() == driver.publishers.keys())
            self.assertEqual((received["/clock"].clock.sec, received["/clock"].clock.nanosec), (1, 7))
            self.assertEqual(json.loads(received["/low_state"].extra_json), {"removal_epoch": 8})
            imu = received["/imu"]
            self.assertEqual((imu.header.frame_id, imu.orientation.w, imu.orientation.x), ("base_imu", 0.5, 0.1))
            self.assertEqual((imu.angular_velocity.z, imu.linear_acceleration.z), (6.0, 9.0))
            self.assertEqual(json.loads(received["/observation"].data_json), obs)
            self.assertEqual(driver.transport.counts["dropped_observation"], 1)
            for topic, key, enc, step in (("/camera/color", "rgb", "rgb8", 6), ("/camera/depth", "depth", "32FC1", 8)):
                image = received[topic]
                self.assertEqual((image.encoding, image.step, image.is_bigendian), (enc, step, 0))
                self.assertEqual((image.header.stamp.nanosec, bytes(image.data)), (7, camera[key]))
            self.assertEqual(list(received["/camera/camera_info"].k), camera["k"])
            self.assertEqual(json.loads(received["/camera/metadata"].data_json),
                             {key: value for key, value in camera.items() if key not in ("rgb", "depth")})
            msg = low_cmd(**command(stamp, generation=4, epoch=3, restricted=True))
            cmd_pub.publish(msg)
            spin_until(lambda: driver.transport.pending_command is not None)
            source_time = driver.transport.window.sources[stamp]
            wire = driver.transport.window.command(driver.transport.pending_command, source_time + 0.01)
            self.assertEqual((wire["q"], wire["generation"], wire["source_stamp_ns"]), ([0.3, 0.4], 4, stamp))
            driver.transport.dispatch(dict(state, generation=5))
            driver.transport.dispatch(dict(camera, generation=5))
            self.assertEqual(driver.transport.counts["dropped_camera"], 1)
        finally:
            executor.shutdown()
            client.destroy_node()
            node.destroy_node()
            context.try_shutdown()


if __name__ == "__main__":
    unittest.main()
