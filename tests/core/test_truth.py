import json
import socket
from types import SimpleNamespace

import pytest

from efc_arena.core.privileged import TruthServer, capture_truth


def test_capture_records_physical_state_and_seat_identity():
    scene = SimpleNamespace(
        sim_time=2.5,
        robots=[SimpleNamespace(robot_id="blue1", team_id=7)],
        plant=lambda _: SimpleNamespace(body_position=lambda: (1.0, 2.0, 0.4)),
        robot_pose=lambda _: SimpleNamespace(yaw=0.5),
        ball_position=lambda: (3.0, 4.0, 0.11),
        ball_velocity=lambda: (0.2, 0.0, 0.0),
    )
    frame = capture_truth(scene, generation=3, player_numbers={"blue1": 1})
    assert frame["sim_time_s"] == 2.5
    assert frame["generation"] == 3
    assert frame["wall_time_ns"] > 0
    assert frame["ball"]["position"] == [3.0, 4.0, 0.11]
    assert frame["seats"]["blue1"] == {
        "team_id": 7, "player_number": 1, "position": [1.0, 2.0, 0.4], "yaw": 0.5,
    }


def test_authenticated_stream_and_shutdown():
    server = TruthServer()
    host, port, token = server.start()
    assert host == "127.0.0.1"
    try:
        with socket.create_connection((host, port), timeout=2) as wrong:
            wrong.sendall(b'{"token":"wrong"}\n')
            assert wrong.recv(1) == b""
        with socket.create_connection((host, port), timeout=2) as client:
            client.sendall((json.dumps({"token": token}) + "\n").encode())
            server.publish({"sim_time_s": 1.0, "seats": {}})
            stream = client.makefile("rb")
            assert json.loads(stream.readline()) == {"sim_time_s": 1.0, "seats": {}}
            server.publish({"sim_time_s": 2.0, "seats": {}})
            assert json.loads(stream.readline())["sim_time_s"] == 2.0
            server.stop()
            assert stream.readline() == b""
    finally:
        server.stop()
    with pytest.raises(RuntimeError):
        server.publish({})
