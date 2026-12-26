"""Exercise the asynchronous observer and its seat boundaries over TCP."""

from contextlib import ExitStack, closing
import socket
from threading import Event, get_ident
import time

import msgpack
import pytest

pytest.importorskip("mujoco")

from efc_arena.core.backends.mujoco import MujocoScene
from efc_arena.core.contracts import WorldPose
from efc_arena.core.hardware import GeometricObserver
from efc_arena.core.hardware.observation_pipeline import ObservationPipeline
from efc_arena.core.hardware.transport import HEADER
from efc_arena.core.hardware.virtual import VirtualHardware, configure_virtual_hardware


@pytest.fixture
def scene(fixture_robot_asset):
    world = MujocoScene(configure_robot_spec=configure_virtual_hardware, timestep=0.002)
    world.add_robot(fixture_robot_asset, robot_id="blue")
    world.add_ball(position=(2., 0., .11))
    return world.build()


def _connect(stack, seat):
    peer = stack.enter_context(socket.create_connection(seat.address, timeout=2))
    _wait_connection(seat, True)
    return peer, stack.enter_context(peer.makefile("rb"))


def _wait_connection(seat, connected):
    deadline = time.monotonic() + 2
    while seat.connected != connected:
        seat.before_step()
        assert time.monotonic() < deadline
        if seat.connected != connected:
            time.sleep(0.001)


def _frame(stream):
    (size,) = HEADER.unpack(stream.read(HEADER.size))
    return msgpack.unpackb(stream.read(size), raw=False)


def test_in_flight_observation_preserves_capture_pose_and_order(scene):
    observer = GeometricObserver(scene, "blue", field_lines=[((2, -1, 0), (2, 1, 0))])
    entered, proceed = Event(), Event()
    main_thread = get_ident()
    plant = scene.plant("blue")

    def gated(snapshot):
        assert get_ident() != main_thread and snapshot is not scene.data
        entered.set()
        assert proceed.wait(4)
        return observer(snapshot)

    with ExitStack() as stack:
        pipeline = stack.enter_context(closing(ObservationPipeline(scene.model, workers=1)))
        stack.callback(proceed.set)
        baseline = stack.enter_context(closing(VirtualHardware(plant, observer=observer, camera_hz=100)))
        async_seat = stack.enter_context(closing(VirtualHardware(
            plant, observer=gated, camera_hz=100, observation_pipeline=pipeline,
            sensor_data=scene.forwarded_sensor_data, observation_data=lambda: scene.data,
        )))
        _, sync_stream = _connect(stack, baseline)
        _, async_stream = _connect(stack, async_seat)
        for seat in (baseline, async_seat):
            seat.after_step()
        assert entered.wait(2)
        assert async_seat.observation_count == 0
        scene.step(4)
        async_seat.after_step()
        assert scene.sim_time == pytest.approx(0.008)
        first_state, first_observation = _frame(sync_stream), _frame(sync_stream)
        assert first_observation["objects"][0]["label"] == "Ball"

        # Reset and move the ball at the same time while the observer still
        # holds the old frame. The next sample must follow it on the wire.
        scene.reset({"blue": WorldPose(0., 3., 0.)})
        scene.place_ball((3., 3., .11))
        proceed.set()
        scene.step()
        for seat in (baseline, async_seat):
            seat.after_step()
        async_seat.flush_observations()
        assert [_frame(async_stream), _frame(async_stream)] == [first_state, first_observation]
        next_state, next_observation = _frame(async_stream), _frame(async_stream)
        assert [next_state, next_observation] == [_frame(sync_stream), _frame(sync_stream)]
        assert next_observation["generation"] == 1
        assert next_observation["stamp_ns"] == next_state["stamp_ns"] == 1_010_000_000
        assert async_seat.diagnostics()["observation_pipeline"]["submitted"] == 2


def test_pending_geometry_does_not_cross_reconnect(scene):
    observer = GeometricObserver(scene, "blue")
    entered, proceed = Event(), Event()

    def gated(snapshot):
        entered.set()
        assert proceed.wait(4)
        return observer(snapshot)

    with ExitStack() as stack:
        pipeline = stack.enter_context(closing(ObservationPipeline(scene.model, workers=1)))
        stack.callback(proceed.set)
        seat = stack.enter_context(closing(VirtualHardware(
            scene.plant("blue"), observation_pipeline=pipeline, observer=gated, camera_hz=100,
        )))
        peer, first = _connect(stack, seat)
        seat.after_step()
        assert _frame(first)["type"] == "state"
        assert entered.wait(2)
        peer.shutdown(socket.SHUT_RDWR)
        _wait_connection(seat, False)
        seat.after_step()
        assert seat.observation_count == 0

        _, second = _connect(stack, seat)
        proceed.set()
        scene.step(5)
        seat.after_step()
        seat.flush_observations()
        frames = [_frame(second), _frame(second)]
        assert [(frame["type"], frame["stamp_ns"]) for frame in frames] == [
            ("state", 1_010_000_000), ("observation", 1_010_000_000),
        ]
        assert seat.observation_count == 1
        assert seat.diagnostics()["observation_pipeline"]["discarded_disconnected"] == 1
