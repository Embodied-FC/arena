"""Exercise the desktop launcher's HTTP and session contracts without using GC ports."""

from http.server import ThreadingHTTPServer
from io import BytesIO
from threading import Thread
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from zipfile import ZipFile
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import pytest
import yaml

from launcher.desktop import LauncherHandler

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "launcher"))
import desktop_composer as desktop

COMMAND = [sys.executable, str(ROOT / "launcher/arena-server")]
PLAN = {
    "version": 2, "name": "混合机体训练赛", "duration_s": 30, "field": "stadium", "referee_balance": False,
    "opening_team": "red", "halves": 2, "perception": "vision", "sensors": {"rgbd_hz": 2.5},
    "controllers": {"blue": {"type": "image", "image": "robot:blue"}, "red": {"type": "image", "image": "robot:red"}},
    "robots": [{"id": "blue_1", "controller": "blue", "body": "unitree-g1/1.0.0"},
               {"id": "red_1", "controller": "red", "body": "booster-t1/1.0.0"}],
}


@pytest.fixture
def install(tmp_path):
    env = {**os.environ, "ROBOCUP_RUN_DIR": str(tmp_path / "run"), "EFC_ARENA_PORT": "0"}
    try:
        yield env
    finally:
        subprocess.run([*COMMAND, "stop", "--name", "launcher"], env=env, cwd=ROOT,
                       capture_output=True, timeout=15, check=True)


def test_desktop_menu_reopens_and_round_trips_files(install):
    def launch(**values):
        return subprocess.run(
            [*COMMAND, "launcher", "--no-browser"], env={**install, **values}, cwd=ROOT,
            capture_output=True, text=True, timeout=35,
        )

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        failed = launch(EFC_ARENA_PORT=str(busy.getsockname()[1]))
    assert failed.returncode and "server.log" in failed.stderr

    first = launch()
    assert first.returncode == 0, first.stderr
    endpoint = urlsplit(first.stdout.strip())
    assert endpoint.scheme == "http" and endpoint.hostname == "127.0.0.1"
    assert len(endpoint.fragment) == 43
    url = f"{endpoint.scheme}://{endpoint.netloc}/"
    with urlopen(url, timeout=5) as response:
        html = response.read().decode()
        assert 'src="/composer.js"' in html and 'src="/launcher.js"' in html
        assert 'id="opening-team"' in html and 'id="perception"' in html
        assert 'unsafe-inline' not in response.headers['Content-Security-Policy']

    def api(action, data=None):
        request = Request(url + f"api/launcher/{action}", data=None if data is None else json.dumps(data).encode(), headers={
            "Origin": url.rstrip("/"), "Content-Type": "application/json", "X-Arena-Launcher": endpoint.fragment,
        })
        with urlopen(request, timeout=5) as response:
            return json.load(response)

    assert api("state") == {"state": "idle"}
    exported = api("file", {"plan": PLAN})["text"]
    assert json.loads(exported) == PLAN
    assert api("import", {"filename": "training.efcmatch", "text": exported}) == {"mode": "docker", "plan": PLAN}
    host_yaml = api("yaml", {"plan": PLAN})["text"]
    config = yaml.safe_load(host_yaml)
    assert config["version"] == 3 and config["opening_team"] == "red" and config["halves"] == 2
    assert config["perception"] == "vision" and config["sensors"] == {"rgbd_hz": 2.5}
    assert config["roster"] == dict((row["id"], row["body"]) for row in PLAN["robots"])
    assert "controllers" not in config
    yaml_import = api("import", {"filename": "training.yaml", "text": host_yaml})
    assert yaml_import["mode"] == "external" and all(not row["controller"] for row in yaml_import["plan"]["robots"])
    legacy_yaml = (ROOT / "config/match.yaml").read_text()
    legacy_import = api("import", {"filename": "legacy.yaml", "text": legacy_yaml})
    assert len(legacy_import["plan"]["robots"]) == 10 and "TLS" in legacy_import["notice"]
    assert launch().stdout.strip() == first.stdout.strip()


@pytest.mark.skipif(os.name != "nt", reason="Windows instance records include a creation time")
def test_windows_instance_stamp_does_not_stop_an_unrelated_process(install):
    from launcher._windows_process import process_stamp

    stopped = subprocess.run([*COMMAND, "stop", "--name", "launcher"], env=install, check=True)
    assert stopped.returncode == 0
    run = Path(install["ROBOCUP_RUN_DIR"]) / "servers" / "launcher"
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        stamp = process_stamp(other.pid)
        assert stamp
        (run / "server.pid").write_text(f"{other.pid} {stamp - 1}\n", encoding="ascii")
        (run / "instance").write_text("1" * 32, encoding="ascii")
        state = subprocess.run([*COMMAND, "status", "--name", "launcher"], env=install, capture_output=True,
                               text=True, timeout=10)
        assert state.returncode == 3 and "not running" in state.stdout
        subprocess.run([*COMMAND, "stop", "--name", "launcher"], env=install, timeout=10, check=True)
        assert other.poll() is None
        assert not list(run.glob("stop-*"))
    finally:
        other.kill()
        other.wait()


def test_launcher_api_checks_origin_and_launch_capability():
    with ThreadingHTTPServer(("127.0.0.1", 0), LauncherHandler) as server:
        server.token = b"a-valid-token"
        server.composer = composer = Mock()
        composer.snapshot.return_value = {"state": "idle"}
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request(path, body=None, **headers):
            client = http.client.HTTPConnection(*server.server_address, timeout=3)
            try:
                client.request("GET" if body is None else "POST", "/api/launcher/" + path, body, headers)
                return client.getresponse().status
            finally:
                client.close()

        try:
            headers = {"Origin": f"http://127.0.0.1:{server.server_port}", "Content-Type": "application/json",
                       "X-Arena-Launcher": "a-valid-token"}
            assert request("state") == 403
            assert request("state", **headers) == 200
            assert request("stop", "{}") == 403
            for key in ("Origin", "Host", "X-Arena-Launcher", "Sec-Fetch-Site"):
                assert request("stop", "{}", **{**headers, key: "invalid"}) == 403
            assert request("credentials", '{"seat":"blue_1"}', **{**headers, "X-Arena-Launcher": "invalid"}) == 403
            composer.seat_bundle.assert_not_called()
            assert request("stop", '{"extra":1}', **headers) == 400
            composer.stop.assert_not_called()
            assert request("start", json.dumps({"plan": PLAN, "mode": "docker"}), **headers) == 202
            composer.start.assert_called_once_with(PLAN, "docker")
            assert request("stop", "{}", **headers) == 202
            composer.stop.assert_called_once()
        finally:
            server.shutdown()
            thread.join()


def test_external_credentials_are_scoped_to_the_live_seat(tmp_path, monkeypatch):
    roster = {row["id"]: row["body"] for row in PLAN["robots"]}
    output = tmp_path / "run"
    (output / "match").mkdir(parents=True)
    rows = {name: {"host": "127.0.0.1", "port": 20100 + index, "transport": "mtls", "team": index + 1,
                   "team_number": 117 + index, "player": 1, "body_id": body, "joint_names": [f"joint_{index}"],
                   "hardware": {"robot_id": name, "body_id": body, "joints": [{"name": f"joint_{index}"}]}}
            for index, (name, body) in enumerate(roster.items())}
    (output / "match" / "hardware_endpoints.json").write_text(json.dumps(rows))
    current = {"state": "starting", "run_dir": str(output), "gc_targets": ["127.0.0.1"],
               "endpoints": {name: {**{field: row[field] for field in ("host", "port", "transport")}, "gc_port": 3838}
                             for name, row in rows.items()}}
    runner = Mock()
    runner.snapshot.side_effect = lambda: current.copy()
    runner.stop.side_effect = lambda: current.update(state="idle")
    factory = Mock(return_value=runner)
    monkeypatch.setattr(desktop, "MatchRunner", factory)
    monkeypatch.setattr(desktop, "resolve_robot_bodies", Mock())
    monkeypatch.setattr(desktop, "check_match_runtime", Mock())
    launcher = desktop.DesktopComposer(tmp_path)
    try:
        launcher.start(PLAN, "external")
        config = runner.start.call_args.args[0]
        assert config["roster"] == roster and config["duration_s"] == 30
        assert not runner.start.call_args.kwargs
        identity = factory.call_args.kwargs["identity_dir"]
        from efc_arena.private_paths import require_private

        require_private(identity, directory=True)
        assert launcher.snapshot()["endpoints"] == current["endpoints"]
        blue = launcher.seat_bundle("blue_1")
        with ZipFile(BytesIO(blue)) as bundle:
            assert set(bundle.namelist()) == {"ca.pem", "cert.pem", "key.pem", "endpoint.json"}
            assert bundle.read("cert.pem") == (identity / "clients/blue_1/cert.pem").read_bytes()
            assert bundle.read("cert.pem") != (identity / "clients/red_1/cert.pem").read_bytes()
            assert json.loads(bundle.read("endpoint.json")) == {
                **rows["blue_1"], "robot_id": "blue_1", "server_name": "arena.local", "pitch": PLAN["field"],
                "team_size": 1, "gc_port": 3838, "gc_bind": "0.0.0.0", "gc_targets": ["127.0.0.1"],
            }
        with pytest.raises(ValueError):
            launcher.seat_bundle("../server")
        launcher.stop()
        assert launcher.snapshot()["state"] == "stopped"
        with pytest.raises(ValueError):
            launcher.seat_bundle("blue_1")
        deadline = time.monotonic() + 3
        while identity.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        assert not identity.exists()
    finally:
        launcher.close()


def test_docker_health_distinguishes_missing_stopped_and_remote(monkeypatch):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setattr(desktop.shutil, "which", lambda name: None)
    assert desktop.docker_health()["state"] == "missing"
    monkeypatch.setattr(desktop.shutil, "which", lambda name: "/usr/bin/docker")
    local = "npipe:////./pipe/dockerDesktopLinuxEngine" if sys.platform == "win32" else "unix:///var/run/docker.sock"
    results = [(0, local.encode()), (1, b"")]
    monkeypatch.setattr(desktop.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, *results.pop(0), stderr=b""))
    assert desktop.docker_health()["state"] == "offline"
    monkeypatch.setenv("DOCKER_HOST", "ssh://another-host")
    assert desktop.docker_health()["state"] == "remote"
    monkeypatch.setenv("DOCKER_HOST", local)
    results.append((0, b"windows"))
    assert desktop.docker_health()["state"] == "unsupported"
    results.append((0, b"linux"))
    assert desktop.docker_health()["state"] == "ready"
