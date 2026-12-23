"""Exercise the actual hardware TCP link against an articulated T2 scene."""

from contextlib import ExitStack, closing
import math
import os
from pathlib import Path
import runpy
import socket
import subprocess
import sys
import time
from types import SimpleNamespace

import msgpack
import numpy as np
import pytest

mujoco = pytest.importorskip("mujoco", reason="MuJoCo hardware requires mujoco")

from robocup_core.backends.mujoco import MujocoScene
from robocup_core.contracts import WorldPose
from robocup_core.hardware import GeometricObserver, T2HardwareSeat, configure_t2_hardware
from robocup_core.hardware.transport import HEADER, MAX_COMMAND_BYTES, SeatLink
from robots.t2 import hardware_asset
from robots.t2.profile import T2_PROFILE


@pytest.fixture
def hardware_scene():
    root = Path(__file__).resolve().parents[2]
    asset = hardware_asset(root)
    scene = MujocoScene(configure_robot_spec=configure_t2_hardware, timestep=0.002)
    scene.add_robot(asset, robot_id="blue_1", pose=WorldPose(-2.0, 0.0, 0.0))
    scene.add_robot(asset, robot_id="red_1", pose=WorldPose(2.0, 0.0, 1.23))
    scene.add_ball()
    return scene.build()


def _read_record(stream):
    def read_exact(size):
        buffer = bytearray()
        while len(buffer) < size:
            data = stream.read(size - len(buffer))
            assert data
            buffer.extend(data)
        return buffer

    (size,) = HEADER.unpack(read_exact(HEADER.size))
    return msgpack.unpackb(read_exact(size), raw=False)


def _send(peer, record):
    body = msgpack.packb(record, use_bin_type=True)
    peer.sendall(HEADER.pack(len(body)) + body)


def _command(*, generation=0, **fields):
    return {
        "type": "cmd", "version": 1, "valid": True, "cmd_type": 1, "generation": generation,
        "q": list(T2_PROFILE.default_joint_positions),
        "dq": [0.0] * 31, "tau": [0.0] * 31, "kp": [0.0] * 31,
        "kd": [0.0] * 31, "mode": [1] * 31, "weight": [1.0] * 31, **fields,
    }


def _until(seat, predicate, *, enabled=True):
    until = time.monotonic() + 1.0
    while not predicate():
        seat.before_step(enabled=enabled)
        assert time.monotonic() < until, "local hardware socket did not process the command"
        time.sleep(0.001)


def _warm_until(seat, predicate, *, clock_s):
    until = time.monotonic() + 2.0
    while not predicate():
        seat.warmup(clock_s=clock_s)
        assert time.monotonic() < until, "local hardware socket did not publish its warmup snapshot"
        time.sleep(0.001)


def test_link_exposes_only_local_state_and_simulation_time(hardware_scene):
    scene = hardware_scene
    packet = b"RGme\x13" + bytes(193)
    with (
        closing(T2HardwareSeat(scene.plant("red_1"), camera_hz=0)) as seat,
        socket.create_connection(seat.address, timeout=1) as peer,
        peer.makefile("rb") as stream,
    ):
        seat.publish_game_controller(packet)
        _warm_until(seat, lambda: seat.state_count > 0, clock_s=0.5)
        controller = _read_record(stream)
        warmup = _read_record(stream)
        assert controller == {"type": "game_controller", "version": 1, "data": packet}
        assert warmup["warmup"] is True
        assert warmup["stamp_ns"] == 1_500_000_000
        assert warmup["sim_time_ns"] == 0
        assert warmup["generation"] == 0
        assert warmup["rpy"][2] == pytest.approx(0, abs=1e-6)
        assert warmup["joint_names"] == list(T2_PROFILE.actuator_names)
        assert set(warmup) == {
            "type", "version", "stamp_ns", "sim_time_ns", "generation", "warmup",
            "joint_names", "q", "dq", "ddq", "tau_est", "head",
            "rpy", "quaternion", "gyro", "acc",
        }
        assert len(warmup["q"]) == len(warmup["dq"]) == len(warmup["tau_est"]) == 31
        scene.step(5)
        seat.after_step()
        playing = _read_record(stream)
        assert not playing["warmup"]
        assert playing["sim_time_ns"] == 10_000_000
        assert playing["stamp_ns"] - warmup["stamp_ns"] == playing["sim_time_ns"]
        assert seat.ros_clock_ns == seat.last_state_stamp_ns == playing["stamp_ns"]
        assert seat.ros_warmup_offset_ns == 500_000_000
        assert len(playing["acc"]) == 3 and np.isfinite(playing["acc"]).all()
        assert seat.diagnostics()["transport"]["frames_sent"] == {"game_controller": 1, "state": 2}


def test_shared_sensor_batch_matches_private_frames(hardware_scene, monkeypatch):
    scene = hardware_scene
    wall_clock = 0.0
    monkeypatch.setattr("robocup_core.hardware.t2.time", SimpleNamespace(monotonic=lambda: wall_clock))
    monkeypatch.setattr(T2HardwareSeat, "_camera_message", T2HardwareSeat._camera_metadata)
    copy_data, forward = mujoco.mj_copyData, mujoco.mj_forward
    copies, forwards = [], []

    def spy_copy(dest, model, source):
        assert dest is not scene.data and source is scene.data
        copies.append(dest)
        return copy_data(dest, model, source)

    def spy_forward(model, data):
        assert data is not scene.data
        forwards.append(data)
        return forward(model, data)

    monkeypatch.setattr(mujoco, "mj_copyData", spy_copy)
    monkeypatch.setattr(mujoco, "mj_forward", spy_forward)

    with ExitStack() as stack:
        groups = []
        for provider in (scene.forwarded_sensor_data, None):
            group = []
            for team, name in enumerate(("blue_1", "red_1"), 1):
                seat = stack.enter_context(closing(T2HardwareSeat(
                    scene.plant(name), team_id=team, rgbd=True, camera_hz=100,
                    observer=GeometricObserver(scene, name), sensor_data=provider,
                )))
                peer = stack.enter_context(socket.create_connection(seat.address, timeout=1))
                group.append((seat, stack.enter_context(peer.makefile("rb"))))
            groups.append(group)

        def compare_frames(*, warmup, sim_ns, stamp_ns):
            for (shared, shared_stream), (private, private_stream) in zip(*groups):
                assert shared.state_count == private.state_count
                for kind in ("state", "observation", "camera"):
                    actual = _read_record(shared_stream)
                    assert actual == _read_record(private_stream)
                    assert (actual["type"], actual["sim_time_ns"], actual["stamp_ns"]) == (
                        kind, sim_ns, stamp_ns,
                    )
                    if kind == "state":
                        assert actual["warmup"] is warmup

        def sample_all(*, warmup):
            before = len(copies)
            # Compare live integration inputs and derived fields after all samples.
            arrays = [scene.data.qpos, scene.data.qvel, scene.data.ctrl, scene.data.qacc_warmstart,
                      scene.data.qacc, scene.data.sensordata, scene.data.xpos, scene.data.cam_xmat]
            originals = [array.copy() for array in arrays]
            now = scene.data.time
            for group in groups:
                for seat, _ in group:
                    if warmup:
                        seat.warmup(clock_s=0.5)
                    else:
                        seat.after_step()
            for array, original in zip(arrays, originals):
                np.testing.assert_array_equal(array, original)
            assert scene.data.time == now
            return len(copies) - before

        with scene.sensor_batch():
            assert sample_all(warmup=True) == 3  # One shared forward and two private controls.
        compare_frames(warmup=True, sim_ns=0, stamp_ns=1_500_000_000)

        contributions = []
        scene.step(6, after_step=lambda: contributions.append(sample_all(warmup=False)))
        assert contributions == [3, 0, 0, 0, 0, 3]
        for sim_ns in (2_000_000, 12_000_000):
            compare_frames(warmup=False, sim_ns=sim_ns, stamp_ns=1_500_000_000 + sim_ns)
        assert copies == forwards
        assert copies[0] is copies[3] is copies[6]


def test_sensor_batch_refreshes_at_same_time_after_referee_resets(hardware_scene):
    scene = hardware_scene
    plant = scene.plant("blue_1")
    root, ball = plant.binding.root_body_id, scene.ball_body_id
    with scene.sensor_batch():
        assert scene.forwarded_sensor_data().xpos[root, 0] == pytest.approx(-2.0)
        plant.referee_reset(WorldPose(-3.0, 0.0, 0.0))
        assert scene.forwarded_sensor_data().xpos[root, 0] == pytest.approx(-3.0)
        scene.place_ball((-1.0, 0.0, 0.11))
        copied = scene.forwarded_sensor_data()
        assert copied.time == scene.sim_time == 0.0
        np.testing.assert_allclose(copied.xpos[ball], (-1.0, 0.0, 0.11))
    scene.reset()
    with scene.sensor_batch():
        copied = scene.forwarded_sensor_data()
        assert copied.time == scene.sim_time == 0.0
        np.testing.assert_allclose(copied.xpos[ball], (0.0, 0.0, 0.11))
        assert copied.xpos[root, 0] == pytest.approx(-2.0)


def test_serial_lowcmd_effort_limits_and_reset_barrier(hardware_scene):
    scene = hardware_scene
    blue, red = scene.plant("blue_1"), scene.plant("red_1")
    actuator, other = blue.binding.actuator_ids[0], red.binding.actuator_ids[0]
    with closing(T2HardwareSeat(blue, camera_hz=0)) as seat:
        with socket.create_connection(seat.address, timeout=1) as peer:
            _send(peer, _command(dq=[1.0] + [0.0] * 30, kd=[3.0] + [0.0] * 30))
            _until(seat, lambda: seat.command_count == 1)
            blue.apply_control()
            assert scene.data.ctrl[actuator] == pytest.approx(3.0)
            assert scene.data.ctrl[other] == 0.0

            _send(peer, _command(tau=[100.0] + [0.0] * 30))
            _until(seat, lambda: seat.command_count == 2)
            blue.apply_control()
            assert scene.data.ctrl[actuator] == pytest.approx(22.0)

            # Referee reset in-place even though no physics step ran.
            blue.referee_reset(WorldPose(-2.0, 0.0, 2.0))
            _send(peer, _command(tau=[100.0] + [0.0] * 30))
            _until(seat, lambda: seat.stale_command_count == 1)
            assert seat.generation == 1
            assert seat.command_count == 2
            assert seat.invalid_command_count == 0
            blue.apply_control()
            assert scene.data.ctrl[actuator] == pytest.approx(0.0)

            # An invalid frame is not excused by an old generation.
            invalid = [
                _command(generation=2),
                _command(generation=-1),
                _command(generation=True),
                _command(generation=0, q=[]),
                _command(generation=0, kd=[-1.0] * 31),
            ]
            for count, command in enumerate(invalid, 1):
                _send(peer, command)
                _until(seat, lambda: seat.invalid_command_count == count)
                assert seat.stale_command_count == 1
                assert seat.command_count == 2

            _send(peer, _command(generation=1, tau=[4.0] + [0.0] * 30))
            _until(seat, lambda: seat.command_count == 3)
            seat.before_step(enabled=False)
            blue.apply_control()
            assert scene.data.ctrl[actuator] == pytest.approx(0.0)
            assert seat.referee_hold_steps == 1
            seat.before_step()
            blue.apply_control()
            assert scene.data.ctrl[actuator] == pytest.approx(4.0)

        _until(seat, lambda: not seat.connected)
        blue.apply_control()
        assert scene.data.ctrl[actuator] == pytest.approx(0.0)
        assert seat.watchdog_hold_steps > 0
        evidence = seat.diagnostics()
        assert evidence["unavailable_events"] == {
            "reset": 1, "stale_generation": 1, "invalid_command": 5, "disconnected": 1,
        }
        assert evidence["stale_command_count"] == 1
        assert evidence["hold_steps_by_reason"]["stale_generation"] > 0
        assert evidence["hold_steps_by_reason"]["referee"] == 1
        assert evidence["hold_steps_by_reason"]["disconnected"] > 0
        assert evidence["first_applied_sim_ns"] == 0
        assert evidence["max_command_receive_gap_s"] > 0
        assert evidence["zero_gain_commands"] == 2
        assert 0 < evidence["zero_gain_applied_steps"] < seat.applied_command_steps
        assert evidence["first_zero_gain_applied_sim_ns"] == 0


def test_watchdog_expires_a_command_without_disconnecting(hardware_scene):
    plant = hardware_scene.plant("blue_1")
    actuator = plant.binding.actuator_ids[0]
    with (
        closing(T2HardwareSeat(plant, camera_hz=0, command_timeout_s=0.03)) as seat,
        socket.create_connection(seat.address, timeout=1) as peer,
    ):
        _send(peer, _command(tau=[7.0] + [0.0] * 30))
        _until(seat, lambda: seat.command_count == 1)
        plant.apply_control()
        assert plant.data.ctrl[actuator] == pytest.approx(7.0)
        previous_holds = seat.watchdog_hold_steps
        _until(seat, lambda: seat.watchdog_hold_steps > previous_holds)
        plant.apply_control()
        assert plant.data.ctrl[actuator] == pytest.approx(0.0)
        assert seat.connected
        evidence = seat.diagnostics()
        assert evidence["unavailable_events"] == {"expired": 1}
        assert evidence["hold_steps_by_reason"]["expired"] > 0
        assert 0 <= evidence["max_applied_receive_age_s"] < 0.03


def test_motor_envelope_clips_each_substep_and_keeps_static_wrist_cap(hardware_scene):
    plant = hardware_scene.plant("blue_1")
    plain = hardware_scene.plant("red_1")
    head_index = T2_PROFILE.actuator_names.index("aa_head_yaw_joint")
    wrist_index = T2_PROFILE.actuator_names.index("left_wrist_pitch_joint")
    rpm_to_rad_per_sec = 2.0 * math.pi / 60.0
    knee = 122.0 * rpm_to_rad_per_sec
    speed = 177.0 * rpm_to_rad_per_sec
    command = _command(tau=[100.0] * 31, kp=[10.0] * 31, kd=[1.0] * 31)

    def effort_target(robot, joint_index):
        return robot.data.ctrl[robot.binding.actuator_ids[joint_index]]

    def set_head_velocity(value):
        for robot in (plant, plain):
            robot.data.qvel[robot.binding.qvel_addresses[head_index]] = value
            robot.apply_control()

    with (
        closing(T2HardwareSeat(plant, camera_hz=0, motor_envelope=True)) as seat,
        closing(T2HardwareSeat(plain, camera_hz=0)) as default,
        socket.create_connection(seat.address, timeout=1) as peer,
        socket.create_connection(default.address, timeout=1) as other,
    ):
        _send(peer, command)
        _send(other, command)
        _until(seat, lambda: seat.command_count == 1)
        _until(default, lambda: default.command_count == 1)

        set_head_velocity(knee)
        assert effort_target(plant, head_index) == pytest.approx(22.0)
        set_head_velocity((speed + knee) / 2)
        assert effort_target(plant, head_index) == pytest.approx(11.0)
        set_head_velocity(-speed)
        assert effort_target(plant, head_index) == pytest.approx(0.0)
        assert effort_target(plain, head_index) == pytest.approx(22.0)
        assert effort_target(plant, wrist_index) == pytest.approx(21.0)
        plant.data.qvel[plant.binding.qvel_addresses[wrist_index]] = -(speed + knee) / 2
        plant.apply_control()
        assert effort_target(plant, wrist_index) == pytest.approx(11.0)

        # The serial asset's static cap still wins at low speeds. At 90% of
        # the way from knee to maximum velocity, the official curve wins.
        for axis, ratio, cap, reduced in (("pitch", 0.7, 60.0, 13.2), ("roll", 1.0, 20.0, 7.2)):
            ankle = T2_PROFILE.actuator_names.index(f"left_ankle_{axis}_joint")
            assert effort_target(plant, ankle) == pytest.approx(cap)
            plant.data.qvel[plant.binding.qvel_addresses[ankle]] = (123 + 0.9 * 104) * ratio * rpm_to_rad_per_sec
            plant.apply_control()
            assert effort_target(plant, ankle) == pytest.approx(reduced)
        assert seat.command_count == default.command_count == 1
        assert seat.diagnostics()["motor_envelope"] is True
        assert default.diagnostics()["motor_envelope"] is False

        seat.before_step(enabled=False)
        plant.apply_control()
        assert effort_target(plant, head_index) == pytest.approx(0.0)


def test_motor_envelope_runs_without_legacy_motion_imports():
    # A fresh interpreter catches imports even if other tests preload motion.
    script = """
import importlib.abc
import sys

class RejectLegacyMotion(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        package, *parts = fullname.split(".")
        if package == "torch" or (
            package == "robots" and {"motion", "policies", "skills"}.intersection(parts)
        ):
            raise AssertionError(f"Hardware imported legacy motion: {fullname}")

sys.meta_path.insert(0, RejectLegacyMotion())
import pytest
raise SystemExit(pytest.main(["-q", sys.argv[1]]))
"""
    root = Path(__file__).resolve().parents[2]
    case = f"{__file__}::test_motor_envelope_clips_each_substep_and_keeps_static_wrist_cap"
    result = subprocess.run(
        [sys.executable, "-c", script, case],
        cwd=root,
        env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_match_ready_requires_current_command(hardware_scene):
    runner = Path(__file__).resolve().parents[2] / "scripts/run_roboverse_hardware_match.py"
    seat_status = runpy.run_path(str(runner))["seat_status"]
    name = "blue_1"
    plant = hardware_scene.plant(name)
    with closing(T2HardwareSeat(plant, observer=lambda _: {})) as seat:
        def status(*, started=False, delay=0.0):
            return seat_status(
                name, seat, {name}, None, now=time.monotonic() + delay, rgbd=False, started=started,
            )

        assert status() == "connecting"
        with socket.create_connection(seat.address, timeout=1) as peer:
            # These share a send so that a warmup polling cycle can accept both.
            idle = {"type": "cmd", "version": 1, "valid": False}
            bodies = (msgpack.packb(record, use_bin_type=True) for record in (_command(), idle))
            peer.sendall(b"".join(HEADER.pack(len(body)) + body for body in bodies))
            _warm_until(seat, lambda: "explicit_idle" in seat.diagnostics()["unavailable_events"], clock_s=0.1)
            assert seat.command_count == 1
            assert seat.state_count and seat.observation_count
            assert status() == "connecting"
            assert status(started=True) == "hold"

            _send(peer, _command())
            _warm_until(seat, lambda: seat.command_count == 2, clock_s=0.2)
            assert status() == "ready"
            assert status(delay=1.0) == "connecting"

            plant.referee_reset(WorldPose(-2.0, 0.0, 0.0))
            assert status() == "connecting"
            _send(peer, _command())
            _warm_until(seat, lambda: seat.stale_command_count == 1, clock_s=0.3)
            assert status() == "connecting"
            _send(peer, _command(generation=1))
            _warm_until(seat, lambda: seat.command_count == 3, clock_s=0.4)
            assert status() == "ready"

        _warm_until(seat, lambda: not seat.connected, clock_s=0.5)
        assert status(started=True) == "disconnected"
        with socket.create_connection(seat.address, timeout=1):
            _warm_until(seat, lambda: seat.connected, clock_s=0.6)
            assert seat.command_count == 3
            assert status() == "connecting"


def test_motor_envelope_requires_static_motor_limits(hardware_scene):
    plant = hardware_scene.plant("blue_1")
    plant.model.opt.disableflags |= int(mujoco.mjtDisableBit.mjDSBL_CLAMPCTRL)
    with pytest.raises(ValueError, match="static MJCF torque limits"):
        T2HardwareSeat(plant, camera_hz=0, motor_envelope=True)


def test_hold_diagnostics_distinguish_idle_invalid_and_unavailable(hardware_scene):
    plant = hardware_scene.plant("blue_1")
    with closing(T2HardwareSeat(plant, camera_hz=0)) as seat:
        seat.before_step()
        with socket.create_connection(seat.address, timeout=1) as peer:
            _until(seat, lambda: seat.connected)
            _send(peer, _command())
            _until(seat, lambda: seat.command_count == 1)
            plant.referee_reset(WorldPose(-2.0, 0.0, 0.0))
            seat.before_step()
            _send(peer, {"type": "cmd", "version": 1, "valid": False})
            _until(seat, lambda: "explicit_idle" in seat.diagnostics()["hold_steps_by_reason"])
            _send(peer, _command(generation=1, q=[0.0]))
            _until(seat, lambda: seat.invalid_command_count == 1)
            peer.sendall(HEADER.pack(MAX_COMMAND_BYTES + 1))
            _until(seat, lambda: not seat.connected)

        evidence = seat.diagnostics()
        assert evidence["unavailable_events"] == {
            "reset": 1, "explicit_idle": 1, "invalid_command": 1, "invalid_frame": 1,
        }
        assert set(evidence["hold_steps_by_reason"]) == {
            "disconnected", "no_command", "reset", "explicit_idle", "invalid_command", "invalid_frame",
        }
        assert sum(evidence["hold_steps_by_reason"].values()) == seat.watchdog_hold_steps
        assert set(evidence["first_hold_sim_ns"].values()) == {0}
        assert evidence["transport"]["frame_errors"] == 1
        assert evidence["transport"]["connections"] == 1


def test_transport_reports_replaced_queued_frames():
    with closing(SeatLink("127.0.0.1", 0)) as link:
        with socket.create_connection(link.address, timeout=1) as peer, peer.makefile("rb") as stream:
            deadline = time.monotonic() + 1.0
            while not link.connected:
                link.receive()
                assert time.monotonic() < deadline
                time.sleep(0.001)
            for stamp in (10, 20, 30):
                link.publish({"type": "state", "stamp_ns": stamp})
            link.flush()
            assert _read_record(stream) == {"type": "state", "stamp_ns": 30}
            evidence = link.diagnostics()
            assert evidence["frames_replaced"] == {"state": 2}
            assert evidence["frames_sent"] == {"state": 1}


def test_rgbd_uses_independent_staggered_cadences_during_warmup_and_play(hardware_scene, monkeypatch):
    from robocup_core.hardware import t2

    now = 10.0
    monkeypatch.setattr(t2, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(T2HardwareSeat, "_camera_message", lambda seat, data, stamp: {
        "type": "camera", "stamp_ns": stamp, "sim_time_ns": round(data.time * 1e9),
    })
    scene = hardware_scene
    with ExitStack() as stack:
        seats, streams = [], []
        for name, phase_s in (("blue_1", 0), ("red_1", 0.1)):
            seat = stack.enter_context(closing(T2HardwareSeat(
                scene.plant(name), state_hz=5, camera_hz=5, rgbd=True, rgbd_hz=2.5,
                rgbd_phase_s=phase_s, observer=lambda _: {},
            )))
            peer = stack.enter_context(socket.create_connection(seat.address, timeout=1))
            seats.append(seat)
            streams.append(stack.enter_context(peer.makefile("rb")))

        def check_records(start_ns, *, warmup):
            for seat, stream, camera_ticks in zip(seats, streams, ([0, 4, 8], [1, 5])):
                samples = {"state": [], "observation": [], "camera": []}
                for _ in range(10 + len(camera_ticks)):
                    record = _read_record(stream)
                    samples[record["type"]].append(record["stamp_ns"])
                    if record["type"] == "camera":
                        assert record["sim_time_ns"] == (0 if warmup else record["stamp_ns"] - start_ns)
                ticks = {kind: [(stamp - start_ns) / 1e8 for stamp in stamps]
                         for kind, stamps in samples.items()}
                assert ticks == {
                    "state": [0, 2, 4, 6, 8], "observation": [0, 2, 4, 6, 8], "camera": camera_ticks,
                }
                assert seat.camera_count == len(camera_ticks) * (1 if warmup else 2)

        for tick in range(9):
            elapsed = tick / 10
            now = 10.0 + elapsed
            for seat in seats:
                seat.warmup(clock_s=elapsed)
        check_records(1_000_000_000, warmup=True)

        for tick in range(9):
            if tick:
                scene.step(50)
            for seat in seats:
                seat.after_step()
        check_records(1_800_000_000, warmup=False)


@pytest.mark.skipif(os.environ.get("T2_TEST_RGBD") != "1", reason="requires an offscreen GL context")
def test_render_pinhole_rgb_and_metric_depth(hardware_scene):
    scene = hardware_scene
    center_optical = np.array([-0.22, 0.13, 1.8])
    camera = scene.model.camera("hardware_camera").id
    center_gl = center_optical * [1, -1, -1]
    wpos = scene.data.cam_xpos[camera] + scene.data.cam_xmat[camera].reshape(3, 3) @ center_gl
    scene.place_ball(wpos)
    ball_geom_id = scene.model.geom("ball_geom").id
    scene.model.geom_rgba[ball_geom_id] = [1.0, 0.1, 0.0, 1.0]
    with (
        closing(T2HardwareSeat(
            scene.plant("blue_1"), rgbd=True, observer=lambda _: {"objects": []},
        )) as seat,
        socket.create_connection(seat.address, timeout=3) as peer,
        peer.makefile("rb", buffering=0) as stream,
    ):
        _warm_until(seat, lambda: seat.camera_count > 0, clock_s=0.0)
        state = _read_record(stream)
        observation = _read_record(stream)
        assert observation["type"] == "observation"
        assert observation["objects"] == []
        # The first camera packet can span several nonblocking writes.
        rgbd_size = 544 * 448 * 7 + 2048
        raw = bytearray()
        peer.setblocking(False)
        deadline = time.monotonic() + 3
        expected = None
        while expected is None or len(raw) < HEADER.size + expected:
            assert time.monotonic() < deadline, f"camera stalled with {len(raw)} bytes"
            try:
                raw.extend(peer.recv(rgbd_size))
            except BlockingIOError:
                pass
            seat.after_step()
            if expected is None and len(raw) >= HEADER.size:
                (expected,) = HEADER.unpack_from(raw)
        packet = msgpack.unpackb(raw[HEADER.size:HEADER.size + expected], raw=False)
        assert packet["type"] == "camera"
        assert packet["stamp_ns"] == state["stamp_ns"]
        width, height = packet["width"], packet["height"]
        assert (width, height) == (544, 448)
        assert np.linalg.norm(packet["camera_quat_robot"]) == pytest.approx(1.0)
        rgb = np.frombuffer(packet["rgb"], np.uint8).reshape(height, width, 3)
        depth = np.frombuffer(packet["depth"], "<f4").reshape(height, width)
        fx, _, cx, _, fy, cy, *_ = packet["k"]
        px = round(cx + fx * center_optical[0] / center_optical[2])
        py = round(cy + fy * center_optical[1] / center_optical[2])
        assert rgb[py, px, 0] > 2 * rgb[py, px, 1]
        assert depth[py, px] == pytest.approx(1.69, abs=0.03)


def test_default_geometric_vision_never_renders_and_includes_own_pose(hardware_scene, monkeypatch):
    scene = hardware_scene

    def unexpected_renderer(*args, **kwargs):
        pytest.fail("Geometric mode must not render RGB/depth")

    monkeypatch.setattr(mujoco, "Renderer", unexpected_renderer)
    with (
        closing(T2HardwareSeat(scene.plant("red_1"), rgbd_hz=2.5,
                               observer=lambda _: {"robots": [], "self_pose": [99, 99, 99]})) as seat,
        socket.create_connection(seat.address, timeout=1) as peer,
        peer.makefile("rb") as stream,
    ):
        _warm_until(seat, lambda: seat.observation_count > 0, clock_s=0.2)
        state = _read_record(stream)
        observation = _read_record(stream)
        assert observation["type"] == "observation"
        assert observation["stamp_ns"] == state["stamp_ns"]
        assert observation["robots"] == []
        assert (seat.observation_count, seat.camera_count) == (1, 0)
        assert observation["self_pose"] == pytest.approx([2.0, 0.0, 1.23])


def test_red_hardware_rotates_only_self_pose(hardware_scene):
    plant = hardware_scene.plant("red_1")
    payload = {"objects": [{"kind": "ball", "position": [0.8, -0.2, 0.11]}]}
    with (
        closing(T2HardwareSeat(plant, team_id=2, observer=lambda _: payload)) as seat,
        socket.create_connection(seat.address, timeout=1) as peer,
        peer.makefile("rb") as stream,
    ):
        _warm_until(seat, lambda: seat.observation_count > 0, clock_s=0.0)
        state = _read_record(stream)
        observation = _read_record(stream)
        assert state["rpy"][2] == pytest.approx(0, abs=1e-6)
        assert observation["self_pose"] == pytest.approx([-2.0, 0.0, 1.23 - np.pi])
        assert observation["objects"] == payload["objects"]
        assert plant.body_position()[:2] == pytest.approx([2.0, 0.0])


def _reply_to(state, **fields):
    return _command(**{
        "generation": state["generation"],
        "permission_epoch": state["permission_epoch"],
        "restricted": state["restricted"],
        "source_stamp_ns": state["stamp_ns"],
        "tau": [7.0] + [0.0] * 30,
        **fields,
    })


def test_referee_balance_rejects_old_and_untagged_commands_at_both_edges(hardware_scene):
    scene = hardware_scene
    plant = scene.plant("blue_1")
    actuator = plant.binding.actuator_ids[0]

    def torque():
        plant.apply_control()
        return scene.data.ctrl[actuator]

    with (
        closing(T2HardwareSeat(plant, camera_hz=0, motor_envelope=True, referee_balance=True)) as seat,
        socket.create_connection(seat.address, timeout=1) as peer,
        peer.makefile("rb") as stream,
    ):
        _warm_until(seat, lambda: seat.state_count == 1, clock_s=0.5)
        warmup = _read_record(stream)
        assert (warmup["permission_epoch"], warmup["restricted"], warmup["warmup"]) == (0, False, True)
        _send(peer, _reply_to(warmup))
        _warm_until(seat, lambda: seat.command_count == 1, clock_s=0.5)

        # The first physical step can already be restricted by kickoff.
        seat.before_step(enabled=False)
        assert torque() == pytest.approx(0)
        assert seat.applied_command_steps == seat.referee_balance_applied_steps == 0
        scene.step(5)
        seat.after_step()
        restricted = _read_record(stream)
        assert (restricted["permission_epoch"], restricted["restricted"], restricted["warmup"]) == (1, True, False)

        _send(peer, _reply_to(warmup))
        _until(seat, lambda: seat.stale_command_count == 1, enabled=False)
        _send(peer, _reply_to(restricted, restricted=False))
        _until(seat, lambda: seat.stale_command_count == 2, enabled=False)
        _send(peer, _command(tau=[7.0] + [0.0] * 30))
        _until(seat, lambda: seat.invalid_command_count == 1, enabled=False)
        _send(peer, _reply_to(restricted, source_stamp_ns=restricted["stamp_ns"] + 1))
        _until(seat, lambda: seat.stale_command_count == 3, enabled=False)
        assert torque() == pytest.approx(0)

        _send(peer, _reply_to(restricted, tau=[100.0] + [0.0] * 30))
        _until(seat, lambda: seat.referee_balance_commands == 1, enabled=False)
        assert seat.applied_command_steps == 0 < seat.referee_balance_applied_steps
        assert seat.diagnostics()["restricted_epoch_steps"] == seat.restricted_steps
        assert seat.diagnostics()["restricted_epoch_balance_applied_steps"] == seat.referee_balance_applied_steps
        plant.data.qvel[plant.binding.qvel_addresses[0]] = 0
        assert torque() == pytest.approx(22.0)

        # After release neither a cached restricted command nor its replay can move the plant.
        seat.before_step(enabled=True)
        assert torque() == pytest.approx(0)
        _send(peer, _reply_to(restricted))
        _until(seat, lambda: seat.stale_command_count == 4)
        assert torque() == pytest.approx(0)
        scene.step(5)
        seat.after_step()
        released = _read_record(stream)
        assert (released["permission_epoch"], released["restricted"]) == (2, False)
        assert seat.diagnostics()["restricted_epoch_steps"] == 0
        assert seat.diagnostics()["restricted_epoch_balance_applied_steps"] == 0
        _send(peer, _reply_to(released))
        _until(seat, lambda: seat.command_count == 3)
        assert torque() == pytest.approx(7.0)
        assert seat.applied_command_steps > 0

        plant.referee_reset(WorldPose(-2.0, 0.0, 0.0))
        _send(peer, _reply_to(released))
        _until(seat, lambda: seat.stale_command_count == 5)
        assert torque() == pytest.approx(0)
        scene.step(5)
        seat.after_step()
        reset = _read_record(stream)
        assert (reset["generation"], reset["permission_epoch"]) == (1, 3)
        _send(peer, _reply_to(reset))
        _until(seat, lambda: seat.command_count == 4)
        assert torque() == pytest.approx(7.0)
        assert seat.restricted_steps == seat.referee_hold_steps + seat.referee_balance_applied_steps


def test_referee_balance_reports_root_excursions_without_reset_or_fall_motion(hardware_scene):
    plant = hardware_scene.plant("blue_1")
    root = plant.binding.root_qpos_address

    def pose(x, y=0.0, yaw_deg=0.0, *, down=False):
        half_yaw = math.radians(yaw_deg) / 2
        plant.data.qpos[root:root + 2] = x, y
        plant.data.qpos[root + 3:root + 7] = (
            (0.0, 1.0, 0.0, 0.0) if down else (math.cos(half_yaw), 0.0, 0.0, math.sin(half_yaw))
        )

    with closing(T2HardwareSeat(plant, camera_hz=0, motor_envelope=True, referee_balance=True)) as seat:
        def stats():
            return seat.diagnostics()["restricted_root_pose"]

        seat.warmup(clock_s=0.0)
        assert stats()["upright_segments"] == 0
        pose(-2.0, yaw_deg=179)
        seat.set_referee_permission(enabled=False)
        # Leave xpos unchanged to check that sampling reads the latest qpos.
        pose(-1.7, 0.4, -179)
        seat.after_step()
        pose(-2.0, yaw_deg=179)
        seat.after_step()
        pose(-2.3, 0.4, 178)
        seat.after_step()
        assert stats() == pytest.approx({
            "upright_segments": 1,
            "max_displacement_m": 0.5,
            "max_abs_yaw_rad": math.radians(2),
            "after_2s_max_displacement_m": None,
        })

        pose(3.0, down=True)
        seat.after_step()
        pose(4.0, yaw_deg=80)
        seat.after_step()
        pose(4.2, yaw_deg=81)
        seat.after_step()
        assert stats()["upright_segments"] == 2
        assert stats()["max_displacement_m"] == pytest.approx(0.5)

        plant.referee_reset(WorldPose(-4.0, 2.0, 0.0))
        seat.before_step(enabled=False)
        pose(-3.4, 2.0, 10)
        seat.after_step()
        seat.set_referee_permission(enabled=True)
        pose(6.0, yaw_deg=120)
        seat.after_step()
        seat.set_referee_permission(enabled=False)
        pose(6.1, yaw_deg=119)
        seat.after_step()
        assert stats() == pytest.approx({
            "upright_segments": 4,
            "max_displacement_m": 0.6,
            "max_abs_yaw_rad": math.radians(10),
            "after_2s_max_displacement_m": None,
        })


def test_referee_balance_separates_motion_after_two_restricted_seconds(hardware_scene):
    plant = hardware_scene.plant("blue_1")
    root = plant.binding.root_qpos_address

    with closing(T2HardwareSeat(plant, camera_hz=0, motor_envelope=True, referee_balance=True)) as seat:
        def sample(at, x):
            plant.data.time = at
            plant.data.qpos[root] = x
            seat.after_step()
            return seat.diagnostics()["restricted_root_pose"]

        seat.before_step(enabled=False)
        assert sample(1.8, -0.2)["after_2s_max_displacement_m"] is None
        assert sample(2.002, -0.1)["after_2s_max_displacement_m"] == 0.0
        assert sample(2.2, -0.15)["after_2s_max_displacement_m"] == pytest.approx(0.05)
        stats = sample(2.5, -0.2)
        assert stats["max_displacement_m"] == pytest.approx(1.9)
        assert stats["after_2s_max_displacement_m"] == pytest.approx(0.1)

        plant.referee_reset(WorldPose(5.0, 0.0, 0.0))
        seat.before_step(enabled=False)
        assert sample(4.4, 5.4)["after_2s_max_displacement_m"] == pytest.approx(0.1)
        assert sample(4.5, 5.5)["after_2s_max_displacement_m"] == pytest.approx(0.1)
        assert sample(4.6, 5.7)["after_2s_max_displacement_m"] == pytest.approx(0.2)


def test_referee_balance_source_watchdog_rejects_duplicates_and_disconnect(hardware_scene, monkeypatch):
    from robocup_core.hardware import t2

    scene = hardware_scene
    plant = scene.plant("blue_1")
    actuator = plant.binding.actuator_ids[0]
    now = 10.0
    monkeypatch.setattr(t2, "time", SimpleNamespace(monotonic=lambda: now))
    with closing(T2HardwareSeat(
        plant, camera_hz=0, motor_envelope=True, referee_balance=True, command_timeout_s=0.2,
    )) as seat:
        with socket.create_connection(seat.address, timeout=1) as peer, peer.makefile("rb") as stream:
            _until(seat, lambda: seat.connected, enabled=False)
            seat.after_step()
            old = _read_record(stream)
            now += 0.01
            scene.step(5)
            seat.after_step()
            fresh = _read_record(stream)

            now += 0.15
            _send(peer, _reply_to(fresh))
            _until(seat, lambda: seat.command_count == 1, enabled=False)
            plant.apply_control()
            assert scene.data.ctrl[actuator] == pytest.approx(7.0)

            now += 0.03
            for count, frame in enumerate((old, fresh), 1):
                _send(peer, _reply_to(frame, tau=[15.0] + [0.0] * 30))
                _until(seat, lambda: seat.stale_command_count == count, enabled=False)
                plant.apply_control()
                assert scene.data.ctrl[actuator] == pytest.approx(7.0)

            now += 0.03
            assert not seat.command_available(now=now)
            seat.before_step(enabled=False)
            plant.apply_control()
            assert scene.data.ctrl[actuator] == pytest.approx(0)
            assert seat.diagnostics()["hold_steps_by_reason"]["expired"] == 1
            assert not seat.command_available(now=now)

            # A newly received frame cannot refresh an already stale source.
            scene.step(5)
            seat.after_step()
            delayed = _read_record(stream)
            now += 0.21
            _send(peer, _reply_to(delayed))
            _until(seat, lambda: seat.stale_command_count == 3, enabled=False)
            assert seat.command_count == 1

            scene.step(5)
            seat.after_step()
            _send(peer, _reply_to(_read_record(stream)))
            _until(seat, lambda: seat.command_count == 2, enabled=False)
            plant.apply_control()
            assert scene.data.ctrl[actuator] == pytest.approx(7.0)

        _until(seat, lambda: not seat.connected, enabled=False)
        plant.data.qvel[plant.binding.qvel_addresses[0]] = 0
        plant.apply_control()
        assert scene.data.ctrl[actuator] == pytest.approx(0)
        assert seat.diagnostics()["hold_steps_by_reason"]["disconnected"] > 0
        with socket.create_connection(seat.address, timeout=1) as peer:
            _send(peer, _reply_to(delayed))
            _until(seat, lambda: seat.stale_command_count == 4, enabled=False)
            assert seat.command_count == 2


def test_referee_balance_requires_motor_envelope(hardware_scene):
    with pytest.raises(ValueError, match="requires the motor envelope"):
        T2HardwareSeat(hardware_scene.plant("blue_1"), camera_hz=0, referee_balance=True)
