"""Entry-point smoke tests for the workbench and native match host."""

from __future__ import annotations

import json
import os
import runpy
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

SHELL = ["bash", "-n"]
MATCH_ENTRY = str(REPO_ROOT / "scripts" / "start_match.sh")


@pytest.fixture(scope="module")
def parse_args():
    pytest.importorskip("torch", reason="the workbench runs released policies")
    return runpy.run_path(str(REPO_ROOT / "scripts" / "pilot_console.py"))["parse_args"]


def test_shell_entries_parse():
    for name in ("start_core.sh", "play.sh", "start_match.sh"):
        result = subprocess.run(
            SHELL + [str(REPO_ROOT / "scripts" / name)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, f"{name}: {result.stderr}"


@pytest.mark.parametrize(
    "name,seats,ai,wait", [("play", 2, "red", True), ("match", 5, "none", False)]
)
def test_match_preset(parse_args, name, seats, ai, wait):
    preset = str(REPO_ROOT / "config" / f"{name}.yaml")
    args = parse_args(["--config", preset])
    assert (args.seats, args.ai, args.wait_for_pilot) == (seats, ai, wait)
    assert args.enable_3d and args.pitch == "stadium"


def test_explicit_options_override_preset(parse_args):
    args = parse_args([
        "--seats", "1", "--no-3d", "--no-wait-for-pilot",
        "--config", str(REPO_ROOT / "config" / "play.yaml"), "--ai", "all",
    ])
    assert (args.seats, args.ai, args.enable_3d, args.wait_for_pilot) == (1, "all", False, False)


def test_quick_game_preset(parse_args):
    args = parse_args(["--config", str(REPO_ROOT / "config" / "quick-game.yaml")])
    assert args.quick_game and args.enable_3d and not args.wait_for_pilot
    assert (args.robot, args.seats, args.pitch, args.renderer, args.duration) == ("t2", 2, "stadium", "three", 180)
    assert not parse_args(["--config", str(REPO_ROOT / "config" / "play.yaml")]).quick_game


def test_external_policies_are_selected_explicitly(parse_args, tmp_path):
    preset = tmp_path / "user_preset.yaml"
    preset.write_text("blue_policy: my_app:make_pilot\nseats: 5\npitch: stadium\nkickoff_formation: true\n")
    args = parse_args(["--config", str(preset), "--blue-policy", "", "--red-policy", "another:factory",
                       "--no-team-radio", "--record-analysis"])
    assert not args.blue_policy and args.red_policy == "another:factory"
    assert not args.team_radio and args.record_analysis and args.kickoff_formation
    with pytest.raises(SystemExit):
        parse_args(["--config", str(preset), "--seats", "2"])


def test_full_pitch_options(parse_args):
    args = parse_args(["--config", str(REPO_ROOT / "config" / "fifa.yaml")])
    assert (args.seats, args.pitch, args.ai, args.renderer) == (11, "fifa", "none", "three")
    assert args.enable_3d and args.duration == 300
    with pytest.raises(SystemExit):
        parse_args(["--seats", "11", "--pitch", "fifa", "--ai", "team"])


def test_renderer_and_match_duration(parse_args, tmp_path):
    preset = tmp_path / "match.yaml"
    preset.write_text("renderer: three\nduration: 65\n", encoding="utf-8")
    args = parse_args(["--config", str(preset), "--renderer", "filament"])
    assert (args.renderer, args.duration) == ("filament", 65)
    with pytest.raises(SystemExit):
        parse_args(["--duration", "0"])


def test_invalid_preset_fails_before_boot(parse_args, tmp_path, capsys):
    preset = tmp_path / "match.yaml"
    preset.write_text("enable_3d: 'false'\n", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        parse_args(["--config", str(preset)])
    assert exc.value.code == 2
    assert "enable_3d: expected bool" in capsys.readouterr().err


def test_start_core_entry_runs_headless(tmp_path):
    pytest.importorskip("torch", reason="the workbench runs released policies")
    env = {**os.environ, "KMP_DUPLICATE_LIB_OK": "TRUE"}
    result = subprocess.run(
        [
            str(REPO_ROOT / "scripts" / "start_core.sh"),
            "--exit-after",
            "1",
            "--no-record",
            "--no-spectator",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=240,
        env=env,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert "console ok" in result.stdout


@pytest.fixture
def match_cli(tmp_path):
    runtime = tmp_path / "match runtime"
    env = {**os.environ, "ROBOCUP_RUN_DIR": str(runtime), "ROBOCUP_MATCH_PYTHON": sys.executable,
           "KMP_DUPLICATE_LIB_OK": "TRUE", "CORE_BRIDGES": "", "CORE_SEATS_PER_TEAM": ""}

    def invoke(*args, env=env):
        return subprocess.run([MATCH_ENTRY, *map(str, args)], cwd=tmp_path, env=env,
                              capture_output=True, text=True, timeout=30)

    return invoke, runtime


def test_start_match_rejects_software_workbench_arguments(match_cli):
    invoke, runtime = match_cli
    for option in ("--seats=1", "--no-3d", "--ou=unmanaged"):
        result = invoke(option)
        assert result.returncode == 2
        assert "unsupported native match option" in result.stderr
    assert not runtime.exists()


def test_start_match_rejects_rgbd_rate_below_fleet_freshness_limit(match_cli):
    invoke, _ = match_cli
    result = invoke("--rgbd", "--rgbd-hz", "0.2")
    assert result.returncode == 2
    assert "--rgbd-hz must be finite and at least 0.25" in result.stderr


def test_start_match_launches_isolated_hosts_and_stops_only_the_selected_run(match_cli):
    invoke, runtime = match_cli
    runs = []
    endpoints = []
    legacy = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        legacy_pid = runtime / "pids" / "core_workbench.pid"
        legacy_pid.parent.mkdir(parents=True)
        legacy_pid.write_text(f"{legacy.pid}\n")
        stale = runtime / "native-match" / "match.stale"
        stale.mkdir(parents=True)
        (stale / "match.pid").write_text(f"{legacy.pid}\n")

        for truth_rgbd in (False, True):
            flags = ("--truth", "--rgbd") if truth_rgbd else ("--rgbd-hz=0.2",)
            result = invoke("--background", "--warmup-timeout", "90", *flags)
            path = next(line.removeprefix("Native match run: ") for line in result.stdout.splitlines()
                        if line.startswith("Native match run: "))
            run = Path(path)
            runs.append(run)
            assert result.returncode == 0, result.stderr
            assert run.parent == runtime / "native-match"
            assert str(run / "fleet") in result.stdout
            match = run / "match"
            deadline = time.monotonic() + 20
            while (not (match / "view.json").exists()
                   or (truth_rgbd and not (match / "spectator.json").exists())):
                assert time.monotonic() < deadline, (run / "host.log").read_text()
                time.sleep(0.05)
            assert str(match / "hardware_endpoints.json") in result.stdout
            info = json.loads((match / "hardware_endpoints.json").read_text())
            assert set(info) == {f"{team}_{n}" for team in ("blue", "red") for n in range(1, 6)}
            assert all(row["referee_balance"] and row["motor_envelope"]
                       and row["rgbd"] is truth_rgbd for row in info.values())
            summary = json.loads((match / "match.json").read_text())
            assert summary["fleet_run_dir"] == str(run / "fleet")
            assert summary["observation_hz"] == 15
            assert summary["rgbd_hz"] == (0.3 if truth_rgbd else None)
            assert (match / "spectator.json").exists() is truth_rgbd
            endpoints.append(info["blue_1"])

        assert runs[0] != runs[1]
        assert invoke("stop").returncode == 2
        result = invoke("stop", runs[0])
        assert result.returncode == 0, result.stderr
        assert not (runs[0] / "match" / "view.json").exists()
        with socket.create_connection((endpoints[1]["host"], endpoints[1]["port"]), timeout=2):
            pass
        result = invoke("stop")
        assert result.returncode == 0, result.stderr
        assert f"Stopped native match: {runs[1]}" in result.stdout
        assert not (runs[1] / "match" / "view.json").exists()
        assert legacy.poll() is None
        assert legacy_pid.read_text() == f"{legacy.pid}\n"
    finally:
        for run in runs:
            invoke("stop", run)
        legacy.terminate()
        legacy.wait(timeout=5)
