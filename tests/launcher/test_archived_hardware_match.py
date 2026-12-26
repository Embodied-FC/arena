"""Exercise the documented match commands through the standalone CLI."""

from concurrent.futures import ThreadPoolExecutor
import json
import ssl
import subprocess
import sys

import pytest
import yaml

from test_hardware_launcher import LAUNCHER, await_file, simulate_controller
from seat_identity import issue
from tests.robot_fixture import MIXED_MATCH_BODIES, mixed_match_environment


@pytest.mark.parametrize(("flags", "message"), [
    (["--debug", "--replay-from", "recording"], "must be used together"),
    (["--debug", "--replay-time", "1.5"], "must be used together"),
    (["--debug", "--replay-from", "recording", "--replay-time", "nan"], "finite and nonnegative"),
    (["--replay-from", "recording", "--replay-time", "1.5"], "requires --debug"),
])
def test_replay_cli_rejects_invalid_options_before_starting_host(tmp_path, flags, message):
    config = LAUNCHER.parent / "config/match.yaml"
    run = tmp_path / "run"
    result = subprocess.run(
        [sys.executable, str(LAUNCHER / "match.py"), "run", str(config), "--out", str(run), *flags],
        cwd=tmp_path, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 2, result.stderr
    assert message in result.stderr
    assert not run.exists()


def test_standalone_match_config_runs_to_completion(tmp_path):
    defaults = yaml.safe_load((LAUNCHER.parent / "config/match.yaml").read_text())
    config = defaults | {"duration_s": 1}
    seats = [f"{side}_{player}" for side in ("blue", "red") for player in range(1, 6)]
    input_file = tmp_path / "match.yaml"
    output = tmp_path / "run"
    identities = tmp_path / "identities"
    issue(identities, seats)
    command = [sys.executable, str(LAUNCHER / "match.py"), "run", str(input_file),
               "--out", str(output), "--identity-dir", str(identities)]
    roster = dict.fromkeys(seats, MIXED_MATCH_BODIES["red_1"])
    del config["preset"]
    config.update(version=3, roster=roster)
    env = mixed_match_environment(tmp_path)
    input_file.write_text(yaml.safe_dump(config))

    match = output / "match"
    log_path = tmp_path / "launcher.log"
    with log_path.open("w") as log, ThreadPoolExecutor(max_workers=len(seats)) as pool:
        process = subprocess.Popen(command, cwd=tmp_path, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            endpoints_file = match / "hardware_endpoints.json"
            await_file(endpoints_file, process, log_path)
            endpoints = json.loads(endpoints_file.read_text())
            assert set(endpoints) == set(seats)
            controllers = {}
            for seat, row in endpoints.items():
                assert row["motor_envelope"] is False
                assert row["body_id"] == roster[seat]
                assert row["joint_names"] == ["lift", "swing"]
                assert [joint["name"] for joint in row["hardware"]["joints"]] == row["joint_names"]
                assert row["transport"] == "mtls"
                certificate = identities / "clients" / seat
                tls = ssl.create_default_context(cafile=certificate / "ca.pem")
                tls.load_cert_chain(certificate / "cert.pem", certificate / "key.pem")
                controllers[seat] = pool.submit(simulate_controller, row, tls=tls)
            assert process.wait(timeout=30) == 0, log_path.read_text()
            assert all(controller.result(timeout=3) is not None for controller in controllers.values())
            result = json.loads((match / "match_result.json").read_text())
            assert result["complete"] and result["configuration"]["roster"] == roster
            assert (output / "replay.html").stat().st_size > 0
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=20)
