"""The same match.yaml starts two different bodies in one live Arena match."""

import base64
from concurrent.futures import ThreadPoolExecutor
import gzip
import json
import os
import re
import ssl
import subprocess
import sys
from threading import Event
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import pytest

from test_analysis_assets import ASSET, MODEL, PROFILE, arrival, install, manifest
from test_hardware_launcher import LAUNCHER, await_file, simulate_controller
from seat_identity import issue
from tests.robot_fixture import MIXED_MATCH_BODIES, mixed_match_environment


def test_rgbd_preflight_checks_browser_without_starting_a_match(tmp_path):
    env = mixed_match_environment(tmp_path)
    env["EFC_RGBD_CHROME"] = str(tmp_path / "missing-chrome")
    config = tmp_path / "input.yaml"
    data = {
        "version": 3, "duration_s": 2, "field": "stadium", "referee_balance": False, "roster": MIXED_MATCH_BODIES,
    }

    def inspect(action, *options):
        return subprocess.run(
            [sys.executable, str(LAUNCHER / "match.py"), action, str(config), *options],
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=20,
        )

    config.write_text(json.dumps({**data, "sensors": {"rgbd_hz": 1}}))
    offline = inspect("describe")
    assert offline.returncode == 0, offline.stderr
    offline_description = json.loads(offline.stdout)["blue_1"]
    assert {"rgb8", "depth_f32"} <= set(offline_description["sensors"]["head_camera"]["outputs"])
    assert {name for name in offline_description["topics"] if name.startswith("/camera/")} == {
        "/camera/color", "/camera/depth", "/camera/camera_info", "/camera/metadata",
    }
    for failed in (inspect("describe", "--check-runtime"), inspect("validate")):
        assert failed.returncode == 2
        assert "RGB-D requires Chrome or Chromium" in failed.stderr
        assert "EFC_RGBD_CHROME" in failed.stderr
    config.write_text(json.dumps(data))
    geometric = inspect("describe", "--check-runtime")
    assert geometric.returncode == 0, geometric.stderr
    geometric_description = json.loads(geometric.stdout)["blue_1"]
    assert "rgb8" not in geometric_description["sensors"]["head_camera"]["outputs"]
    assert not any(name.startswith("/camera/") for name in geometric_description["topics"])
    config.write_text(json.dumps({**data, "perception": "vision", "sensors": {"rgbd_hz": 1}}))
    vision = inspect("describe")
    assert vision.returncode == 0, vision.stderr
    for seat in json.loads(vision.stdout).values():
        assert "/observation" not in seat["topics"]
        assert seat["sensors"]["head_camera"]["outputs"] == ["rgb8", "depth_f32"]


def test_two_halves_survive_robot_faults_and_archive_health(tmp_path):
    """Independent MessagePack peers: bad warmup, legal torque control, command gap, recovery."""
    env = mixed_match_environment(tmp_path)
    config = tmp_path / "match.yaml"
    config.write_text(json.dumps({
        "version": 3, "duration_s": 3, "field": "stadium", "referee_balance": True,
        "opening_team": "red", "halves": 2, "roster": MIXED_MATCH_BODIES,
    }))
    identities, out = tmp_path / "identities", tmp_path / "run"
    issue(identities, MIXED_MATCH_BODIES)
    match, log_path = out / "match", tmp_path / "launcher.log"
    command = [sys.executable, str(LAUNCHER / "match.py"), "run", str(config),
               "--out", str(out), "--identity-dir", str(identities)]
    injected = False

    def red_controller(frame, cmd):
        nonlocal injected
        n = len(frame["q"])
        if frame["warmup"]:
            if not injected:
                cmd["kp"] = [-1.] * n
                injected = True
            return True
        cmd.update(kp=[0.] * n, kd=[0.] * n, tau=[.05] * n)
        return not 400_000_000 <= frame["sim_time_ns"] < 1_900_000_000

    with log_path.open("w") as log, ThreadPoolExecutor(max_workers=2) as pool:
        process = subprocess.Popen(command, cwd=tmp_path, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            endpoints = match / "hardware_endpoints.json"
            await_file(endpoints, process, log_path)
            peers = []
            for seat, row in json.loads(endpoints.read_bytes()).items():
                certificate = identities / "clients" / seat
                tls = ssl.create_default_context(cafile=certificate / "ca.pem")
                tls.load_cert_chain(certificate / "cert.pem", certificate / "key.pem")
                peers.append(pool.submit(simulate_controller, row, tls=tls,
                                         adjust_command=red_controller if seat == "red_1" else None))
            assert process.wait(timeout=35) == 0, log_path.read_text() + (out / "host.log").read_text()
            for peer in peers:
                peer.result(timeout=3)
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=20)
    progress = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert any(row["status"] == "hold" and row["connected"] and not row["ready"]
               for step in progress for row in step["seats"] if row["robot_id"] == "red_1")
    result = json.loads((match / "match_result.json").read_bytes())
    assert result["state"] == "finished" and result["complete"]
    assert result["configuration"]["opening_team_id"] == 118 and result["configuration"]["halves"] == 2
    assert result["gc"]["phase"] == "second_half" and result["sim_time_s"] == pytest.approx(6)
    assert result["half"] == json.loads((match / "match_status.json").read_bytes())["half"] == 2
    report = json.loads((match / "match.json").read_bytes())
    red = report["robots"]["red_1"]
    assert red["invalid_commands_before_play"] == 1 and red["invalid_commands_during_play"] == 0
    assert set(red["warnings"]) == {"invalid_before_play", "long_watchdog_hold"}
    assert red["hardware_diagnostics"]["zero_gain_applied_steps"] > 0
    assert report["timing"]["active_sim_s"] == pytest.approx(6)
    assert report["timing"]["realtime_factor"] > 0 and (out / "replay.html").is_file()


@pytest.mark.skipif(os.environ.get("T2_TEST_RGBD") != "1", reason="requires Chrome or Chromium")
def test_vision_only_direct_host_streams_rgbd_without_geometry(tmp_path):
    env = mixed_match_environment(tmp_path)
    roster = {"blue_1": MIXED_MATCH_BODIES["blue_1"]}
    identities, out, log_path = tmp_path / "identities", tmp_path / "match", tmp_path / "vision.log"
    issue(identities, roster)
    command = [sys.executable, str(LAUNCHER / "hardware_match.py"), "--duration", "2", "--out", str(out),
               "--identity-dir", str(identities), "--robot-bodies", json.dumps(roster), "--perception", "vision",
               "--referee-balance", "--rgbd", "--rgbd-hz", "2", "--warmup-timeout", "25"]
    with log_path.open("w") as log, ThreadPoolExecutor(max_workers=1) as pool:
        process = subprocess.Popen(command, cwd=tmp_path, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            endpoints = out / "hardware_endpoints.json"
            await_file(endpoints, process, log_path)
            seat = json.loads(endpoints.read_bytes())["blue_1"]
            assert seat["perception"] == "vision"
            certificate = identities / "clients/blue_1"
            tls = ssl.create_default_context(cafile=certificate / "ca.pem")
            tls.load_cert_chain(certificate / "cert.pem", certificate / "key.pem")
            # Let the host seal its diagnostics first. On a renderer failure
            # the peer sees EOF before the host records the underlying error.
            peer = pool.submit(simulate_controller, seat, tls=tls)
            assert process.wait(timeout=40) == 0, log_path.read_text()
            assert peer.result(timeout=3) is None
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=20)
    report = json.loads((out / "match.json").read_bytes())
    row = report["robots"]["blue_1"]
    assert row["observation_count"] == 0 and row["rgbd_count"] > 0 and row["commands_during_play"] > 0
    assert json.loads((out / "match_result.json").read_bytes())["state"] == "finished"


def test_mixed_match_preserves_readiness_and_uses_each_physical_body(tmp_path):
    bodies, widths = MIXED_MATCH_BODIES, (1, 2)
    env = mixed_match_environment(tmp_path)
    library = tmp_path / "analysis-library"
    env["EFC_PROJECT_ANALYSIS_ASSETS"] = library.name
    install(library, "analysis", ASSET, manifest(), model=MODEL)
    install(library, "profile", PROFILE, arrival(bodies["blue_1"]))
    config = tmp_path / "input.yaml"
    config.write_text(json.dumps({
        "version": 3, "duration_s": 2, "field": "stadium", "referee_balance": True, "roster": bodies,
        "sensors": {"state_hz": 90, "observation_hz": 18},
        "analysis": {"asset": ASSET, "parameters": {"pace": 1.8}, "profiles": {"blue_1": PROFILE}},
    }))
    identities = tmp_path / "identities"
    issue(identities, bodies)
    out = tmp_path / "run"
    match = out / "match"
    log_path = tmp_path / "launcher.log"
    offline = subprocess.run(
        [sys.executable, str(LAUNCHER / "match.py"), "describe", str(config)],
        cwd=tmp_path, env=env, check=True, capture_output=True, text=True, timeout=20,
    )
    descriptions = json.loads(offline.stdout)
    command = [sys.executable, str(LAUNCHER / "match.py"), "run", str(config),
               "--out", str(out), "--identity-dir", str(identities)]
    red_command_gate, red_observation = Event(), Event()
    with log_path.open("w") as log, ThreadPoolExecutor(max_workers=2) as pool:
        process = subprocess.Popen(command, cwd=tmp_path, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            endpoints_path = match / "hardware_endpoints.json"
            view_path = match / "view.json"
            await_file(endpoints_path, process, log_path)
            await_file(view_path, process, log_path)
            endpoints = json.loads(endpoints_path.read_text())
            assert {name: row["body_id"] for name, row in endpoints.items()} == bodies
            assert descriptions == {name: row["hardware"] for name, row in endpoints.items()}
            assert {(row["team_number"], row["player"]) for row in endpoints.values()} == {(117, 1), (118, 1)}
            assert all("role" not in row for row in endpoints.values())
            assert all(row["transport"] == "mtls" and row["referee_balance"] for row in endpoints.values())
            for name, width in zip(bodies, widths, strict=True):
                row = endpoints[name]
                assert len(row["joint_names"]) == width
                assert [joint["name"] for joint in row["hardware"]["joints"]] == row["joint_names"]
                assert row["hardware"]["body_id"] == bodies[name]
                assert {topic: spec["frequency_hz"] for topic, spec in row["hardware"]["topics"].items()} == {
                    "/low_state": 90, "/low_cmd": 50, "/clock": 90, "/imu": 90, "/observation": 18,
                }
            assert endpoints["blue_1"]["motor_envelope"]
            assert not endpoints["red_1"]["motor_envelope"]
            controllers = {}
            for name, row in endpoints.items():
                certificate = identities / "clients" / name
                context = ssl.create_default_context(cafile=certificate / "ca.pem")
                context.load_cert_chain(certificate / "cert.pem", certificate / "key.pem")
                gates = {"command_gate": red_command_gate, "observation_seen": red_observation} if name == "red_1" else {}
                controllers[name] = pool.submit(simulate_controller, row, tls=context, **gates)
            assert red_observation.wait(5), log_path.read_text()
            status_path = match / "match_status.json"
            deadline = time.monotonic() + 5
            while True:
                snapshot = json.loads(status_path.read_bytes()) if status_path.exists() else None
                if (snapshot and snapshot["blockers"] == ["waiting_for_robot:red_1"]
                        and all(row["connected"] for row in snapshot["robots"])):
                    break
                assert process.poll() is None and time.monotonic() < deadline, (snapshot, log_path.read_text())
                time.sleep(.05)
            assert snapshot["state"] == "preparing" and snapshot["sim_time_s"] == 0
            assert snapshot["gc"]["clock_s"] == 0

            links = json.loads(view_path.read_text())
            watch = urlsplit(links["watch_url"])
            root = f"{watch.scheme}://{watch.netloc}/"
            headers = {"Authorization": f"Bearer {watch.fragment}"}
            with urlopen(Request(root + "api/match/state", headers=headers), timeout=4) as stream:
                state = json.load(stream)
            assert state["analysis_asset"] == ASSET and "analysis_plugin" not in state
            plugin_url = root + "api/match/analysis-plugin"
            with pytest.raises(HTTPError) as denied:
                urlopen(plugin_url, timeout=4)
            assert denied.value.code == 403
            expected_plugin = {
                "manifest": manifest(), "source": MODEL.decode(), "parameters": {"pace": 1.8},
                "profiles": {"blue_1": arrival(bodies["blue_1"])},
            }
            for token in (watch.fragment, urlsplit(links["referee_url"]).fragment):
                with urlopen(Request(plugin_url, headers={"Authorization": f"Bearer {token}"}), timeout=4) as stream:
                    assert json.load(stream) == expected_plugin
            assert {name: row["body_id"] for name, row in state["robots"].items()} == bodies
            rigs = state["game"]["rigs"]
            assert len(set(rigs.values())) == 2
            for rig in rigs.values():
                with urlopen(Request(root + f"rigs/{rig}/lite.json", headers=headers), timeout=4) as stream:
                    assert json.loads(gzip.decompress(stream.read()))

            red_command_gate.set()
            assert process.wait(timeout=30) == 0, log_path.read_text()
            assert all(controller.result(timeout=3) is not None for controller in controllers.values())
            result = json.loads((match / "match_result.json").read_text())
            assert result["complete"] and result["configuration"]["roster"] == bodies
            final = json.loads(status_path.read_bytes())
            assert final["state"] == "finished" and final["revision"] > snapshot["revision"]
            assert final["pending"] is None and final["blockers"] == []
            for field in ("match_id", "attempt_id", "gc", "teams", "sim_time_s"):
                assert final[field] == result[field]
            events = [json.loads(line) for line in (match / "physical_events.jsonl").read_text().splitlines()]
            starts = [event for event in events if event["kind"] == "start"]
            assert len(starts) == 1 and all(row["ready_at_kickoff"] for row in starts[0]["robots"].values())
            summary = json.loads((match / "match.json").read_text())
            assert {(row["team_id"], row["player_id"]) for row in summary["robots"].values()} == {(117, 1), (118, 1)}
            assert all("role" not in row for row in summary["robots"].values())
            assert all(row["applied_command_steps"] + row["referee_balance_applied_steps"] > 0
                       for row in summary["robots"].values())
            with gzip.open(match / "analysis.json.gz", "rt") as stream:
                replay = json.load(stream)
            assert replay["scene"]["rigs"] == rigs
            assert replay["analysis_plugin"] == expected_plugin
            assert all("analysis_plugin" not in frame for frame in replay["frames"])
            html = (out / "replay.html").read_text()
            packed = re.search(r'id="offline-archive" data-stride="(\d+)">([A-Za-z0-9+/=]+)</script>', html)
            assert packed is not None
            payload = gzip.decompress(base64.b64decode(packed[2], validate=True))
            if int(packed[1]):
                payload = payload[4:4 + int.from_bytes(payload[:4], "little")]
            assert json.loads(payload)["analysis_plugin"] == expected_plugin
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=20)
