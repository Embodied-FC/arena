"""Exercise two virtual hardware TCP seats in an articulated mixed scene."""

import math
import socket
import time
from contextlib import ExitStack, closing

import msgpack
import numpy as np
import pytest

pytest.importorskip("mujoco")

from efc_arena.core.backends.mujoco import MujocoScene
from efc_arena.core.contracts import WorldPose
from efc_arena.core.hardware import GeometricObserver
from efc_arena.core.hardware.transport import HEADER, VERSION
from efc_arena.core.hardware.virtual import VirtualHardware, configure_virtual_hardware


def _read_record(stream):
    header = stream.read(HEADER.size)
    assert len(header) == HEADER.size, "hardware stream closed before the next record"
    (size,) = HEADER.unpack(header)
    body = stream.read(size)
    assert len(body) == size, "hardware stream closed with a partial record"
    return msgpack.unpackb(body, raw=False)


def _send(peer, record):
    body = msgpack.packb(record, use_bin_type=True)
    peer.sendall(HEADER.pack(len(body)) + body)


def _command(state, head_yaw_index, shift, *, head_kp):
    n = len(state["q"])
    q, kp, kd = state["q"].copy(), [0.0] * n, [0.0] * n
    q[head_yaw_index] += shift
    kp[head_yaw_index] = head_kp
    kd[head_yaw_index] = 1.0
    return {
        "type": "cmd", "version": VERSION, "generation": state["generation"],
        "valid": True, "cmd_type": 1, "q": q, "kp": kp, "kd": kd,
        "dq": [0.0] * n, "tau": [0.0] * n,
        "mode": [1] * n, "weight": [1.0] * n,
    }


def test_mixed_scene_routes_virtual_hardware_and_steps_native_pd(
    mixed_fixture_robot_assets, batch_library, monkeypatch,
):
    blue, red = mixed_fixture_robot_assets
    widths, limits = (1, 2), (9.0, -8.0)
    monkeypatch.setenv("ROBOCUP_BATCH_PD", "1")
    monkeypatch.setenv("ROBOCUP_BATCH_PD_LIBRARY", str(batch_library))
    scene = MujocoScene(timestep=0.002, configure_robot_spec=configure_virtual_hardware)
    scene.add_robot(blue, robot_id="blue_1", team_id=1, pose=WorldPose(-2.0, 0.5, 0.0))
    scene.add_robot(red, robot_id="red_1", team_id=2, pose=WorldPose(3.0, -0.5, math.pi))
    scene.add_ball(position=(0.0, 0.0, 0.11))
    scene.build()
    plants = (scene.plant("blue_1"), scene.plant("red_1"))
    heads = [
        plant.profile.actuator_names.index(head[0]) if (head := plant.profile.head_joints) else 0
        for plant in plants
    ]
    head_actuators = [plant.binding.actuator_ids[index] for plant, index in zip(plants, heads)]

    with ExitStack() as stack:
        seats, peers, streams = [], [], []
        for team_id, plant in enumerate(plants, 1):
            seat = stack.enter_context(closing(VirtualHardware(
                plant, team_id=team_id, motor_envelope=plant.asset.motor_envelope_factory is not None,
                observer=GeometricObserver(scene, plant.robot_id), camera_hz=100,
                sensor_data=scene.forwarded_sensor_data, command_timeout_s=3.0,
            )))
            peer = stack.enter_context(socket.create_connection(seat.address, timeout=2.0))
            seats.append(seat)
            peers.append(peer)
            streams.append(stack.enter_context(peer.makefile("rb")))

        def poll_until(predicate):
            deadline = time.monotonic() + 2.0
            while True:
                for seat in seats:
                    seat.before_step()
                if predicate():
                    return
                assert time.monotonic() < deadline, "virtual hardware did not process a TCP frame"
                time.sleep(0.001)

        def sample():
            with scene.sensor_batch():
                for seat in seats:
                    seat.after_step()
            return [(_read_record(stream), _read_record(stream)) for stream in streams]

        poll_until(lambda: all(seat.connected for seat in seats))
        initial = sample()
        for (state, observation), plant, n, ball_x in zip(initial, plants, widths, (2.0, 3.0), strict=True):
            assert (state["type"], observation["type"]) == ("state", "observation")
            assert state["stamp_ns"] == observation["stamp_ns"]
            assert state["sim_time_ns"] == observation["sim_time_ns"] == 0
            assert state["joint_names"] == list(plant.profile.actuator_names)
            assert all(len(state[field]) == n for field in ("q", "dq", "ddq", "tau_est"))
            assert state["q"] == pytest.approx(plant.profile.default_joint_positions)
            assert len(state["gyro"]) == len(state["acc"]) == 3
            assert np.isfinite(state["gyro"] + state["acc"]).all()
            assert (observation["width"], observation["height"]) == plant.profile.camera.image_size
            assert observation["self_pose"] == pytest.approx([-ball_x, 0.5, 0.0])
            ball, = [item for item in observation["objects"] if item["label"] == "Ball"]
            assert ball["position_robot"] == pytest.approx([ball_x, -0.5, 0.11])

        blue_cmd = _command(initial[0][0], heads[0], 0.25, head_kp=50.0)
        red_cmd = _command(initial[1][0], heads[1], -0.25, head_kp=200.0)
        # An oversized array closes the transport. Short vectors exercise
        # per-seat command validation while keeping both TCP sessions open.
        _send(peers[0], blue_cmd | {"q": blue_cmd["q"][:-1]})
        _send(peers[1], blue_cmd)
        poll_until(lambda: all(seat.invalid_command_count == 1 for seat in seats))
        assert [seat.command_count for seat in seats] == [0, 0]

        _send(peers[0], blue_cmd)
        poll_until(lambda: seats[0].command_count == 1)
        scene.step()
        assert scene.data.ctrl[head_actuators] == pytest.approx([limits[0], 0.0])
        assert seats[1].command_count == 0

        _send(peers[1], red_cmd)
        poll_until(lambda: seats[1].command_count == 1)
        scene.step()
        assert scene.data.ctrl[head_actuators[1]] == pytest.approx(limits[1])
        for _ in range(23):
            for seat in seats:
                seat.before_step()
            scene.step()
        assert scene.batch_pd_substeps == 25
        assert [plant.steps for plant in plants] == [25, 25]

        final = sample()
        for (before, _), (after, observation), plant, head, sign in zip(
            initial, final, plants, heads, (1, -1),
        ):
            assert after["sim_time_ns"] == observation["sim_time_ns"] == 50_000_000
            assert after["q"] == pytest.approx(scene.data.qpos[list(plant.binding.qpos_addresses)])
            assert sign * (after["q"][head] - before["q"][head]) > 0.03
            if plant.profile.head_joints:
                assert after["head"][0] == after["q"][head]
