"""Host integration: real MuJoCo and ten TCP fixtures, no ROS or Docker."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import gzip
import json
import math
import os
from pathlib import Path
import socket
import stat
import struct
import subprocess
import sys
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import msgpack
import pytest

from robocup_core.arena.engine import MatchEngine, SeatSpec
from robocup_core.arena.game_controller import parse_gc_packet

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
from run_roboverse_hardware_match import fleet_readiness, referee_packet, write_json


HEADER = struct.Struct("!I")
ZERO, ONE = [0.0] * 31, [1.0] * 31
CONTRACT = "t2-torque-speed-pd-v1"
HARDWARE_ONLY_ENTRY = """
import runpy
import sys

blocked = (
    "torch", "websockets", "robots.t1", "robots.motion_services", "t2_motion",
    "robots.t2.parallel", "robots.t2.motion_bridge",
    "robocup_core.pilots", "robocup_core.testing",
    "robocup_core.robot.authority", "robocup_core.robot.context", "robocup_core.robot.executor",
    "robocup_core.robot.gateway", "robocup_core.robot.gates", "robocup_core.robot.policy_runtime",
    "robocup_core.robot.recovery_guard", "robocup_core.robot.skill_registry", "robocup_core.robot.skills",
    "workbench._player_payloads", "workbench._player_queue", "workbench._player_session", "workbench._player_ws",
    "workbench._filament", "workbench._seat_filament", "workbench.render",
)
attempted = []

def forbidden(name):
    return any(name == root or name.startswith(root + ".") for root in blocked)

class RejectSimulatorPolicies:
    def find_spec(self, fullname, path=None, target=None):
        if forbidden(fullname):
            attempted.append(fullname)
            raise AssertionError(f"hardware launcher tried to import {fullname}")

assert not any(forbidden(name) for name in sys.modules)
sys.meta_path.insert(0, RejectSimulatorPolicies())
try:
    runpy.run_path(sys.argv.pop(1), run_name="__main__")
finally:
    assert not attempted, attempted
"""


def test_referee_packet_marks_unoccupied_roster_slots_as_substitutes():
    engine = MatchEngine(tuple(
        SeatSpec(f"{side}_{player}", team, "t2")
        for side, team, players in (
            ("blue", 1, (1, 2, 3, 5, 7)),
            ("red", 2, (1, 2, 3, 4, 5)),
        )
        for player in players
    ))
    engine.penalties["blue_2"] = "illegal_position"
    match = SimpleNamespace(engine=engine, config=SimpleNamespace(duration_s=600))

    packet = parse_gc_packet(referee_packet(match, 258))

    assert packet.packet_number == 2
    assert packet.players_per_team == 5
    assert packet.teams[0].team_number == 117
    assert packet.teams[1].team_number == 118
    assert packet.teams[0].penalties == (0, 1, 0, 11, 0, 11, 0) + (11,) * 13
    assert packet.teams[1].penalties == (0,) * 5 + (11,) * 15


def await_file(path, process, log_path):
    deadline = time.monotonic() + 20
    while not path.exists():
        assert process.poll() is None, log_path.read_text()
        assert time.monotonic() < deadline, f"launcher did not write {path.name}"
        time.sleep(.05)


def simulate_controller(row):
    first_pose = None
    referee = None
    received_camera = False
    with socket.create_connection((row["host"], row["port"]), timeout=30 if row["rgbd"] else 10) as peer:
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
                if frame["type"] == "observation" and first_pose is None:
                    first_pose = frame["self_pose"]
                if frame["type"] == "game_controller":
                    referee = frame["data"]
                if frame["type"] == "camera" and not received_camera:
                    pixels = frame["width"] * frame["height"]
                    assert pixels > 0 and len(frame["rgb"]) == 3 * pixels
                    assert len(frame["depth"]) == 4 * pixels
                    received_camera = True
                if frame["type"] == "state":
                    tags = {}
                    if row.get("referee_balance"):
                        tags = {
                            "permission_epoch": frame["permission_epoch"],
                            "restricted": frame["restricted"],
                            "source_stamp_ns": frame["stamp_ns"],
                        }
                    else:
                        assert "permission_epoch" not in frame and "restricted" not in frame
                    cmd = msgpack.packb({
                        "type": "cmd", "version": 1, "cmd_type": 1, "valid": True,
                        "generation": frame["generation"], "mode": ONE, "weight": ONE,
                        "q": frame["q"], "dq": ZERO, "tau": ZERO, "kp": [20.0] * 31, "kd": ONE,
                        **tags,
                    })
                    try:
                        peer.sendall(HEADER.pack(len(cmd)) + cmd)
                    except (BrokenPipeError, ConnectionResetError):
                        break
    assert first_pose is not None and referee is not None
    assert received_camera is row["rgbd"]
    return first_pose, referee


def write_receipt(fleet, row, **overrides):
    request_dir = fleet / row["name"]
    request_dir.mkdir(exist_ok=True)
    data = {
        "ready": True, "run_id": "fixture", "seat": row["name"], "domain_id": row["domain_id"],
        "rgbd": row["rgbd"], "motor_envelope": row["motor_envelope"],
        "actuator_contract": row["actuator_contract"], "actuator_state": "verified",
        "observed": {"/robocup/game_controller": {"teams": [117, 118]}},
    }
    write_json(request_dir / "readiness.json", data | overrides)


def test_fleet_receipt_must_match_actuator_and_rgbd_mode_and_stay_fresh(tmp_path):
    name = "red_5"
    endpoint = dict(port=20005, role="defender", player=5, team=2, team_number=118,
                    rgbd=True, motor_envelope=True, actuator_contract=CONTRACT)
    row = dict(name=name, **endpoint, brain_team=118, domain_id=79, container_id=name)
    endpoints = tmp_path / "hardware_endpoints.json"
    write_json(tmp_path / "fleet.json", dict(run_id="fixture", endpoints=str(endpoints), seats=[row]))
    for overrides in (
        {"rgbd": False},
        {"actuator_contract": None},
        {"actuator_state": "rejected"},
        {"observed": {"/robocup/game_controller": {"teams": [117]}}},
    ):
        write_receipt(tmp_path, row, **overrides)
        assert fleet_readiness(tmp_path, endpoints, {name: endpoint})[1] == set()
    write_receipt(tmp_path, row)
    assert fleet_readiness(tmp_path, endpoints, {name: endpoint})[1] == {name}
    past = time.time() - 30
    os.utime(tmp_path / name / "readiness.json", (past, past))
    assert fleet_readiness(tmp_path, endpoints, {name: endpoint})[1] == set()
    endpoint["referee_balance"] = True
    with pytest.raises(ValueError, match="referee balance"):
        fleet_readiness(tmp_path, endpoints, {name: endpoint})
    row["referee_balance"] = True
    write_json(tmp_path / "fleet.json", dict(run_id="fixture", endpoints=str(endpoints), seats=[row]))
    write_receipt(tmp_path, row)
    assert fleet_readiness(tmp_path, endpoints, {name: endpoint})[1] == {name}


@pytest.mark.parametrize(("referee_balance", "rgbd"), [
    (False, False),
    (True, False),
    pytest.param(True, True, marks=pytest.mark.skipif(
        os.environ.get("ROBOCUP_TEST_RGBD") != "1", reason="needs a MuJoCo rendering context",
    )),
])
def test_real_host_runner_waits_for_tenth_seat_and_records_both_sides(tmp_path, referee_balance, rgbd):
    from robocup_core.arena.replay import load_bundle

    match, fleet = tmp_path / "match", tmp_path / "fleet"
    endpoints_path = match / "hardware_endpoints.json"
    summary_path = match / "match.json"
    log_path = tmp_path / "launcher.log"
    warmup = 30 if rgbd else 12
    command = [
        sys.executable, "-c", HARDWARE_ONLY_ENTRY, str(SCRIPTS / "run_roboverse_hardware_match.py"),
        "--out", str(match), "--fleet-run-dir", str(fleet),
        "--duration", "11", "--warmup-timeout", str(warmup), "--opening-team", "2", "--view", "--truth",
    ]
    if referee_balance:
        command.append("--referee-balance")
    if rgbd:
        # Verify RGBD delivery on software GL while geometric observations keep their default cadence.
        command.extend(("--rgbd", "--rgbd-hz", "0.3"))
    with log_path.open("w") as log, ThreadPoolExecutor(max_workers=10) as pool:
        process = subprocess.Popen(command, cwd=tmp_path, stdout=log, stderr=subprocess.STDOUT)
        try:
            await_file(endpoints_path, process, log_path)
            await_file(match / "view.json", process, log_path)
            await_file(match / "spectator.json", process, log_path)
            endpoints = json.loads(endpoints_path.read_text())
            assert len(endpoints) == 10
            assert all(row["motor_envelope"] and row["actuator_contract"] == CONTRACT
                       and row["rgbd"] is rgbd for row in endpoints.values())
            assert all((row.get("referee_balance") is True if referee_balance else "referee_balance" not in row)
                       for row in endpoints.values())
            assert {name: row["team_number"] for name, row in endpoints.items()} == {
                f"{color}_{player}": team
                for color, team in (("blue", 117), ("red", 118)) for player in range(1, 6)
            }
            controllers = {name: pool.submit(simulate_controller, row) for name, row in endpoints.items()}
            fleet.mkdir()
            rows = [
                dict(name=name, **row, brain_team=row["team_number"], domain_id=70 + index, container_id=name)
                for index, (name, row) in enumerate(endpoints.items())
            ]
            manifest = {"run_id": "fixture", "endpoints": str(endpoints_path), "seats": rows}
            write_json(fleet / "fleet.json", manifest)
            for row in rows[:-1]:
                write_receipt(fleet, row)
            last = rows[-1]
            write_receipt(fleet, last, observed={"/robocup/game_controller": {"teams": [117]}})
            assert last["name"] == "red_5"
            _, ready = fleet_readiness(fleet, endpoints_path, endpoints)
            assert ready == endpoints.keys() - {"red_5"}
            view_path = match / "view.json"
            assert stat.S_IMODE(view_path.stat().st_mode) == 0o600
            view = json.loads(view_path.read_text())
            watch = urlsplit(view["watch_url"])
            root = f"{watch.scheme}://{watch.netloc}/"
            assert watch.path == "/watch" and not watch.query and watch.fragment
            for resource in (
                "watch", "match-scene.js", "match-replay.js", "analysis", "analysis-3d.js", "analysis-heat.js",
                "arena.js", "stadium.js", "timeline.js", "vendor/three/three.module.js", "icons/eye.svg",
                "turf.png", "t2/lite.json", "t2/head.png",
            ):
                with urlopen(root + resource, timeout=3) as response:
                    assert response.status == 200 and response.read(), resource
            for resource in ("app.js", "controls.js", "gamepad.js", "obs/gamepad", "api/config"):
                with pytest.raises(HTTPError) as error:
                    urlopen(root + resource, timeout=2)
                assert error.value.code == 404
            time.sleep(.25)
            with pytest.raises(HTTPError) as error:
                urlopen(root + "api/match/state", timeout=2)
            assert error.value.code == 403
            request = Request(root + "api/match/state", headers={"Authorization": f"Bearer {watch.fragment}"})
            with urlopen(request, timeout=2) as http:
                initial = json.load(http)
            assert initial["clock_s"] == initial["sim_time_s"] == 0
            assert initial["phase"] == "initial" and len(initial["robots"]) == 10
            referee = urlsplit(view["referee_url"])
            request = Request(root + "api/match/state", headers={"Authorization": f"Bearer {referee.fragment}"})
            with urlopen(request, timeout=2) as http:
                inspection = json.load(http)["inspection"]
            assert inspection.keys() == endpoints.keys()
            assert all(row["frame"] is None and row["pilot"] is None for row in inspection.values())
            with pytest.raises(HTTPError) as error:
                urlopen(Request(root + "api/referee/action", data=b'{"action":"start"}'), timeout=2)
            assert error.value.code in (403, 404, 405)
            spectator_path = match / "spectator.json"
            assert stat.S_IMODE(spectator_path.stat().st_mode) == 0o600
            truth = json.loads(spectator_path.read_text())
            deadline = time.monotonic() + warmup
            while True:
                for row in rows:
                    write_receipt(fleet, row)
                if summary_path.exists() and json.loads(summary_path.read_text()).get("started"):
                    break
                assert process.poll() is None and time.monotonic() < deadline, log_path.read_text()
                time.sleep(.25)
            with socket.create_connection((truth["host"], truth["port"]), timeout=8) as peer:
                peer.sendall(json.dumps({"token": truth["token"]}).encode() + b"\n")
                with peer.makefile("rb") as stream:
                    snapshot = json.loads(stream.readline())
            assert snapshot["kind"] == "spectator_truth" and snapshot["seats"].keys() == endpoints.keys()
            deadline = time.monotonic() + (60 if rgbd else 25)
            while process.poll() is None and time.monotonic() < deadline:
                for row in rows:
                    write_receipt(fleet, row)
                time.sleep(.25)
            assert process.poll() == 0, log_path.read_text()
            launcher_log = (tmp_path / "launcher.log").read_text()
            assert watch.fragment not in launcher_log
            assert urlsplit(view["referee_url"]).fragment not in launcher_log
            events = [json.loads(line) for line in (match / "physical_events.jsonl").read_text().splitlines()]
            kickoff = next(item for item in events if item["kind"] == "start")
            assert kickoff["game_clock_s"] == kickoff["sim_time_s"] == 0
            summary = json.loads(summary_path.read_text())
            assert summary["schema_version"] == 2 and summary["match_mode"] == "hardware_only"
            assert summary["complete"] and summary["opening_team"] == 2
            assert summary["motor_envelope"] is True and summary["actuator_contract"] == CONTRACT
            assert summary["actuator_curve"] == "booster_train@83037fde:t2-31dof"
            assert summary["rgbd_hz"] == (0.3 if rgbd else None)
            finish = next(item for item in events if item["kind"] == "finish")
            assert kickoff["wall_start_utc"] == summary["wall_start_utc"]
            assert finish["wall_end_utc"] == summary["wall_end_utc"]
            assert datetime.fromisoformat(kickoff["wall_start_utc"]) < datetime.fromisoformat(finish["wall_end_utc"])
            assert summary["ros_clock_end_ns"] - summary["ros_clock_start_ns"] == (
                summary["physical_end_ns"] - summary["physical_start_ns"]
            )
            assert not (match / "spectator.json").exists() and not (match / "view.json").exists()
            assert all(seat["commands_during_play"] > 0 and seat["applied_command_steps"] > 0
                       and not seat["legacy_skill_gateway"] and (seat["rgbd_count"] > 0) is rgbd
                       and seat["stale_command_count"] == seat["hardware_diagnostics"]["stale_command_count"]
                       for seat in summary["seats"].values())
            if rgbd:
                assert all(seat["observation_count"] >= 10 * seat["rgbd_count"]
                           for seat in summary["seats"].values())
            if referee_balance:
                assert summary["referee_balance"] is True
                assert all(seat["ready_at_kickoff"] is True for seat in kickoff["seats"].values())
                kickoff_health = [row for row in events if row["kind"] == "health" and row["game_clock_s"] < 5]
                assert any(all(
                    seat["referee_balance_applied_steps"] > 0
                    and seat["applied_command_steps"] == 0
                    and seat["hardware_diagnostics"]["restricted"] is True
                    for name, seat in row["seats"].items() if name.startswith("blue_")
                ) for row in kickoff_health)
                assert all(
                    seat["enabled_steps"] + seat["restricted_steps"] == summary["frames"]
                    and seat["referee_hold_steps"] + seat["referee_balance_applied_steps"] == seat["restricted_steps"]
                    for seat in summary["seats"].values()
                )
            else:
                assert "referee_balance" not in summary
                assert all("referee_balance_applied_steps" not in seat for seat in summary["seats"].values())
            for name, controller in controllers.items():
                pose, packet = controller.result(timeout=3)
                world = initial["robots"][name]
                expected = [world["x"], world["y"], world["yaw"]]
                if name.startswith("red_"):
                    expected = [-expected[0], -expected[1], (expected[2] % math.tau) - math.pi]
                assert pose == pytest.approx(expected, abs=0.0001)
                assert len(packet) == 198 and packet.startswith(b"RGme\x13")
            with gzip.open(match / "analysis.json.gz", "rt") as stream:
                frame = json.load(stream)["frames"][0]
            assert frame["players"].keys() == endpoints.keys()
            assert all(player["skill"] is None for player in frame["players"].values())
            bundle = load_bundle(match)
            assert len(bundle.frames) == summary["frames"]
            assert {seat["seat"] for seat in bundle.manifest["seats"]} == endpoints.keys()
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)
