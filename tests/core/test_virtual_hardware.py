"""Exercise the actual hardware TCP link against an articulated fixture body."""

from contextlib import ExitStack, closing, contextmanager
import math
from pathlib import Path
import runpy
import socket
import time
from types import SimpleNamespace

import msgpack
import numpy as np
import pytest

mujoco = pytest.importorskip("mujoco", reason="MuJoCo hardware requires mujoco")

from efc_arena.core.backends.mujoco import MujocoScene
from efc_arena.core.contracts import WorldPose
from efc_arena.core.hardware import GeometricObserver
from efc_arena.core.hardware.transport import HEADER, MAX_COMMAND_BYTES, HardwareLink
from efc_arena.core.hardware.virtual import VirtualHardware, configure_virtual_hardware


@pytest.fixture
def fixture_hardware_scene(mixed_fixture_robot_assets):
    return _two_seat_scene(mixed_fixture_robot_assets[0])


def _two_seat_scene(asset):
    scene = MujocoScene(configure_robot_spec=configure_virtual_hardware, timestep=0.002)
    scene.add_robot(asset, robot_id="blue_1", pose=WorldPose(-2.0, 0.0, 0.0))
    scene.add_robot(asset, robot_id="red_1", pose=WorldPose(2.0, 0.0, 1.23))
    scene.add_ball()
    return scene.build()


class ImmediateRenderer:
    """Return captured camera metadata synchronously, without using GL."""

    capture_time = None

    def __init__(self, model, size):
        self.model = model
        self.size = size
        self.pending = {}

    def validate_camera_model(self, model, size):
        assert model is self.model and size == self.size

    def submit(self, camera, data, metadata, session, capture_clock):
        self.pending[camera] = (metadata, session, capture_clock)

    def take(self, camera, session, now, *, frozen_stamp_ns=None):
        if (frame := self.pending.pop(camera, None)) is None:
            return None
        metadata, submitted_session, capture_clock = frame
        assert (session, now) == (submitted_session, capture_clock)
        return metadata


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


def _command(default_positions, *, generation=0, **fields):
    count = len(default_positions)
    return {
        "type": "cmd", "version": 1, "valid": True, "cmd_type": 1, "generation": generation,
        "q": list(default_positions),
        "dq": [0.0] * count, "tau": [0.0] * count, "kp": [0.0] * count,
        "kd": [0.0] * count, "mode": [1] * count, "weight": [1.0] * count, **fields,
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


def test_link_exposes_only_local_state_and_simulation_time(fixture_hardware_scene):
    scene = fixture_hardware_scene
    with (
        closing(VirtualHardware(scene.plant("red_1"), camera_hz=0)) as seat,
        socket.create_connection(seat.address, timeout=1) as peer,
        peer.makefile("rb") as stream,
    ):
        _warm_until(seat, lambda: seat.state_count > 0, clock_s=0.5)
        warmup = _read_record(stream)
        assert warmup["type"] == "state"
        assert warmup["warmup"] is True
        assert warmup["stamp_ns"] == 1_500_000_000
        assert warmup["sim_time_ns"] == 0
        assert warmup["generation"] == 0
        assert warmup["rpy"][2] == pytest.approx(0, abs=1e-6)
        assert warmup["joint_names"] == list(scene.plant("red_1").profile.actuator_names)
        assert set(warmup) == {
            "type", "version", "stamp_ns", "sim_time_ns", "generation", "warmup",
            "joint_names", "q", "dq", "ddq", "tau_est", "head",
            "rpy", "quaternion", "gyro", "acc",
        }
        assert len(warmup["q"]) == len(warmup["dq"]) == len(warmup["tau_est"]) == scene.plant("red_1").dof_count
        scene.step(5)
        seat.after_step()
        playing = _read_record(stream)
        assert not playing["warmup"]
        assert playing["sim_time_ns"] == 10_000_000
        assert playing["stamp_ns"] - warmup["stamp_ns"] == playing["sim_time_ns"]
        assert seat.ros_clock_ns == seat.last_state_stamp_ns == playing["stamp_ns"]
        assert seat.ros_warmup_offset_ns == 500_000_000
        assert len(playing["acc"]) == 3 and np.isfinite(playing["acc"]).all()
        assert seat.diagnostics()["transport"]["frames_sent"] == {"state": 2}


def test_paused_reconnect_samples_frozen_state_and_requires_its_fresh_command(fixture_hardware_scene):
    scene = fixture_hardware_scene
    with closing(VirtualHardware(
        scene.plant("blue_1"), observer=GeometricObserver(scene, "blue_1"),
        motor_envelope=True, referee_balance=True, command_clock=lambda: scene.sim_time,
    )) as seat:
        def poll_until(predicate):
            deadline = time.monotonic() + 1
            while not predicate():
                seat.poll_paused(refresh_on_connect=True)
                assert time.monotonic() < deadline, "paused robot did not reach its hardware boundary"
                time.sleep(.001)

        @contextmanager
        def connected_frames():
            with socket.create_connection(seat.address, timeout=1) as peer, peer.makefile("rb") as stream:
                observations = seat.observation_count
                poll_until(lambda: seat.observation_count == observations + 1)
                state, observation = _read_record(stream), _read_record(stream)
                assert state["type"] == "state" and observation["type"] == "observation"
                assert state["sim_time_ns"] == observation["sim_time_ns"] == 0
                yield peer, state

        with connected_frames() as (_, first):
            assert not first["warmup"]
        poll_until(lambda: not seat.connected)

        with connected_frames() as (peer, second):
            assert second["stamp_ns"] == first["stamp_ns"]
            assert second["permission_epoch"] != first["permission_epoch"]

            def send_for(state):
                _send(peer, _command(
                    state["q"], permission_epoch=state["permission_epoch"], restricted=state["restricted"],
                    source_stamp_ns=state["stamp_ns"], kp=[10.] * len(state["q"]),
                ))

            send_for(first)
            poll_until(lambda: seat.stale_command_count == 1)
            assert not seat.command_available(now=scene.sim_time)
            send_for(second)
            poll_until(lambda: seat.command_available(now=scene.sim_time))
            counts = seat.state_count, seat.observation_count
            seat.poll_paused(refresh_on_connect=True)
            assert (seat.state_count, seat.observation_count) == counts
            assert scene.sim_time == 0 and seat.applied_command_steps == 0


def _removal_request(state):
    return {
        "type": "request_removal", "version": 1,
        "generation": state["generation"], "removal_epoch": state["removal_epoch"],
        "source_stamp_ns": state["stamp_ns"],
    }


def test_get_up_progress_is_seat_bound_fresh_and_separate_from_removal(fixture_hardware_scene, monkeypatch):
    now = 10.0
    monkeypatch.setattr("efc_arena.core.hardware.virtual.time", SimpleNamespace(monotonic=lambda: now))
    calls = []
    generation = 5

    with (
        closing(VirtualHardware(
            fixture_hardware_scene.plant("blue_1"), camera_hz=0, recovery_attempts=True,
            request_removal=lambda: calls.append("request") or True,
            removal_match_generation=lambda: generation,
        )) as seat,
        socket.create_connection(seat.address, timeout=1) as peer,
        peer.makefile("rb") as stream,
    ):
        _until(seat, lambda: seat.connected)

        def counts():
            return seat.diagnostics()["get_up_progress"]

        def sample():
            fixture_hardware_scene.step(10)
            seat.after_step()
            state = _read_record(stream)
            assert state["recovery_attempts"] is True
            return _removal_request(state)

        application = sample()
        progress = application | {"type": "get_up_progress", "attempt_seq": 3}
        _send(peer, application | {"type": "get_up_progress"})
        _send(peer, progress)
        _send(peer, progress)
        _until(seat, lambda: counts().get("duplicate") == 1)
        assert counts() == {"invalid": 1, "accepted": 1, "duplicate": 1}
        assert seat.get_up_in_progress()
        assert calls == []

        now += 0.1
        newer = sample() | {"type": "get_up_progress", "attempt_seq": 3}
        _send(peer, newer | {"attempt_seq": 2})
        _send(peer, newer)
        _until(seat, lambda: counts().get("accepted") == 2)
        assert counts()["stale_attempt"] == 1
        assert seat.get_up_in_progress()

        _send(peer, application)
        _until(seat, lambda: calls == ["request"])
        now += 0.41
        assert not seat.get_up_in_progress()

        old_scope = sample() | {"type": "get_up_progress", "attempt_seq": 4}
        generation += 1
        _send(peer, old_scope)
        _until(seat, lambda: counts().get("stale_generation") == 1)
        assert not seat.get_up_in_progress()


@pytest.mark.parametrize("referee_balance", (False, True))
def test_removal_tcp_uses_own_seat_and_does_not_replace_motor_commands(
    fixture_hardware_scene, monkeypatch, referee_balance,
):
    now = 10.0
    monkeypatch.setattr("efc_arena.core.hardware.virtual.time", SimpleNamespace(monotonic=lambda: now))
    blue = fixture_hardware_scene.plant("blue_1")
    reset_count = blue.reset_count
    callbacks = []

    def request():
        callbacks.append("blue_1")
        return True

    with (
        closing(VirtualHardware(
            blue, camera_hz=0, request_removal=request, removal_match_generation=lambda: 0,
            motor_envelope=referee_balance, referee_balance=referee_balance,
        )) as seat,
        socket.create_connection(seat.address, timeout=1) as peer,
        peer.makefile("rb") as stream,
    ):
        def count(reason):
            return seat.diagnostics()["removal_requests"].get(reason, 0)

        _warm_until(seat, lambda: seat.state_count > 0, clock_s=0.5)
        assert "removal_epoch" not in _read_record(stream)
        _send(peer, _removal_request({"generation": 0, "removal_epoch": 1, "stamp_ns": 1_500_000_000}))
        _warm_until(seat, lambda: count("unavailable") == 1, clock_s=0.5)

        enabled = not referee_balance  # A set-play restriction does not prevent asking the referee.
        seat.before_step(enabled=enabled)
        seat.after_step()
        state = _read_record(stream)
        current = _removal_request(state)
        tags = {
            "permission_epoch": state["permission_epoch"], "restricted": state["restricted"],
            "source_stamp_ns": state["stamp_ns"],
        } if referee_balance else {}
        _send(peer, _command(blue.profile.default_joint_positions, tau=[7.0] + [0.0] * (blue.dof_count - 1), **tags))
        _send(peer, current | {"seat": "red_1"})
        _send(peer, current | {"generation": True})
        _send(peer, current | {"source_stamp_ns": current["source_stamp_ns"] + 1})
        _send(peer, current)
        _send(peer, current)
        _until(seat, lambda: count("duplicate") == 1, enabled=enabled)
        assert seat.command_count == 1 and seat.invalid_command_count == 0
        assert seat.diagnostics()["removal_requests"] == {
            "unavailable": 1, "invalid": 2, "stale_source": 1, "queued": 1, "duplicate": 1,
        }
        blue.apply_control()
        assert fixture_hardware_scene.data.ctrl[blue.binding.actuator_ids[0]] == pytest.approx(7.0)
        assert callbacks == ["blue_1"] and blue.reset_count == reset_count

        now += 0.02
        fixture_hardware_scene.step(10)
        seat.after_step()
        _send(peer, _removal_request(_read_record(stream)))
        _until(seat, lambda: count("rate_limited") == 1, enabled=enabled)
        assert callbacks == ["blue_1"]


def test_removal_tcp_rejects_expired_or_replayed_state_across_epochs(fixture_hardware_scene, monkeypatch):
    now = 10.0
    generation = 0
    monkeypatch.setattr("efc_arena.core.hardware.virtual.time", SimpleNamespace(monotonic=lambda: now))
    blue = fixture_hardware_scene.plant("blue_1")
    callbacks = []

    def request():
        callbacks.append("blue_1")
        return True

    with closing(VirtualHardware(
        blue, camera_hz=0, request_removal=request, removal_match_generation=lambda: generation,
    )) as seat:
        def counts():
            return seat.diagnostics()["removal_requests"]

        def current_request(stream):
            fixture_hardware_scene.step(10)
            seat.after_step()
            return _removal_request(_read_record(stream))

        with socket.create_connection(seat.address, timeout=1) as peer, peer.makefile("rb") as stream:
            _until(seat, lambda: seat.connected)
            expired = current_request(stream)
            now += 0.21
            _send(peer, expired)
            _until(seat, lambda: counts().get("stale_source") == 1)

            prior_match = current_request(stream)
            generation += 1
            _send(peer, prior_match)
            _until(seat, lambda: counts().get("stale_generation") == 1)
            prior_pose = current_request(stream)
            assert prior_pose["generation"] == prior_match["generation"]
            assert prior_pose["removal_epoch"] != prior_match["removal_epoch"]

            blue.referee_reset(WorldPose(-2.0, 0.0, 0.5))
            _send(peer, prior_pose)
            _until(seat, lambda: counts().get("stale_generation") == 2)
            prior_connection = current_request(stream)
            assert prior_connection["generation"] == prior_pose["generation"] + 1

        _until(seat, lambda: not seat.connected)
        with socket.create_connection(seat.address, timeout=1) as peer, peer.makefile("rb") as stream:
            _send(peer, prior_connection)
            _until(seat, lambda: counts().get("stale_generation") == 3)
            current = current_request(stream)
            assert current["generation"] == prior_connection["generation"]
            assert current["removal_epoch"] != prior_connection["removal_epoch"]
            assert callbacks == []
            _send(peer, current)
            _until(seat, lambda: counts().get("queued") == 1)
            assert callbacks == ["blue_1"]


def test_camera_cannot_observe_another_robot(fixture_hardware_scene):
    with pytest.raises(ValueError, match="same robot"):
        VirtualHardware(fixture_hardware_scene.plant("blue_1"), observer=GeometricObserver(fixture_hardware_scene, "red_1"))


def test_shared_sensor_batch_matches_private_frames(fixture_hardware_scene, monkeypatch):
    scene = fixture_hardware_scene
    wall_clock = 0.0
    monkeypatch.setattr("efc_arena.core.hardware.virtual.time", SimpleNamespace(monotonic=lambda: wall_clock))
    renderer = ImmediateRenderer(scene.model, scene.plant("blue_1").profile.camera.image_size)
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
                seat = stack.enter_context(closing(VirtualHardware(
                    scene.plant(name), team_id=team, rgbd=True, camera_hz=100,
                    observer=GeometricObserver(scene, name), sensor_data=provider,
                    rgbd_renderer=renderer, rgbd_hz=100,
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

        def after_step():
            nonlocal wall_clock
            wall_clock = 0.008 + scene.sim_time
            contributions.append(sample_all(warmup=False))

        scene.step(6, after_step=after_step)
        assert contributions == [3, 0, 0, 0, 0, 3]
        for sim_ns in (2_000_000, 12_000_000):
            compare_frames(warmup=False, sim_ns=sim_ns, stamp_ns=1_500_000_000 + sim_ns)
        assert copies == forwards
        assert copies[0] is copies[3] is copies[6]


def test_sensor_batch_refreshes_at_same_time_after_referee_resets(fixture_hardware_scene):
    scene = fixture_hardware_scene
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


def test_serial_lowcmd_effort_limits_and_reset_barrier(fixture_hardware_scene):
    scene = fixture_hardware_scene
    blue, red = scene.plant("blue_1"), scene.plant("red_1")
    actuator, other = blue.binding.actuator_ids[0], red.binding.actuator_ids[0]
    with closing(VirtualHardware(blue, camera_hz=0)) as seat:
        with socket.create_connection(seat.address, timeout=1) as peer:
            _send(peer, _command(blue.profile.default_joint_positions, dq=[1.0] + [0.0] * (blue.dof_count - 1), kd=[3.0] + [0.0] * (blue.dof_count - 1)))
            _until(seat, lambda: seat.command_count == 1)
            blue.apply_control()
            assert scene.data.ctrl[actuator] == pytest.approx(3.0)
            assert scene.data.ctrl[other] == 0.0

            _send(peer, _command(blue.profile.default_joint_positions, tau=[100.0] + [0.0] * (blue.dof_count - 1)))
            _until(seat, lambda: seat.command_count == 2)
            blue.apply_control()
            assert scene.data.ctrl[actuator] == pytest.approx(10.0)

            # Referee reset in-place even though no physics step ran.
            blue.referee_reset(WorldPose(-2.0, 0.0, 2.0))
            _send(peer, _command(blue.profile.default_joint_positions, tau=[100.0] + [0.0] * (blue.dof_count - 1)))
            _until(seat, lambda: seat.stale_command_count == 1)
            assert seat.generation == 1
            assert seat.command_count == 2
            assert seat.invalid_command_count == 0
            blue.apply_control()
            assert scene.data.ctrl[actuator] == pytest.approx(0.0)

            # An invalid frame is not excused by an old generation.
            invalid = [
                _command(blue.profile.default_joint_positions, generation=2),
                _command(blue.profile.default_joint_positions, generation=-1),
                _command(blue.profile.default_joint_positions, generation=True),
                _command(blue.profile.default_joint_positions, generation=0, q=[]),
                _command(blue.profile.default_joint_positions, generation=0, kd=[-1.0] * blue.dof_count),
            ]
            for count, command in enumerate(invalid, 1):
                _send(peer, command)
                _until(seat, lambda: seat.invalid_command_count == count)
                assert seat.stale_command_count == 1
                assert seat.command_count == 2

            _send(peer, _command(blue.profile.default_joint_positions, generation=1, tau=[4.0] + [0.0] * (blue.dof_count - 1)))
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


def test_watchdog_expires_a_command_without_disconnecting(fixture_hardware_scene):
    plant = fixture_hardware_scene.plant("blue_1")
    actuator = plant.binding.actuator_ids[0]
    with (
        closing(VirtualHardware(plant, camera_hz=0, command_timeout_s=0.03)) as seat,
        socket.create_connection(seat.address, timeout=1) as peer,
    ):
        _send(peer, _command(plant.profile.default_joint_positions, tau=[7.0] + [0.0] * (plant.dof_count - 1)))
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


def test_match_ready_requires_current_command(fixture_hardware_scene, monkeypatch):
    runner = Path(__file__).resolve().parents[2] / "launcher/hardware_match.py"
    monkeypatch.syspath_prepend(str(runner.parent))
    robot_status = runpy.run_path(str(runner))["robot_status"]
    name = "blue_1"
    plant = fixture_hardware_scene.plant(name)
    with closing(VirtualHardware(plant, observer=lambda _: {})) as seat:
        def status(*, started=False, delay=0.0):
            return robot_status(
                name, seat, None, gc_ready=True, now=time.monotonic() + delay, rgbd=False, started=started,
            )

        assert status() == "connecting"
        with socket.create_connection(seat.address, timeout=1) as peer:
            # These share a send so that a warmup polling cycle can accept both.
            idle = {"type": "cmd", "version": 1, "valid": False}
            bodies = (msgpack.packb(record, use_bin_type=True) for record in (_command(plant.profile.default_joint_positions), idle))
            peer.sendall(b"".join(HEADER.pack(len(body)) + body for body in bodies))
            _warm_until(seat, lambda: "explicit_idle" in seat.diagnostics()["unavailable_events"], clock_s=0.1)
            assert seat.command_count == 1
            assert seat.state_count and seat.observation_count
            assert status() == "connecting"
            assert status(started=True) == "hold"

            _send(peer, _command(plant.profile.default_joint_positions))
            _warm_until(seat, lambda: seat.command_count == 2, clock_s=0.2)
            assert status() == "ready"
            assert status(delay=1.0) == "connecting"

            plant.referee_reset(WorldPose(-2.0, 0.0, 0.0))
            assert status() == "connecting"
            _send(peer, _command(plant.profile.default_joint_positions))
            _warm_until(seat, lambda: seat.stale_command_count == 1, clock_s=0.3)
            assert status() == "connecting"
            _send(peer, _command(plant.profile.default_joint_positions, generation=1))
            _warm_until(seat, lambda: seat.command_count == 3, clock_s=0.4)
            assert status() == "ready"

        _warm_until(seat, lambda: not seat.connected, clock_s=0.5)
        assert status(started=True) == "disconnected"
        with socket.create_connection(seat.address, timeout=1):
            _warm_until(seat, lambda: seat.connected, clock_s=0.6)
            assert seat.command_count == 3
            assert status() == "connecting"


@pytest.mark.parametrize("envelope", (False, True))
def test_hardware_requires_static_motor_limits(fixture_hardware_scene, envelope):
    plant = fixture_hardware_scene.plant("blue_1")
    plant.model.opt.disableflags |= int(mujoco.mjtDisableBit.mjDSBL_CLAMPCTRL)
    with pytest.raises(ValueError, match="static MJCF torque limits"):
        VirtualHardware(plant, camera_hz=0, motor_envelope=envelope)


@pytest.mark.parametrize("invalid_frame", ["frame_bytes", "joint_array"])
def test_hold_diagnostics_distinguish_idle_invalid_and_unavailable(fixture_hardware_scene, invalid_frame):
    plant = fixture_hardware_scene.plant("blue_1")
    with closing(VirtualHardware(plant, camera_hz=0)) as seat:
        seat.before_step()
        with socket.create_connection(seat.address, timeout=1) as peer:
            _until(seat, lambda: seat.connected)
            _send(peer, _command(plant.profile.default_joint_positions))
            _until(seat, lambda: seat.command_count == 1)
            plant.referee_reset(WorldPose(-2.0, 0.0, 0.0))
            seat.before_step()
            _send(peer, {"type": "cmd", "version": 1, "valid": False})
            _until(seat, lambda: "explicit_idle" in seat.diagnostics()["hold_steps_by_reason"])
            _send(peer, _command(plant.profile.default_joint_positions, generation=1, q=[]))
            _until(seat, lambda: seat.invalid_command_count == 1)
            if invalid_frame == "frame_bytes":
                peer.sendall(HEADER.pack(MAX_COMMAND_BYTES + 1))
            else:
                _send(peer, _command(plant.profile.default_joint_positions, generation=1, q=[0.0] * (plant.dof_count + 1)))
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
    with closing(HardwareLink("127.0.0.1", 0)) as link:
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


def test_slow_observation_seeds_warmup_without_shifting_live_slots(fixture_robot_asset, monkeypatch):
    from efc_arena.core.hardware import virtual

    now = 100.0
    monkeypatch.setattr(virtual, "time", SimpleNamespace(monotonic=lambda: now))
    scene = MujocoScene(configure_robot_spec=configure_virtual_hardware)
    names = ("blue_1", "blue_2", "red_1", "red_2")
    for name in names:
        scene.add_robot(fixture_robot_asset, robot_id=name)
    scene.build()
    with ExitStack() as stack:
        seats, peers = [], []
        for index, name in enumerate(names):
            seat = stack.enter_context(closing(VirtualHardware(
                scene.plant(name), camera_hz=.001, observation_phase_s=250 * index, observer=lambda _: {},
            )))
            seats.append(seat)
            peer = stack.enter_context(socket.create_connection(seat.address, timeout=1))
            peers.append(peer)
            stream = stack.enter_context(peer.makefile("rb"))
            _warm_until(seat, lambda: seat.observation_count == 1, clock_s=0)
            state, observation = _read_record(stream), _read_record(stream)
            assert state["warmup"] and state["sim_time_ns"] == observation["sim_time_ns"] == 0
            assert [state["type"], observation["type"]] == ["state", "observation"]
            _send(peer, _command(state["q"]))
            _warm_until(seat, lambda: seat.command_available(now=now), clock_s=0)

        # A new warmup peer gets its own snapshot even though its normal slot
        # is still hundreds of seconds away.
        reconnecting = seats[3]
        peers[3].shutdown(socket.SHUT_RDWR)
        _warm_until(reconnecting, lambda: not reconnecting.connected, clock_s=1)
        now += 1
        peer = stack.enter_context(socket.create_connection(reconnecting.address, timeout=1))
        stream = stack.enter_context(peer.makefile("rb"))
        _warm_until(reconnecting, lambda: reconnecting.observation_count == 2, clock_s=1)
        assert [_read_record(stream)["type"] for _ in range(2)] == ["state", "observation"]
        assert [seat.observation_count for seat in seats] == [1, 1, 1, 2]
        for seat in seats:
            seat.finish_warmup()

        def live(sim_time):
            scene.data.time = sim_time
            for seat in seats:
                seat.after_step()
            return [seat.observation_count for seat in seats]

        assert live(0) == [2, 1, 1, 2]
        assert live(249) == [2, 1, 1, 2]
        assert live(250) == [2, 2, 1, 2]
        assert live(500) == [2, 2, 2, 2]
        assert live(750) == [2, 2, 2, 3]

        peer.shutdown(socket.SHUT_RDWR)
        _until(reconnecting, lambda: not reconnecting.connected)
        # Refresh a frozen peer without moving its next scheduled live slot.
        scene.data.time = 751
        stack.enter_context(socket.create_connection(reconnecting.address, timeout=1))
        deadline = time.monotonic() + 1
        while not reconnecting.connected:
            reconnecting.poll_paused(refresh_on_connect=True)
            assert time.monotonic() < deadline, "paused hardware did not reconnect"
            time.sleep(.001)
        assert reconnecting.observation_count == 4
        assert live(1749)[3] == 4
        assert live(1750)[3] == 5

        # A live reconnect after a disconnected slot keeps the same schedule.
        late = seats[1]
        peers[1].shutdown(socket.SHUT_RDWR)
        _until(late, lambda: not late.connected)
        assert live(2250)[1] == 3
        stack.enter_context(socket.create_connection(late.address, timeout=1))
        _until(late, lambda: late.connected)
        assert live(2251)[1] == 3
        assert live(3250)[1] == 4


def test_rgbd_uses_independent_staggered_cadences_during_warmup_and_play(fixture_hardware_scene, monkeypatch):
    from efc_arena.core.hardware import virtual

    now = 10.0
    monkeypatch.setattr(virtual, "time", SimpleNamespace(monotonic=lambda: now))
    scene = fixture_hardware_scene
    renderer = ImmediateRenderer(scene.model, scene.plant("blue_1").profile.camera.image_size)
    with ExitStack() as stack:
        seats, streams = [], []
        for name, phase_s in (("blue_1", 0), ("red_1", 0.1)):
            seat = stack.enter_context(closing(VirtualHardware(
                scene.plant(name), state_hz=5, camera_hz=5, rgbd=True, rgbd_hz=2.5,
                rgbd_phase_s=phase_s, observer=lambda _: {}, rgbd_renderer=renderer,
            )))
            peer = stack.enter_context(socket.create_connection(seat.address, timeout=1))
            seats.append(seat)
            streams.append(stack.enter_context(peer.makefile("rb")))

        def check_records(start_ns, ticks_by_seat, *, warmup):
            for stream, camera_ticks in zip(streams, ticks_by_seat, strict=True):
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
        for tick in range(9):
            elapsed = tick / 10
            now = 10.0 + elapsed
            for seat in seats:
                seat.warmup(clock_s=elapsed)
        check_records(1_000_000_000, ([0, 4, 8], [1, 5]), warmup=True)

        for tick in range(9):
            now = 10.0 + (9 + tick) / 10
            if tick:
                scene.step(50)
            for seat in seats:
                seat.after_step()
        check_records(1_800_000_000, ([3, 7], [0, 4, 8]), warmup=False)
        assert [seat.camera_count for seat in seats] == [5, 5]


def test_rgbd_requires_the_shared_renderer(fixture_robot_asset):
    scene = MujocoScene(configure_robot_spec=configure_virtual_hardware)
    scene.add_robot(fixture_robot_asset, robot_id="blue_1")
    scene.build()
    with pytest.raises(ValueError, match="requires a shared renderer"):
        VirtualHardware(scene.plant("blue_1"), rgbd=True, rgbd_hz=2.5, observer=lambda _: {})


def test_default_geometric_vision_never_renders_and_includes_own_pose(fixture_hardware_scene, monkeypatch):
    scene = fixture_hardware_scene

    def unexpected_renderer(*args, **kwargs):
        pytest.fail("Geometric mode must not render RGB/depth")

    monkeypatch.setattr(mujoco, "Renderer", unexpected_renderer)
    with (
        closing(VirtualHardware(scene.plant("red_1"), rgbd_hz=2.5,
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


def test_red_hardware_rotates_only_self_pose(fixture_hardware_scene):
    plant = fixture_hardware_scene.plant("red_1")
    payload = {"objects": [{"kind": "ball", "position": [0.8, -0.2, 0.11]}]}
    with (
        closing(VirtualHardware(plant, team_id=2, observer=lambda _: payload)) as seat,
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
    return _command(state["q"], **{
        "generation": state["generation"],
        "permission_epoch": state.get("permission_epoch", 0),
        "restricted": state.get("restricted", False),
        "source_stamp_ns": state["stamp_ns"],
        "tau": [7.0] + [0.0] * (len(state["q"]) - 1),
        **fields,
    })


def test_referee_balance_rejects_old_and_untagged_commands_at_both_edges(fixture_hardware_scene):
    scene = fixture_hardware_scene
    plant = scene.plant("blue_1")
    actuator = plant.binding.actuator_ids[0]

    def torque():
        plant.apply_control()
        return scene.data.ctrl[actuator]

    with (
        closing(VirtualHardware(plant, camera_hz=0, motor_envelope=True, referee_balance=True)) as seat,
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
        _send(peer, _command(plant.profile.default_joint_positions, tau=[7.0] + [0.0] * (plant.dof_count - 1)))
        _until(seat, lambda: seat.invalid_command_count == 1, enabled=False)
        _send(peer, _reply_to(restricted, source_stamp_ns=restricted["stamp_ns"] + 1))
        _until(seat, lambda: seat.stale_command_count == 3, enabled=False)
        assert torque() == pytest.approx(0)

        _send(peer, _reply_to(restricted, tau=[100.0] + [0.0] * (plant.dof_count - 1)))
        _until(seat, lambda: seat.referee_balance_commands == 1, enabled=False)
        assert seat.applied_command_steps == 0 < seat.referee_balance_applied_steps
        assert seat.diagnostics()["restricted_epoch_steps"] == seat.restricted_steps
        assert seat.diagnostics()["restricted_epoch_balance_applied_steps"] == seat.referee_balance_applied_steps
        plant.data.qvel[plant.binding.qvel_addresses[0]] = 0
        assert torque() == pytest.approx(9.0)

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


def test_referee_balance_reports_root_excursions_without_reset_or_fall_motion(fixture_hardware_scene):
    plant = fixture_hardware_scene.plant("blue_1")
    root = plant.binding.root_qpos_address

    def pose(x, y=0.0, yaw_deg=0.0, *, down=False):
        half_yaw = math.radians(yaw_deg) / 2
        plant.data.qpos[root:root + 2] = x, y
        plant.data.qpos[root + 3:root + 7] = (
            (0.0, 1.0, 0.0, 0.0) if down else (math.cos(half_yaw), 0.0, 0.0, math.sin(half_yaw))
        )

    with closing(VirtualHardware(plant, camera_hz=0, motor_envelope=True, referee_balance=True)) as seat:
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


def test_referee_balance_separates_motion_after_two_restricted_seconds(fixture_hardware_scene):
    plant = fixture_hardware_scene.plant("blue_1")
    root = plant.binding.root_qpos_address

    with closing(VirtualHardware(plant, camera_hz=0, motor_envelope=True, referee_balance=True)) as seat:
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


@pytest.mark.parametrize("referee_balance", (False, True))
def test_source_watchdog_rejects_duplicates_and_disconnect(fixture_hardware_scene, monkeypatch, referee_balance):
    from efc_arena.core.hardware import virtual

    scene = fixture_hardware_scene
    plant = scene.plant("blue_1")
    actuator = plant.binding.actuator_ids[0]
    now = 10.0
    monkeypatch.setattr(virtual, "time", SimpleNamespace(monotonic=lambda: now))
    enabled = not referee_balance
    with closing(VirtualHardware(
        plant, camera_hz=0, motor_envelope=referee_balance, referee_balance=referee_balance, command_timeout_s=0.2,
    )) as seat:
        with socket.create_connection(seat.address, timeout=1) as peer, peer.makefile("rb") as stream:
            _until(seat, lambda: seat.connected, enabled=enabled)
            seat.after_step()
            old = _read_record(stream)
            now += 0.01
            scene.step(5)
            seat.after_step()
            fresh = _read_record(stream)

            now += 0.15
            _send(peer, _reply_to(fresh))
            _until(seat, lambda: seat.command_count == 1, enabled=enabled)
            plant.apply_control()
            assert scene.data.ctrl[actuator] == pytest.approx(7.0)

            now += 0.03
            for count, stamp in enumerate((old["stamp_ns"], fresh["stamp_ns"], fresh["stamp_ns"] + 1), 1):
                _send(peer, _reply_to(fresh, source_stamp_ns=stamp, tau=[15.0] + [0.0] * (plant.dof_count - 1)))
                _until(seat, lambda: seat.stale_command_count == count, enabled=enabled)
                plant.apply_control()
                assert scene.data.ctrl[actuator] == pytest.approx(7.0)

            now += 0.03
            assert not seat.command_available(now=now)
            seat.before_step(enabled=enabled)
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
            _until(seat, lambda: seat.stale_command_count == 4, enabled=enabled)
            assert seat.command_count == 1

            scene.step(5)
            seat.after_step()
            _send(peer, _reply_to(_read_record(stream)))
            _until(seat, lambda: seat.command_count == 2, enabled=enabled)
            plant.apply_control()
            assert scene.data.ctrl[actuator] == pytest.approx(7.0)

        _until(seat, lambda: not seat.connected, enabled=enabled)
        plant.data.qvel[plant.binding.qvel_addresses[0]] = 0
        plant.apply_control()
        assert scene.data.ctrl[actuator] == pytest.approx(0)
        assert seat.diagnostics()["hold_steps_by_reason"]["disconnected"] > 0
        with socket.create_connection(seat.address, timeout=1) as peer:
            _send(peer, _reply_to(delayed))
            _until(seat, lambda: seat.stale_command_count == 5, enabled=enabled)
            assert seat.command_count == 2


def test_tagged_warmup_source_is_not_carried_into_reset_generation(fixture_hardware_scene):
    plant = fixture_hardware_scene.plant("blue_1")
    with (
        closing(VirtualHardware(plant, camera_hz=0, command_clock=lambda: 0.0)) as seat,
        socket.create_connection(seat.address, timeout=1) as peer,
        peer.makefile("rb") as stream,
    ):
        _warm_until(seat, lambda: seat.state_count == 1, clock_s=0.5)
        warmup = _read_record(stream)
        seat.finish_warmup()
        seat.after_step()
        live = _read_record(stream)
        assert live["stamp_ns"] > warmup["stamp_ns"]

        _send(peer, _reply_to(warmup))
        _until(seat, lambda: seat.command_count == 1)
        plant.referee_reset(WorldPose(-2.0, 0.0, 0.0))
        # Supplying the new generation cannot make either old source current.
        _send(peer, _reply_to(live, generation=1))
        _until(seat, lambda: seat.stale_command_count == 1)
        assert not seat.command_available(now=0.0)

        seat.after_step()
        reset = _read_record(stream)
        assert reset["generation"] == 1
        _send(peer, _reply_to(reset))
        _until(seat, lambda: seat.command_count == 2)
        assert seat.command_available(now=0.0)


def test_referee_balance_requires_motor_envelope(fixture_hardware_scene):
    with pytest.raises(ValueError, match="requires the motor envelope"):
        VirtualHardware(fixture_hardware_scene.plant("blue_1"), camera_hz=0, referee_balance=True)


def test_parallel_connections_do_not_take_over_the_robot_on_disconnect(fixture_hardware_scene):
    plant = fixture_hardware_scene.plant("blue_1")
    actuator = plant.binding.actuator_ids[0]
    with closing(VirtualHardware(
        plant, camera_hz=0, state_hz=1, motor_envelope=True, referee_balance=True,
    )) as hardware:
        assert hardware.robot_id == plant.robot_id
        with socket.create_connection(hardware.address, timeout=1) as owner, owner.makefile("rb") as stream:
            _until(hardware, lambda: hardware.connected, enabled=False)
            hardware.after_step()
            first = _read_record(stream)
            _send(owner, _reply_to(first))
            _until(hardware, lambda: hardware.command_count == 1, enabled=False)
            plant.apply_control()
            assert plant.data.ctrl[actuator] == pytest.approx(7)

            with socket.create_connection(hardware.address, timeout=1) as competing:
                _until(hardware, lambda: hardware.diagnostics()["transport"]["rejected_connections"] == 1,
                       enabled=False)
                assert competing.recv(1) == b""
                assert hardware.connected
                assert hardware.diagnostics()["transport"]["rejected_connections"] == 1

            with socket.create_connection(hardware.address, timeout=1) as waiting:
                owner.shutdown(socket.SHUT_RDWR)
                _until(hardware, lambda: not hardware.connected, enabled=False)
                hardware.before_step(enabled=False)
                assert waiting.recv(1) == b""
                assert not hardware.connected
                assert hardware.diagnostics()["transport"]["rejected_connections"] == 2
                assert hardware.diagnostics()["transport"]["connections"] == 1
                plant.apply_control()
                assert plant.data.ctrl[actuator] == pytest.approx(0)

        with socket.create_connection(hardware.address, timeout=1) as current, current.makefile("rb") as stream:
            _until(hardware, lambda: hardware.connected, enabled=False)
            hardware.after_step()
            fresh = _read_record(stream)
            assert fresh["stamp_ns"] == first["stamp_ns"]
            assert fresh["generation"] == first["generation"]
            assert fresh["permission_epoch"] != first["permission_epoch"]
            _send(current, _reply_to(first))
            _until(hardware, lambda: hardware.stale_command_count == 1, enabled=False)
            assert hardware.command_count == 1
            plant.apply_control()
            assert plant.data.ctrl[actuator] == pytest.approx(0)

            _send(current, _reply_to(fresh))
            _until(hardware, lambda: hardware.command_count == 2, enabled=False)
            plant.apply_control()
            assert plant.data.ctrl[actuator] == pytest.approx(7)


@pytest.mark.parametrize("problem", ("cross_robot_joint", "different_transmission", "nonscalar_joint"))
def test_virtual_hardware_rejects_invalid_actuator_binding(fixture_hardware_scene, problem):
    plant = fixture_hardware_scene.plant("blue_1")
    actuator = plant.binding.actuator_ids[0]
    joint = plant.binding.joint_ids[0]
    if problem == "cross_robot_joint":
        plant.model.actuator_trnid[actuator, 0] = fixture_hardware_scene.plant("red_1").binding.joint_ids[0]
    elif problem == "different_transmission":
        plant.model.actuator_trntype[actuator] = mujoco.mjtTrn.mjTRN_SITE
    else:
        plant.model.jnt_type[joint] = mujoco.mjtJoint.mjJNT_BALL
    with pytest.raises(ValueError, match="blue_1: actuator transmission must target its bound scalar joint"):
        VirtualHardware(plant, camera_hz=0)
