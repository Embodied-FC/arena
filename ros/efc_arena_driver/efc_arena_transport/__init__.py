"""A single authenticated Arena seat and its hardware wire contract."""

from __future__ import annotations

import asyncio
from array import array
from collections import Counter, OrderedDict
import json
import logging
import math
import os
from pathlib import Path
import ssl
import struct
from time import monotonic

import msgpack


ENV_NAME = "EFC_ARENA_ROBOT"
HEADER = struct.Struct("!I")
MAX_FRAME = 16 * 1024 * 1024
CONNECT_TIMEOUT = 5.0
SOURCE_TIMEOUT = 0.2  # Arena's command watchdog window in seconds.
PD_FIELDS = ("q", "dq", "kp", "kd", "tau")
JOINT_STATE_FIELDS = ("q", "dq", "ddq", "tau_est")
IMU_FIELDS = {"rpy": 3, "quaternion": 4, "gyro": 3, "acc": 3}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def integer(value, limit=(1 << 63) - 1):
    return type(value) is int and 0 <= value <= limit


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def vector(value, length=None):
    # Drivers may submit native Python arrays rather than lists.
    if (not isinstance(value, (list, tuple, array))
            or (length is not None and len(value) != length)
            or not all(map(number, value))):
        raise ValueError("unexpected vector length or non-finite number")
    return list(map(float, value))


def load_assignment(raw=None):
    """Read the private seat assigned by the launcher and validate the wire contract."""
    raw = os.environ.get(ENV_NAME) if raw is None else raw
    require(raw is not None, f"{ENV_NAME} is required")
    return validate_assignment(json.loads(raw))


def validate_assignment(seat):
    require(isinstance(seat, dict) and seat.get("transport") == "mtls", f"{ENV_NAME} must assign one mTLS seat")
    for field in ("robot_id", "host", "identity_dir"):
        require(isinstance(seat.get(field), str) and seat[field].strip(), f"assignment requires {field}")
    require(integer(seat.get("port"), 65535) and seat["port"] > 0, "invalid assignment port")
    require(seat.get("command_clock", "wall") in ("wall", "simulation"), "invalid assignment command_clock")
    hardware = seat["hardware"]
    require(hardware["schema_version"] == 1 and hardware["robot_id"] == seat["robot_id"],
            "invalid hardware descriptor version or robot_id")
    names = [joint["name"] for joint in hardware["joints"]]
    require(names and all(isinstance(name, str) and name for name in names) and len(set(names)) == len(names),
            "invalid hardware joint names")
    require(seat.get("joint_names", names) == names, "assigned joint_names differ from hardware.joints")
    require(seat.get("server_name", "arena.local") == "arena.local", "invalid Arena server name")
    actuation = hardware["actuation"]
    require(actuation["cmd_type"] == 1 and actuation["mode_codes"]["joint_pd"] == 1
            and actuation["command_constants"]["weight"] == 1.0, "unsupported joint_pd commands")
    return seat


async def read_frame(reader):
    try:
        (size,) = HEADER.unpack(await reader.readexactly(HEADER.size))
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            return None
        raise ValueError("truncated Arena frame header") from exc
    require(0 < size <= MAX_FRAME, f"invalid Arena frame size: {size}")
    try:
        frame = msgpack.unpackb(await reader.readexactly(size), raw=False)
    except asyncio.IncompleteReadError as exc:
        raise ValueError("truncated Arena frame body") from exc
    require(isinstance(frame, dict) and type(frame.get("version")) is int and frame["version"] == 1,
            "invalid Arena wire version or frame envelope")
    for field in ("generation", "stamp_ns", "sim_time_ns"):
        require(integer(frame.get(field)), f"invalid Arena {field}")
    return frame


def encode(frame):
    payload = msgpack.packb(frame, use_bin_type=True)
    return HEADER.pack(len(payload)) + payload


async def _await_with_timeout(awaitable, delay):
    """Bound an awaitable across Python 3.8 (Foxy) through 3.12+ (Jazzy/Kilted)."""
    timeout = getattr(asyncio, "timeout", None)
    if timeout is not None:
        async with timeout(delay):
            return await awaitable
    try:
        return await asyncio.wait_for(awaitable, timeout=max(0.0, delay))
    except asyncio.TimeoutError as exc:
        raise TimeoutError from exc


def init_ros(rclpy, *, context=None, args=None):
    """Initialize rclpy across Foxy, Humble, Jazzy, and Kilted.

    Disables rclpy's own signal handlers where SignalHandlerOptions exists
    (Humble+) so asyncio owns graceful shutdown. Returns whether rclpy signal
    handlers were disabled at init time.
    """
    kwargs = {}
    if args is not None:
        kwargs["args"] = args
    if context is not None:
        kwargs["context"] = context
    try:
        from rclpy.signals import SignalHandlerOptions
    except ImportError:
        rclpy.init(**kwargs)
        return False
    kwargs["signal_handler_options"] = SignalHandlerOptions.NO
    rclpy.init(**kwargs)
    return True


def shutdown_ros(rclpy, context=None):
    """Shut down rclpy or a Context cleanly across Foxy (no try_shutdown) and Humble+."""
    target = rclpy if context is None else context
    try_shutdown = getattr(target, "try_shutdown", None)
    if try_shutdown is not None:
        try_shutdown()
        return
    if target.ok():
        target.shutdown()


class StateWindow:
    """Only accepted states in the current generation and permission may source commands."""

    def __init__(self, names, referee_balance, *, command_clock="wall"):
        self.names = names
        self.referee_balance = referee_balance
        self.command_clock = command_clock
        self.sim_time = None
        self.context = None
        self.stamp = -1
        self.last_sent = -1
        self.sources = OrderedDict()

    def add(self, frame, now):
        generation, stamp = frame["generation"], frame["stamp_ns"]
        epoch = frame.get("permission_epoch", 0)
        restricted = frame.get("restricted", False)
        if self.referee_balance:
            require("permission_epoch" in frame and "restricted" in frame, "state is missing referee permission tags")
        require(integer(epoch) and type(restricted) is bool, "invalid Arena state permission tags")
        context = generation, epoch, restricted
        previous = self.context
        if previous is not None:
            if context[:2] < previous[:2]:
                return False
            require(context[:2] != previous[:2] or context == previous, "restriction changed without a permission epoch")
            if context == previous and stamp <= self.stamp:
                return False
        if context != previous:
            self.sources.clear()
            self.last_sent = -1
        sim_time = frame["sim_time_ns"] / 1e9 if self.command_clock == "simulation" and not frame["warmup"] else None
        if (sim_time is None) != (self.sim_time is None):
            # Sources sampled during warmup use a different clock from live debug states.
            self.sources.clear()
        self.sim_time = sim_time
        now = self.clock_time(now)
        self.context, self.stamp = context, stamp
        while self.sources and now - next(iter(self.sources.values())) >= SOURCE_TIMEOUT:
            self.sources.popitem(last=False)
        self.sources[stamp] = now
        return True

    def clock_time(self, now):
        return now if self.sim_time is None else self.sim_time

    def remaining(self, stamp, now):
        source = self.sources.get(stamp)
        return 0.0 if source is None else SOURCE_TIMEOUT - (self.clock_time(now) - source)

    def command(self, message, now):
        if self.context is None:
            raise ValueError("no state received")
        context = message.get("generation"), message.get("permission_epoch"), message.get("restricted")
        require(integer(context[0]) and integer(context[1]) and type(context[2]) is bool,
                "invalid command generation or permission")
        if context != self.context:
            raise ValueError("stale generation or permission")
        stamp = message.get("source_stamp_ns")
        require(integer(stamp), "invalid command source stamp")
        if stamp <= self.last_sent or self.remaining(stamp, now) <= 0:
            raise ValueError("stale, repeated or unknown source stamp")
        count = len(self.names)
        data = {field: vector(message.get(field), count) for field in PD_FIELDS}
        if any(abs(value) > 1e5 for values in data.values() for value in values):
            raise ValueError("position, velocity, gain or effort exceeds wire limits")
        if any(value < 0 for field in ("kp", "kd") for value in data[field]):
            raise ValueError("negative joint gain")
        self.last_sent = stamp
        return {
            "type": "cmd", "version": 1, "valid": True, "cmd_type": 1,
            "generation": context[0], "permission_epoch": context[1], "restricted": context[2],
            "source_stamp_ns": stamp, **data, "mode": [1] * count, "weight": [1.0] * count,
        }


class ArenaTransport:
    """Deliver accepted Arena hardware frames and forward tagged joint commands.

    Callbacks and ROS executor polling run in the same asyncio thread. A driver
    must retain the source tags from its own state sample and provide them when
    submitting a command; the transport never restamps a delayed command.
    """

    def __init__(self, seat, *, on_state, on_observation=None, on_camera=None, log=None):
        self.seat = validate_assignment(seat)
        self.log = logging.getLogger(__name__) if log is None else log
        hardware = seat["hardware"]
        self.names = [joint["name"] for joint in hardware["joints"]]
        self.camera = hardware["sensors"].get("head_camera", {})
        outputs = set(self.camera.get("outputs", ()))
        self.observation_enabled = "observation" in outputs
        self.rgbd_enabled = {"rgb8", "depth_f32"} <= outputs
        self.on_state, self.on_observation, self.on_camera = on_state, on_observation, on_camera
        self.window = StateWindow(
            self.names, "referee_balance_fields" in hardware["actuation"],
            command_clock=seat.get("command_clock", "wall"),
        )
        self.counts = Counter()
        self.rejected = Counter()
        self.last_sensor = {}
        self.pending_command = None
        self.draining_command = None
        self.live = False

    def submit_command(self, command):
        """Queue the most recent joint PD intent from this executor iteration."""
        self.pending_command = dict(command)

    def accept_state_source(self, frame):
        now = monotonic()
        if not self.window.add(frame, now):
            return False
        if self.draining_command is not None:
            context, stamp, transport = self.draining_command
            if self.window.context != context or self.window.remaining(stamp, now) <= 0:
                # Live debug deadlines may pass as physics advances during drain.
                transport.abort()
        return True

    def state(self, frame):
        require(frame["joint_names"] == self.names, "state joint order differs from the assigned hardware")
        require(type(frame["warmup"]) is bool, "state has invalid warmup flag")
        joints = {field: vector(frame[field], len(self.names)) for field in JOINT_STATE_FIELDS}
        axes = {field: vector(frame[field], length) for field, length in IMU_FIELDS.items()}
        head = vector(frame["head"], len(self.camera["joint_names"]) if "joint_names" in self.camera else None)
        previous_generation = self.window.context[0] if self.window.context else None
        if not self.accept_state_source(frame):
            self.counts["dropped_state"] += 1
            return
        if frame["generation"] != previous_generation:
            # Camera planes carry only their capture time. Keep their stamps
            # unique over this connection, even if the match resets mid-tick.
            self.last_sensor.pop("observation", None)
        self.on_state(dict(frame, **joints, **axes, head=head,
                           permission_epoch=self.window.context[1], restricted=self.window.context[2]))
        if not self.counts["state"]:
            self.log.info(f"EFC ROS seat ready: {self.seat['robot_id']} (first state; warmup={frame['warmup']})")
        if not self.live and not frame["warmup"]:
            self.log.info("EFC ROS first live state")
            self.live = True
        self.counts["state"] += 1

    def validate_camera(self, frame):
        width, height = self.camera["width"], self.camera["height"]
        fx, fy, cx, cy = self.camera["intrinsics"]
        k = [fx, 0.0, cx, 0.0, fy, cy, 0.0, 0.0, 1.0]
        require((width, height, k) == (frame["width"], frame["height"], frame["k"]),
                "camera frame calibration does not match assigned hardware")
        for field, step in zip(("rgb", "depth"), (width * 3, width * 4)):
            require(isinstance(frame[field], bytes) and len(frame[field]) == height * step,
                    f"invalid camera {field} payload")

    def dispatch(self, frame):
        kind = frame["type"]
        if kind == "state":
            self.state(frame)
            return
        require((kind == "observation" and self.observation_enabled) or (kind == "camera" and self.rgbd_enabled),
                "Arena sent an unsupported or unadvertised hardware frame")
        if (self.window.context is None or frame["generation"] != self.window.context[0]
                or frame["stamp_ns"] <= self.last_sensor.get(kind, -1)):
            self.counts[f"dropped_{kind}"] += 1
            return
        if kind == "camera":
            self.validate_camera(frame)
        callback = self.on_camera if kind == "camera" else self.on_observation
        if callback is not None:
            callback(frame)
        self.last_sensor[kind] = frame["stamp_ns"]
        if not self.counts[kind]:
            self.log.info(f"EFC ROS first {kind} frame")
        self.counts[kind] += 1

    async def receive(self, reader):
        first_deadline = asyncio.get_running_loop().time() + CONNECT_TIMEOUT
        try:
            while True:
                if self.counts["state"]:
                    frame = await read_frame(reader)
                else:
                    try:
                        delay = first_deadline - asyncio.get_running_loop().time()
                        frame = await _await_with_timeout(read_frame(reader), delay)
                    except (TimeoutError, asyncio.TimeoutError) as exc:
                        raise ValueError("timed out waiting for the first Arena state") from exc
                if frame is None:
                    break
                self.dispatch(frame)
                # A burst of already buffered frames must still let the executor run.
                await asyncio.sleep(0)
        except (ConnectionResetError, ssl.SSLEOFError):
            if not self.counts["state"]:
                raise
        require(self.counts["state"], "Arena closed the seat before sending state; check assignment and identity")
        self.log.info("EFC ROS seat disconnected")

    async def send(self, poll, ok, writer):
        while ok():
            poll()
            message, self.pending_command = self.pending_command, None
            if message is not None:
                try:
                    frame = self.window.command(message, monotonic())
                    packet = encode(frame)
                    stamp = frame["source_stamp_ns"]
                    remaining = self.window.remaining(stamp, monotonic())
                    require(remaining > 0, "stale, repeated or unknown source stamp")
                except ValueError as exc:
                    reason = str(exc)
                    if not self.rejected[reason]:
                        self.log.warning(f"EFC ROS rejected joint command: {reason}")
                    self.rejected[reason] += 1
                else:
                    self.draining_command = self.window.context, stamp, writer.transport
                    try:
                        # Bound transport backpressure by the source's remaining
                        # window, even if the simulation clock is paused.
                        async def write_and_drain():
                            writer.write(packet)
                            await writer.drain()

                        await _await_with_timeout(write_and_drain(), remaining)
                    except (TimeoutError, asyncio.TimeoutError, asyncio.CancelledError):
                        # A graceful close could flush a command that we can no longer track.
                        writer.transport.abort()
                        raise
                    finally:
                        self.draining_command = None
                    if not self.counts["command"]:
                        self.log.info("EFC ROS first command forwarded")
                    self.counts["command"] += 1
            await asyncio.sleep(0.002)

    async def run(self, *, poll, ok):
        """Run the bridge together with one nonblocking driver executor callback."""
        seat = self.seat
        identity = Path(seat["identity_dir"])
        context = ssl.create_default_context(cafile=str(identity / "ca.pem"))
        context.load_cert_chain(identity / "cert.pem", identity / "key.pem")
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(
                seat["host"], seat["port"], ssl=context, server_hostname="arena.local",
            ), timeout=CONNECT_TIMEOUT)
        except asyncio.TimeoutError as exc:
            raise TimeoutError("timed out connecting to Arena seat") from exc
        # asyncio's TLS transport pauses at size >= high, including an empty
        # buffer if high is zero. Never wait for the next sensor packet just
        # to release a command which TLS has already flushed.
        writer.transport.set_write_buffer_limits(high=1, low=0)
        self.log.info(f"EFC ROS seat connected: {seat['robot_id']} (mTLS)")
        tasks = (asyncio.create_task(self.receive(reader)), asyncio.create_task(self.send(poll, ok, writer)))
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                try:
                    task.result()
                except (BrokenPipeError, ConnectionResetError, ssl.SSLEOFError):
                    if not self.counts["state"]:
                        raise
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
            except (OSError, TimeoutError, asyncio.TimeoutError):
                writer.transport.abort()
            self.log.info(f"EFC ROS seat totals: {dict(self.counts)}, rejected commands: {dict(self.rejected)}")
