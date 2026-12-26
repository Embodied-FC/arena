"""Real camera pixels from one trusted browser and two calibrated hardware seats."""

from contextlib import ExitStack, closing, contextmanager
from dataclasses import replace
import os
from queue import Empty, Queue
import runpy
import socket
from threading import Event
import time

import msgpack
import mujoco
import numpy as np
import pytest

from efc_arena.core.backends.mujoco import MujocoScene
from efc_arena.core.contracts import WorldPose
from efc_arena.core.field import build_pitch_only_xml, demo_field_dimensions
from efc_arena.core.hardware.geometric import OPTICAL_TO_OPENGL, VIRTUAL_CAMERA_NAME
from efc_arena.core.hardware.observation_pipeline import ObservationPipeline
from efc_arena.core.hardware.rgbd import SharedRgbdRenderer
from efc_arena.core.hardware.transport import HEADER
from efc_arena.core.hardware.virtual import VirtualHardware, configure_virtual_hardware
from efc_arena.server.app import MatchConfig, MatchHost, robots_for_match
from efc_arena.server.rgbd import create_rgbd_renderer


def _eventually(get, *, seconds=15, interval=.005):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = get()
        if value is not None:
            return value
        time.sleep(interval)
    pytest.fail("RGB-D render did not complete")


@pytest.fixture
def camera_scene():
    model = mujoco.MjModel.from_xml_string('''
        <mujoco><worldbody><camera name="a"/><camera name="b"/><body pos="0 0 1">
          <freejoint/><geom size=".15"/></body></worldbody></mujoco>
    ''')
    return model, mujoco.MjData(model)


class ControlledRenderer:
    def __init__(self, sizes):
        self.sizes = sizes
        self.requests = Queue()
        self.replies = Queue()
        self.closed = Event()

    @contextmanager
    def open(self, stop):
        try:
            yield self
        finally:
            self.closed.set()

    def submit(self, batch_id, snapshots):
        self.requests.put((batch_id, snapshots))

    def receive(self, timeout):
        try:
            return self.replies.get(timeout=timeout)
        except Empty:
            return None

    def finish(self, request):
        batch_id, snapshots = request
        images = []
        for snapshot in snapshots:
            width, height = self.sizes[snapshot.camera]
            images.append((b"rgb" * (width * height), np.float32(snapshot.qpos[0]).tobytes() * (width * height)))
        self.replies.put((batch_id, images))


def test_capture_batch_commits_whole_and_copies_scene_once(camera_scene):
    model, data = camera_scene
    sizes = {0: (1, 1), 1: (1, 1)}
    backend = ControlledRenderer(sizes)
    with closing(SharedRgbdRenderer(model, sizes, backend.open)) as renderer:
        with renderer.capture_batch(1.):
            renderer.submit(0, data, {"stamp_ns": 1}, (0, 1), 1.)
            with pytest.raises(Empty):
                backend.requests.get(timeout=.025)
            renderer.submit(1, data, {"stamp_ns": 1}, (1, 7), 1.)
        data.qpos[0] = 100
        batch = backend.requests.get(timeout=1)
        first, second = batch[1]
        assert first.qpos is second.qpos
        assert [first.camera, second.camera] == [0, 1]
        assert first.qpos[0] == 0
        backend.finish(batch)
        assert _eventually(lambda: renderer.take(0, (0, 1), 1.))["stamp_ns"] == 1
        assert renderer.take(1, (1, 7), 1.)["stamp_ns"] == 1

        # The simulation clock can be frozen even while the underlying scene changes.
        with pytest.raises(ValueError, match="different physics states"):
            with renderer.capture_batch(2.):
                renderer.submit(0, data, {"stamp_ns": 2}, (0, 1), 2.)
                data.qpos[0] = 101
                renderer.submit(1, data, {"stamp_ns": 2}, (1, 7), 2.)
        with pytest.raises(Empty):
            backend.requests.get(timeout=.025)


def test_rgbd_keeps_two_in_flight_and_latest_pending_per_camera(camera_scene):
    model, data = camera_scene
    sizes = {0: (1, 1), 1: (1, 1)}
    backend = ControlledRenderer(sizes)
    session = (0, 1)
    with closing(SharedRgbdRenderer(model, sizes, backend.open)) as renderer:
        def submit(camera, stamp):
            renderer.submit(camera, data, {"stamp_ns": stamp}, session, 1.)

        submit(0, 1)
        first = backend.requests.get(timeout=1)
        submit(0, 2)
        second = backend.requests.get(timeout=1)
        # Capture a shared snapshot while both batches are in flight. Camera 0's
        # pending capture is replaced; camera 1 retains its original snapshot.
        data.qpos[0] = 3
        with renderer.capture_batch(1.):
            submit(0, 3)
            submit(1, 3)
        data.qpos[0] = 4
        submit(0, 4)
        with pytest.raises(Empty):
            backend.requests.get(timeout=.025)

        backend.finish(second)
        assert _eventually(lambda: renderer.take(0, session, 1.))["stamp_ns"] == 2
        third = backend.requests.get(timeout=1)
        assert [(sample.camera, sample.qpos[0]) for sample in third[1]] == [(1, 3)]
        backend.finish(first)
        fourth = backend.requests.get(timeout=1)
        assert [(sample.camera, sample.qpos[0]) for sample in fourth[1]] == [(0, 4)]
        assert renderer.take(0, session, 1.) is None
        backend.finish(fourth)
        backend.finish(third)
        assert _eventually(lambda: renderer.take(0, session, 1.))["stamp_ns"] == 4
        assert _eventually(lambda: renderer.take(1, session, 1.))["stamp_ns"] == 3


def test_rgbd_frozen_peer_gets_one_current_frame_and_close_interrupts(camera_scene):
    model, data = camera_scene
    sizes = {0: (1, 1), 1: (1, 1)}
    backend = ControlledRenderer(sizes)
    with closing(SharedRgbdRenderer(model, sizes, backend.open)) as renderer:
        # An old connection and an old reset generation cannot overwrite the
        # reconnect's one image. Its exact frozen stamp remains valid after a slow readback.
        for session, stamp in [((1, 1), 7), ((1, 2), 6), ((0, 2), 7), ((1, 2), 7)]:
            with renderer.capture_batch(6.):
                renderer.submit(0, data, {"stamp_ns": stamp}, session, 6.)
                renderer.submit(1, data, {"stamp_ns": 8}, (1, 2), 6.)
            backend.finish(backend.requests.get(timeout=1))
            _eventually(lambda: renderer.take(1, (1, 2), 10., frozen_stamp_ns=8))
            frame = renderer.take(0, (1, 2), 10., frozen_stamp_ns=7)
            assert (frame is not None) == (session == (1, 2) and stamp == 7)

        renderer.submit(0, data, {"stamp_ns": 7}, (1, 2), 6.)
        older = backend.requests.get(timeout=1)
        renderer.submit(0, data, {"stamp_ns": 7}, (2, 3), 6.)
        newer = backend.requests.get(timeout=1)
        renderer.submit(1, data, {"stamp_ns": 8}, (1, 2), 7.)
        backend.finish(older)
        backend.requests.get(timeout=1)
        # Releasing a slot for camera 1 proves the old result was processed.
        assert renderer.take(0, (1, 2), 10., frozen_stamp_ns=7) is None
        backend.finish(newer)
        assert _eventually(lambda: renderer.take(0, (2, 3), 10., frozen_stamp_ns=7))["stamp_ns"] == 7
        # Camera 1 is still in flight when the renderer closes.
    assert backend.closed.is_set()


def test_rgbd_does_not_wait_for_an_in_flight_geometric_sample(fixture_robot_asset):
    scene = MujocoScene(configure_robot_spec=configure_virtual_hardware, timestep=.002)
    scene.add_robot(fixture_robot_asset, robot_id="seat")
    scene.build()
    plant = scene.plant("seat")
    camera = int(scene.model.camera(plant.binding.prefix + VIRTUAL_CAMERA_NAME).id)
    sizes = {camera: plant.profile.camera.image_size}
    backend = ControlledRenderer(sizes)
    entered, release = Event(), Event()

    def observe(_):
        entered.set()
        assert release.wait(4.)
        return {}

    with ExitStack() as stack:
        geometry = stack.enter_context(closing(ObservationPipeline(scene.model, workers=1)))
        stack.callback(release.set)
        renderer = stack.enter_context(closing(SharedRgbdRenderer(scene.model, sizes, backend.open)))
        seat = stack.enter_context(closing(VirtualHardware(
            plant, state_hz=1., camera_hz=1., observation_pipeline=geometry, observer=observe,
            rgbd=True, rgbd_hz=10., rgbd_renderer=renderer, sensor_data=scene.forwarded_sensor_data,
        )))
        stack.enter_context(socket.create_connection(seat.address, timeout=1))

        def connect():
            seat.before_step()
            return True if seat.connected else None

        def sample(now):
            with scene.sensor_batch(), renderer.capture_batch(now):
                seat.after_step()
            return True if seat.camera_count == 1 else None

        _eventually(connect, seconds=1.)
        assert sample(10.) is None
        assert entered.wait(1.)
        first = backend.requests.get(timeout=1)
        scene.step()
        assert sample(10.1) is None
        backend.requests.get(timeout=1)
        backend.finish(first)
        _eventually(lambda: sample(10.1), seconds=1.)
        assert (seat.state_count, seat.observation_count) == (1, 0)
        release.set()
        seat.flush_observations()
        assert seat.observation_count == 1


def test_host_batches_wall_clock_rgbd_and_keeps_geometric_phases(fixture_robot_asset, repo_root, monkeypatch):
    runner = repo_root / "launcher/hardware_match.py"
    monkeypatch.syspath_prepend(str(runner.parent))
    launcher = runpy.run_path(str(runner))
    robot_status, poll_paused_hardware = launcher["robot_status"], launcher["poll_paused_hardware"]
    roster = robots_for_match(1)
    match = MatchHost(fixture_robot_asset, MatchConfig(
        robots=roster, hardware_only=True, external_robots=frozenset(robot.robot_id for robot in roster),
    ), configure_robot_spec=configure_virtual_hardware)
    scene = match.scene
    sizes = {int(scene.model.camera(plant.binding.prefix + VIRTUAL_CAMERA_NAME).id): plant.profile.camera.image_size
             for plant in scene.plants.values()}
    backend = ControlledRenderer(sizes)
    with ExitStack() as stack:
        stack.callback(match.stop)
        renderer = stack.enter_context(closing(SharedRgbdRenderer(scene.model, sizes, backend.open)))
        now = 10.
        match.external_sensor_scope = lambda: renderer.capture_batch(now)
        seats, peers = [], []
        for index, setup in enumerate(roster):
            seat = stack.enter_context(closing(VirtualHardware(
                scene.plant(setup.robot_id), team_id=setup.team_id,
                rgbd=True, rgbd_hz=2., rgbd_renderer=renderer,
                camera_hz=10., observation_phase_s=index * .05,
                observer=lambda _: {}, sensor_data=scene.forwarded_sensor_data,
                referee_balance=True, command_clock=lambda: now,
            )))
            seats.append(seat)
            peers.append(stack.enter_context(socket.create_connection(seat.address, timeout=1)))
            match.external_motion[setup.robot_id] = seat.before_step
            match.external_sensors[setup.robot_id] = seat.after_step

        def connect():
            for seat in seats:
                seat.poll_warmup_commands()
            return True if all(seat.connected for seat in seats) else None

        _eventually(connect, seconds=1.)
        with scene.sensor_batch(), renderer.capture_batch(now):
            for seat in seats:
                seat.warmup(clock_s=0.)
        warmup = backend.requests.get(timeout=1)
        assert {sample.camera for sample in warmup[1]} == sizes.keys()
        backend.finish(warmup)

        now += .5
        match._step_world(1)
        live = backend.requests.get(timeout=1)
        assert {sample.camera for sample in live[1]} == sizes.keys()
        assert live[1][0].qpos is live[1][1].qpos
        np.testing.assert_array_equal(live[1][0].qpos, scene.data.qpos)
        assert [seat.observation_count for seat in seats] == [2, 1]
        backend.finish(live)

        hardware = {seat.robot_id: seat for seat in seats}
        verified_connections = {}

        def paused_poll():
            with scene.sensor_batch(), renderer.capture_batch(now):
                poll_paused_hardware(
                    hardware, verified_connections, rgbd=True, debug=False, command_clock=lambda: now,
                )

        def current_camera():
            paused_poll()
            return True if all(seat.camera_ready for seat in seats) else None

        _eventually(current_camera, seconds=1.)
        first = seats[0]
        first.set_referee_permission(enabled=False)
        peers[0].shutdown(socket.SHUT_RDWR)

        def disconnected():
            paused_poll()
            return True if not first.connected else None

        _eventually(disconnected, seconds=1.)
        # An in-flight live frame can still reach the old connection until disconnect is observed.
        before = first.state_count, first.observation_count, first.camera_count
        peer = stack.enter_context(socket.create_connection(first.address, timeout=1))
        stream = stack.enter_context(peer.makefile("rb"))

        def read_frame():
            (size,) = HEADER.unpack(stream.read(HEADER.size))
            return msgpack.unpackb(stream.read(size), raw=False)

        def status():
            return robot_status(
                first.robot_id, first, match, now=now, gc_ready=True, rgbd=True, started=True,
                paused=verified_connections.get(first.robot_id) == first.telemetry_connection,
            )

        def reconnected():
            paused_poll()
            return True if first.connected else None

        _eventually(reconnected, seconds=1.)
        assert not first.camera_ready
        assert first.camera_count == before[2]
        assert status() == "hold"
        state, observation = read_frame(), read_frame()
        assert (state["type"], observation["type"]) == ("state", "observation")
        assert state["restricted"]
        assert state["sim_time_ns"] == observation["sim_time_ns"] == round(scene.sim_time * 1e9)
        assert state["stamp_ns"] == observation["stamp_ns"] == first.ros_clock_ns
        frozen = backend.requests.get(timeout=1)
        (frozen_camera,) = frozen[1]
        np.testing.assert_array_equal(frozen_camera.qpos, scene.data.qpos)
        backend.finish(frozen)
        _eventually(current_camera, seconds=1.)
        camera_frame = read_frame()
        assert camera_frame["type"] == "camera"
        assert camera_frame["stamp_ns"] == state["stamp_ns"]
        assert camera_frame["generation"] == observation["generation"] == state["generation"]
        assert status() == "hold"

        count = len(state["q"])
        zero, one = [0.] * count, [1] * count
        command = msgpack.packb({
            "type": "cmd", "version": 1, "cmd_type": 1, "valid": True,
            "q": state["q"], "dq": zero, "tau": zero, "kp": one, "kd": one, "mode": one, "weight": one,
            "generation": state["generation"], "permission_epoch": state["permission_epoch"],
            "restricted": state["restricted"], "source_stamp_ns": state["stamp_ns"],
        }, use_bin_type=True)
        peer.sendall(HEADER.pack(len(command)) + command)

        def current_command():
            paused_poll()
            return status() if first.command_available(now=now) else None

        assert _eventually(current_command, seconds=1.) in ("ready", "active")
        verified = first.telemetry_connection
        assert verified_connections[first.robot_id] == verified
        assert (first.state_count, first.observation_count, first.camera_count) == tuple(value + 1 for value in before)
        with pytest.raises(Empty):
            backend.requests.get(timeout=.025)

        # A human can wait longer than the command lease before clicking resume.
        now += .201
        paused_poll()
        assert not first.command_available(now=now)
        assert status() in ("ready", "active")
        held, applied = first.referee_hold_steps, first.referee_balance_applied_steps
        first.before_step(enabled=False)
        assert first.referee_hold_steps == held + 1
        assert first.referee_balance_applied_steps == applied

        peer.shutdown(socket.SHUT_RDWR)
        _eventually(disconnected, seconds=1.)
        replacement = stack.enter_context(socket.create_connection(first.address, timeout=1))
        _eventually(reconnected, seconds=1.)
        assert first.telemetry_connection != verified
        backend.finish(backend.requests.get(timeout=1))
        _eventually(current_camera, seconds=1.)
        assert status() == "hold"
        stale_before = first.stale_command_count
        replacement.sendall(HEADER.pack(len(command)) + command)

        def stale_received():
            paused_poll()
            return True if first.stale_command_count > stale_before else None

        _eventually(stale_received, seconds=1.)
        assert verified_connections[first.robot_id] == verified
        assert status() == "hold"


@pytest.mark.skipif(os.environ.get("T2_TEST_RGBD") != "1", reason="requires an Arena-host headless Chrome or Chromium")
def test_three_cameras_render_calibrated_pitch_ball_and_robot_occlusion(mixed_fixture_robot_assets, tmp_path):
    field = demo_field_dimensions(12., 8., 2.)
    scene = MujocoScene(base_xml=build_pitch_only_xml(field, tmp_path),
                        configure_robot_spec=configure_virtual_hardware)
    teams = {"blue": 1, "red": 2}
    for (name, team), asset, size, position, yaw, intrinsics in zip(
        teams.items(), mixed_fixture_robot_assets, [(100, 100), (96, 64)],
        [(-1., 0.), (.9, -.8)], [0., np.pi], [[68., 77., 37., 24.], [64., 51., 55., 25.]],
    ):
        # Both lens offsets stay ahead of the body surface. Deliberately use
        # nonsquare pixels and off-center principal points.
        optical_to_head = ((0, 0, 1, .13), (-1, 0, 0, 0), (0, -1, 0, 0), (0, 0, 0, 1))
        profile = replace(asset.profile, camera=replace(asset.profile.camera, position=(.13, 0., 0.),
                          image_size=size, intrinsics=tuple(intrinsics), optical_to_head=optical_to_head))
        asset.profile = profile
        scene.add_robot(asset, robot_id=name, team_id=team, pose=WorldPose(*position, yaw))
    scene.add_ball(position=(1., -.28, .11))
    scene.build()
    model, data = scene.model, scene.data
    ids = {name: int(model.camera(plant.binding.prefix + VIRTUAL_CAMERA_NAME).id)
           for name, plant in scene.plants.items()}
    blue, red = ids["blue"], ids["red"]
    red_root = scene.plant("red").binding.root_qpos_address
    ball_address = int(model.joint("ball_free").qposadr[0])
    radius = .11

    def submit(renderer, camera, stamp):
        mujoco.mj_forward(model, data)
        renderer.submit(camera, data, {"stamp_ns": stamp, "sim_time_ns": stamp - 2}, (0, 1), 1.)

    def img(renderer, camera, size, stamp):
        frame = _eventually(lambda: renderer.take(camera, (0, 1), 1.))
        assert frame.keys() == {"rgb", "depth", "stamp_ns", "sim_time_ns"}
        assert (frame["stamp_ns"], frame["sim_time_ns"]) == (stamp, stamp - 2)
        width, height = size
        return (np.frombuffer(frame["rgb"], np.uint8).reshape(height, width, 3),
                np.frombuffer(frame["depth"], "<f4").reshape(height, width))

    def ball_pixel(camera, center, intrinsics):
        optical = OPTICAL_TO_OPENGL @ data.cam_xmat[camera].reshape(3, 3).T @ (center - data.cam_xpos[camera])
        fx, fy, cx, cy = intrinsics
        col, row = np.rint([cx + fx * optical[0] / optical[2], cy + fy * optical[1] / optical[2]]).astype(int)
        ray = np.array([(col - cx) / fx, (row - cy) / fy, 1.])
        rd = np.dot(optical, ray)
        rr = np.dot(ray, ray)
        # Ray is parameterized by +Z optical depth, not Euclidean range.
        depth = (rd - np.sqrt(rd * rd - rr * (np.dot(optical, optical) - radius * radius))) / rr
        return int(row), int(col), depth

    with closing(create_rgbd_renderer(scene, field.to_payload(), teams)) as renderer:
        submit(renderer, blue, 100)
        blue_px = ball_pixel(blue, data.qpos[ball_address:ball_address + 3], (68., 77., 37., 24.))
        # Move the ball before the first frame can finish; Red sees the new pose.
        data.qpos[ball_address:ball_address + 3] = (-1., -.26, .11)
        submit(renderer, red, 200)
        red_px = ball_pixel(red, data.qpos[ball_address:ball_address + 3], (64., 51., 55., 25.))
        for photo, (row, col, expected) in [
            (img(renderer, blue, (100, 100), 100), blue_px),
            (img(renderer, red, (96, 64), 200), red_px),
        ]:
            rgb, depth = photo
            assert depth[row, col] == pytest.approx(expected, abs=.003)
            assert depth[row + 8, col] > 0  # floor under the ball
            assert rgb[row + 8, col, 1] > rgb[row + 8, col, 0] + 25
            assert np.linalg.norm(rgb[row, col].astype(float) - rgb[row + 8, col]) > 30
            # Looking above the stadium leaves the sky with no depth return.
            assert depth[0, rgb.shape[1] // 2] == 0.

        # Put the ball directly behind Red's chassis along Blue's optical ray,
        # with the ball deliberately in the air so floor-plane depth differs.
        data.qpos[ball_address:ball_address + 3] = (1., -.28, .4)
        data.qpos[red_root:red_root+3] = (0., -.13, .4)
        submit(renderer, blue, 300)
        row, col, _ = ball_pixel(blue, data.qpos[ball_address:ball_address + 3], (68., 77., 37., 24.))
        occluded_rgb, occluded = img(renderer, blue, (100, 100), 300)
        assert occluded[row, col] == pytest.approx(.77, abs=.02)
        data.qpos[red_root + 1] = -.9
        submit(renderer, blue, 400)
        clear_rgb, clear = img(renderer, blue, (100, 100), 400)
        assert clear[row, col] == pytest.approx(ball_pixel(blue, data.qpos[ball_address:ball_address + 3],
                                                           (68., 77., 37., 24.))[2], abs=.003)
        assert not np.array_equal(occluded_rgb[row, col], clear_rgb[row, col])

        # Use the single-camera exposures as a reference for the atlas. Request
        # the two calibrated views in reverse order, then swap them back. Tile
        # placement, row flips and binary slicing must not change either image.
        submit(renderer, red, 401)
        red_rgb, red_depth = img(renderer, red, (96, 64), 401)
        for stamp, order in [(500, (red, blue)), (600, (blue, red))]:
            with renderer.capture_batch(1.):
                for camera in order:
                    submit(renderer, camera, stamp)
            for camera, size, reference_rgb, reference_depth in [
                (blue, (100, 100), clear_rgb, clear), (red, (96, 64), red_rgb, red_depth),
            ]:
                rgb, depth = img(renderer, camera, size, stamp)
                np.testing.assert_allclose(depth, reference_depth, atol=1e-4, rtol=1e-5)
                np.testing.assert_allclose(rgb, reference_rgb, atol=1)
