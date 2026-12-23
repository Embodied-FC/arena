"""Human console tests: page, config and the WebSocket session behind it."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

import pytest
from websockets.sync.client import connect

os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

from robocup_core.contracts import BackendKind, MatchPhase, PublicMatchState
from workbench.console import PilotWebConsole
from robocup_core.robot.authority import SingleSourceAuthority
from robocup_core.robot.executor import SkillExecutor
from robocup_core.robot.gates import AllowAllGate
from robocup_core.robot.gateway import RobotGateway
from robocup_core.robot.sensors.providers import ScriptedSensorProvider
from robocup_core.robot.skill_registry import default_skill_registry
from robocup_core.testing import FakePlant
from robocup_core.tests.test_pilot_ws import recv_frame, send_command, send_frame


@pytest.fixture(scope="module")
def seat_packs(t2_asset):
    return default_skill_registry().build(t2_asset, backend=BackendKind.MUJOCO, device="cpu")


@pytest.fixture
def console(t2_asset, capability_factory, seat_packs):
    for pack in seat_packs.values():
        pack.reset()
    capabilities = capability_factory()
    plant = FakePlant(t2_asset.profile, robot_id="blue_1")
    gateway = RobotGateway(
        plant=plant,
        sensors=ScriptedSensorProvider(match=PublicMatchState(phase=MatchPhase.PLAY, can_act=True)),
        capabilities=capabilities,
        authority=SingleSourceAuthority(capabilities, lease_timeout_s=30.0),
        executor=SkillExecutor(capabilities=capabilities, packs=seat_packs, gate=AllowAllGate()),
    )
    web = PilotWebConsole(
        {"blue_1": gateway},
        push_hz=50.0,
        field={"half_length": 1.5, "half_width": 1.2, "goal_width": 1.2},
        teams={"blue_1": 1},
    )
    url = web.start()
    try:
        yield web, url, gateway, plant
    finally:
        web.stop()


def test_console_page_is_served(console):
    _web, url, _gateway, _plant = console
    with urllib.request.urlopen(url, timeout=3.0) as response:
        body = response.read().decode("utf-8")
    assert response.status == 200
    assert "EFC Arena · 机器人足球" in body
    assert "进入比赛" in body
    assert 'id="match-player" hidden' in body
    assert 'id="gamepad-status"' in body
    assert "<canvas" in body
    with urllib.request.urlopen(url + "app.js", timeout=3.0) as response:
        assert b"new WebSocket" in response.read()
    with urllib.request.urlopen(url + "gamepad.js", timeout=3.0) as response:
        assert response.headers.get_content_type() == "text/javascript"
        assert b"export class GamepadInput" in response.read()
    with urllib.request.urlopen(url + "menu-arena.webp", timeout=3.0) as response:
        assert response.headers.get_content_type() == "image/webp"
        assert response.read(12)[8:] == b"WEBP"


def test_console_config_lists_seats_and_ws_url(console):
    web, url, _gateway, _plant = console
    with urllib.request.urlopen(url + "api/config", timeout=3.0) as response:
        payload = json.loads(response.read().decode("utf-8"))
    assert payload["ws_url"] == web.ws_url
    assert payload["ws_url"].startswith("ws://")
    assert payload["seats"][0]["seat"] == "blue_1"
    assert "walk" in payload["seats"][0]["skills"]
    assert payload["field"] == {"half_length": 1.5, "half_width": 1.2, "goal_width": 1.2}
    assert payload["teams"] == {"blue_1": 1}


def test_obs_gamepad_stream_preserves_analog_travel_and_expires(console):
    web, url, _gateway, _plant = console
    endpoint = url + "api/obs/gamepad"
    with urllib.request.urlopen(url + "obs/gamepad", timeout=3.0) as response:
        assert b'id="lt-value"' in response.read()

    def publish(pad, origin):
        request = urllib.request.Request(
            endpoint, data=json.dumps(pad).encode(),
            headers={"Content-Type": "application/json", "Origin": origin},
        )
        with urllib.request.urlopen(request, timeout=3.0) as response:
            assert response.status == 200

    pad = {
        "axes": [0.25, -0.5, 0, 0],
        "buttons": [{"pressed": False, "value": 0}] * 6
        + [{"pressed": False, "value": 0.27}, {"pressed": True, "value": 0.74}],
    }
    with pytest.raises(urllib.error.HTTPError) as denied:
        publish(pad, "https://example.org")
    assert denied.value.code == 403
    with urllib.request.urlopen(endpoint, timeout=3.0) as stream:
        assert stream.headers.get_content_type() == "text/event-stream"

        def read_frame():
            line = stream.readline()
            assert line.startswith(b"data: ")
            assert stream.readline() == b"\n"
            return json.loads(line[6:])

        assert read_frame() is None
        publish(pad, url.rstrip("/"))
        assert read_frame() == pad
        assert read_frame() is None
        web.stop()
        assert stream.read() == b""


def test_console_ws_drives_the_seat(console):
    web, _url, gateway, plant = console
    with connect(web.ws_url, open_timeout=2) as socket:
        send_frame(socket, type="claim", seat="blue_1", pilot_id="human:web", kind="human")
        recv_frame(socket, "hello")
        send_command(socket, "hold", 1)
        assert recv_frame(socket, "result")["data"]["accepted"]
        plant.advance(0.02)
        gateway.tick()
        assert gateway.active_skill == "hold"
        assert recv_frame(socket, "observation")["data"]["seat"] == "blue_1"


def test_console_unknown_route_is_404(console):
    _web, url, _gateway, _plant = console
    with pytest.raises(urllib.error.HTTPError) as missing:
        urllib.request.urlopen(url + "nope", timeout=3.0)
    assert missing.value.code == 404


def test_console_script_runs_headless(tmp_path):
    """The playable console script is a deliverable; keep it runnable."""

    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "KMP_DUPLICATE_LIB_OK": "TRUE"}
    result = subprocess.run(
        [
            sys.executable,
            str(root / "scripts" / "pilot_console.py"),
            "--exit-after",
            "1",
            "--ai",
            "none",
            "--record",
            str(tmp_path / "bundle"),
        ],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=180,
        env=env,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert "console ok" in result.stdout
    assert (tmp_path / "bundle" / "manifest.json").is_file()


def test_console_script_leaves_the_seat_claimable(tmp_path):
    """Regression: the scripted fallback must not block a human's plain claim."""

    import re
    import subprocess
    import sys
    import threading
    import time
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "KMP_DUPLICATE_LIB_OK": "TRUE"}
    process = subprocess.Popen(
        [
            sys.executable,
            "-u",
            str(root / "scripts" / "pilot_console.py"),
            "--exit-after",
            "8",
            "--record",
            str(tmp_path / "bundle"),
        ],
        cwd=str(root),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    lines: list[str] = []
    threading.Thread(
        target=lambda: [lines.append(line) for line in process.stdout], daemon=True
    ).start()
    url = None
    deadline = time.time() + 60.0
    while time.time() < deadline and process.poll() is None and url is None:
        for line in list(lines):
            match = re.search(r"(http://127\.0\.0\.1:\d+/)", line)
            if match:
                url = match.group(1)
                break
        time.sleep(0.05)
    try:
        assert url is not None, "console never printed its URL"
        with urllib.request.urlopen(url + "api/config", timeout=5.0) as response:
            config = json.loads(response.read().decode("utf-8"))
        with connect(config["ws_url"], open_timeout=2) as socket:
            send_frame(socket, type="claim", seat="blue_1", pilot_id="human:test", kind="human")
            assert recv_frame(socket, "hello")["seat"] == "blue_1"
            send_command(socket, "walk", 1)
            assert recv_frame(socket, "result")["data"]["accepted"]
    finally:
        process.wait(timeout=60.0)
    assert process.returncode == 0
