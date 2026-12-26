"""Launcher GameController contracts and shared match client fixtures."""

from hashlib import sha256
from pathlib import Path
import socket
import struct
import sys
import time

import msgpack
import pytest

from efc_arena.core.arena.engine import ArenaConfig, MatchEngine, RobotSpec
from efc_arena.core.arena.game_controller import official_gc_packet, parse_gc_packet
from efc_arena.core.contracts import AdminCommand, AdminVerb

LAUNCHER = Path(__file__).resolve().parents[2] / "launcher"
sys.path.insert(0, str(LAUNCHER))
from hardware_match import read_gc_routes, write_json
from seat_identity import SERVER_NAME

HEADER = struct.Struct("!I")


def test_referee_packet_preserves_official_roster_clocks_and_penalty():
    robots = tuple(
        RobotSpec(f"{side}_{player}", team, player)
        for side, team, players in (
            ("blue", 1, (1, 2, 3, 5, 7)),
            ("red", 2, (1, 2, 3, 4, 5)),
        )
        for player in players
    )
    engine = MatchEngine(
        robots,
        config=ArenaConfig(half_duration_s=700, opening_team=2, gc_team_numbers=(117, 118)),
    )
    try:
        assert engine.set_phase("ready").accepted
        assert engine.apply_admin(AdminCommand(
            AdminVerb.REFEREE, {"action": "penalize", "robot_id": "blue_2", "code": "incapable_robot"},
            issuer="game_controller",
        ), issuer_kind="game_controller").accepted
        source = bytes.fromhex(engine.gc_state["robot_packet_hex"])
        sent = official_gc_packet(engine.gc_state, 258)
        assert sent == source[:5] + b"\x02" + source[6:]
        packet = parse_gc_packet(sent)
    finally:
        engine.close()

    assert packet.version == 20
    assert packet.packet_number == 2
    assert packet.players_per_team == 5
    assert packet.kicking_team == 118
    assert (packet.secs_remaining, packet.secondary_time) == (700, 45)
    blue, red = packet.teams
    assert (blue.team_number, red.team_number) == (117, 118)
    assert blue.penalties == (0, 5, 0, 13, 0, 13, 0) + (13,) * 13
    assert red.penalties == (0,) * 5 + (13,) * 15


def await_file(path, process, log_path):
    deadline = time.monotonic() + 20
    while not path.exists():
        assert process.poll() is None, log_path.read_text()
        assert time.monotonic() < deadline, f"launcher did not write {path.name}"
        time.sleep(.05)


def simulate_controller(row, *, command_gate=None, observation_seen=None, tls=None, adjust_command=None):
    first_pose = None
    received_camera = False
    peers = socket.create_connection((row["host"], row["port"]), timeout=30 if row["rgbd"] else 10)
    if tls is not None:
        peers = tls.wrap_socket(peers, server_hostname=SERVER_NAME)
    joints = row.get("joint_names")
    width = len(joints) if joints is not None else 31
    zero, one = [0.0] * width, [1.0] * width
    with peers as peer:
        peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        with peer.makefile("rb") as stream:
            while True:
                try:
                    header = stream.read(HEADER.size)
                    if not header:
                        break
                    size, = HEADER.unpack(header)
                    payload = stream.read(size)
                except ConnectionResetError:
                    break
                frame = msgpack.unpackb(payload, raw=False)
                assert frame["type"] in ("state", "observation", "camera")
                assert {"analysis_asset", "analysis_plugin"}.isdisjoint(frame)
                if row.get("perception") == "vision":
                    assert {"self_pose", "objects", "lines_robot", "corners_robot"}.isdisjoint(frame)
                if frame["type"] == "observation" and first_pose is None:
                    assert row.get("perception") != "vision"
                    first_pose = frame["self_pose"]
                    if observation_seen is not None:
                        observation_seen.set()
                if frame["type"] == "camera" and not received_camera:
                    pixels = frame["width"] * frame["height"]
                    assert pixels > 0 and len(frame["rgb"]) == 3 * pixels
                    assert len(frame["depth"]) == 4 * pixels
                    received_camera = True
                if frame["type"] == "state":
                    assert len(frame["q"]) == width
                    if command_gate is not None and not command_gate.is_set():
                        continue
                    tags = {}
                    if row.get("referee_balance"):
                        tags = {
                            "permission_epoch": frame["permission_epoch"],
                            "restricted": frame["restricted"],
                            "source_stamp_ns": frame["stamp_ns"],
                        }
                    else:
                        assert "permission_epoch" not in frame and "restricted" not in frame
                    command = {
                        "type": "cmd", "version": 1, "cmd_type": 1, "valid": True,
                        "generation": frame["generation"], "mode": one, "weight": one,
                        "q": frame["q"], "dq": zero, "tau": zero, "kp": [20.0] * width, "kd": one,
                        **tags,
                    }
                    if adjust_command is not None and not adjust_command(frame, command):
                        continue
                    cmd = msgpack.packb(command)
                    try:
                        peer.sendall(HEADER.pack(len(cmd)) + cmd)
                    except (BrokenPipeError, ConnectionResetError):
                        break
    assert (first_pose is None) == (row.get("perception") == "vision")
    assert received_camera is row["rgbd"]
    return first_pose


def test_direct_gc_routes_require_current_unique_assignment(tmp_path):
    endpoints = tmp_path / 'endpoints.json'
    endpoints.write_bytes(b'{}')
    names = {'blue_1', 'red_1'}
    path = tmp_path / 'external-routes.json'

    def routes():
        return read_gc_routes(path, endpoints, names)

    assert routes() is None
    record = dict(schema=1, run_id='current', endpoints_sha256=sha256(b'{}').hexdigest(),
                  targets={'blue_1': '10.1.0.2', 'red_1': '10.2.0.2'},
                  team_interfaces={'117': '10.1.0.3', '118': '10.2.0.3'})
    write_json(path, record)
    run_id, targets, interfaces = routes()
    assert run_id == record["run_id"]
    assert set(targets) == set(record["targets"].values())
    assert interfaces == {int(team): ip for team, ip in record["team_interfaces"].items()}
    for change in (
        {'run_id': ''}, {'endpoints_sha256': 'stale'},
        {'targets': {'blue_1': '10.1.0.2'}}, {'targets': dict.fromkeys(names, '10.1.0.2')},
        {'team_interfaces': {'117': '10.1.0.3', '118': '127.0.0.1'}},
        {'team_interfaces': {'117': '10.1.0.3', '118': '10.1.0.3'}},
        {'shared_gc_interface': True}, {'shared_gc_interface': 0},
        {'shared_gc_interface': True, 'team_interfaces': {'117': '10.1.0.2', '118': '10.1.0.2'}},
    ):
        write_json(path, record | change)
        with pytest.raises(ValueError):
            routes()

    write_json(path, record | {'shared_gc_interface': True,
                               'team_interfaces': {'117': '10.1.0.3', '118': '10.1.0.3'}})
    assert routes() == ('current', ('10.1.0.2', '10.2.0.2'), {117: '10.1.0.3', 118: '10.1.0.3'})
