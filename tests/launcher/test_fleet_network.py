"""Unit validation plus an opt-in Docker UDP and TCP acceptance test."""

import json
from ipaddress import IPv4Network
import os
from pathlib import Path
import sys
import socket
import subprocess
import time
import uuid

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "launcher"))
import fleet_network as network


@pytest.mark.parametrize("config", [
    False, [], {"unknown": {}}, {"gc": None}, {"team": {"loss": 5}},
    {"team": {"delay_ms": -1}}, {"gc": {"jitter_ms": float("nan")}},
    {"return": {"loss_pct": True}}, {"return": {"loss_pct": 101}},
])
def test_invalid_conditions(config):
    with pytest.raises(ValueError, match="network"):
        network.validate_network(config)


def test_empty_conditions_do_not_require_docker(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("empty conditions require no Docker operations")

    monkeypatch.setattr(network, "docker", unexpected)
    zero = {"gc": {"delay_ms": 0}, "team": {}}
    network.prepare_network(zero)
    network.apply_network(zero, seats=[], run_id="")
    assert network.validate_network({"gc": {"delay_ms": 12.5, "loss_pct": 0}, "team": {}}) == {
        "gc": {"delay_ms": 12.5},
    }


def test_cancelled_network_preparation_does_not_start_docker(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("cancelled preparation cannot start Docker")

    monkeypatch.setattr(subprocess, "Popen", unexpected)
    with pytest.raises(InterruptedError, match="cancelled"):
        network.prepare_network({"gc": {"delay_ms": 100}}, cancelled=lambda: True)


def test_foreign_containers_are_rejected_before_setup(monkeypatch):
    def inspect(*args, **kwargs):
        assert args == ("container", "inspect", "own-seat", "unrelated")
        data = [
            {"Name": "/own-seat", "Id": "1" * 64, "Config": {"Labels": {network.MATCH_LABEL: "a" * 32}},
             "NetworkSettings": {"Networks": {"team": {"IPAddress": "172.20.0.2"}}},
             "State": {"Running": True}},
            {"Name": "/unrelated", "Config": {"Labels": {network.MATCH_LABEL: "b" * 32}},
             "State": {"Running": True}},
        ]
        return subprocess.CompletedProcess(args, 0, json.dumps(data), "")

    monkeypatch.setattr(network, "docker", inspect)
    seats = [{"container": name, "network": "team", "team_number": 7} for name in ("own-seat", "unrelated")]
    with pytest.raises(RuntimeError, match="unrelated is not a running container of match"):
        network.apply_network({"team": {"delay_ms": 10}}, seats=seats, run_id="a" * 32)


_RECEIVER = """\
import json, selectors, socket, sys, time

poll = selectors.DefaultSelector()
for text in sys.argv[1:]:
    transport, port = text.split(":")
    sock = socket.socket(type=socket.SOCK_DGRAM if transport == "udp" else socket.SOCK_STREAM)
    sock.bind(("0.0.0.0", int(port)))
    if transport == "tcp":
        sock.listen()
    poll.register(sock, selectors.EVENT_READ, text)
print("ready", flush=True)
while True:
    for key, _ in poll.select():
        sock, name = key.fileobj, key.data
        if name.startswith("tcp"):
            connection, _ = sock.accept()
            with connection:
                connection.sendall(connection.recv(1024))
        else:
            data, source = sock.recvfrom(1024)
            if data == b"host echo":
                sock.sendto(data, source)
            else:
                print(json.dumps([name, (time.monotonic_ns() - int(data)) / 1e6, source]), flush=True)
"""


_SEND = """\
import socket, sys, time

host, *ports = sys.argv[1:]
with socket.socket(type=socket.SOCK_DGRAM) as sock:
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    for _ in range(20):
        for item in ports:
            port, _, target = item.partition("@")
            sock.sendto(str(time.monotonic_ns()).encode(), (target or host, int(port)))
        time.sleep(0.004)
"""


def _docker(*args, check=True):
    return subprocess.run(["docker", *args], check=check, text=True, capture_output=True, timeout=30).stdout.strip()


@pytest.mark.skipif(os.environ.get("EFC_TEST_NETEM_DOCKER") != "1", reason="requires Linux Docker and NET_ADMIN")
def test_cancelled_running_helper_is_removed(monkeypatch):
    run_id = uuid.uuid4().hex
    seat = f"efc-netem-test-cancel-{run_id[:10]}"
    target_label, helper_label = f"{network.MATCH_LABEL}={run_id}", f"{network.MATCH_LABEL}.netem={run_id}"
    image = os.environ.get("EFC_NETEM_TEST_IMAGE", "python:3.11-slim")
    running_helpers = []

    def cancelled():
        helper = _docker("ps", "-q", "--filter", f"label={helper_label}")
        if helper and "helper started" in _docker("logs", helper):
            running_helpers.append(helper)
            return True
        return False

    # The shell ignores SIGTERM, so killing the attached Docker client
    # cannot satisfy the test unless the helper itself is force-removed.
    monkeypatch.setattr(network, "_script", lambda *args: "trap '' TERM\nprintf 'helper started\\n'\nsleep 60\n")
    try:
        _docker("run", "-d", "--name", seat, "--label", target_label, "--entrypoint", "python3", image,
                "-c", "import time; time.sleep(60)")
        with pytest.raises(InterruptedError, match="cancelled"):
            network.apply_network({"gc": {"delay_ms": 105}},
                                  seats=[{"container": seat, "network": "bridge", "team_number": 7}],
                                  run_id=run_id, cancelled=cancelled)
        assert len(running_helpers) == 1
        assert not _docker("ps", "-aq", "--filter", f"label={helper_label}")
        assert _docker("inspect", "-f", "{{.State.Running}}", seat) == "true"
    finally:
        helpers = _docker("ps", "-aq", "--filter", f"label={helper_label}").splitlines()
        _docker("rm", "-f", seat, *helpers, check=False)


@pytest.mark.skipif(os.environ.get("EFC_TEST_NETEM_DOCKER") != "1", reason="requires Linux Docker and NET_ADMIN")
def test_netem_keeps_official_udp_directions_and_hardware_tcp_separate():
    run_id = uuid.uuid4().hex
    bridge, seat, peer = (f"efc-netem-test-{kind}-{run_id[:10]}" for kind in ("bridge", "seat", "peer"))
    image = os.environ.get("EFC_NETEM_TEST_IMAGE", "python:3.11-slim")

    docker = _docker

    def wait_for_logs(name, predicate):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            lines = docker("logs", name).splitlines()
            if predicate(lines):
                return lines
            time.sleep(0.05)
        pytest.fail(f"unexpected Docker probe output from {name}: {lines}")

    try:
        docker("network", "create", bridge)
        docker("run", "-d", "--name", seat, "--network", bridge, "--label", f"{network.MATCH_LABEL}={run_id}",
               "--publish", "[::1]::3838/udp", "--entrypoint", "python3", image, "-u", "-c",
               _RECEIVER, "udp:3838", "udp:3837")
        docker("run", "-d", "--name", peer, "--network", bridge, "--entrypoint", "python3", image,
               "-u", "-c", _RECEIVER, "udp:10007", "udp:10008", "udp:3939", "tcp:10007")
        seat_ip, peer_ip = (
            docker("inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", name)
            for name in (seat, peer)
        )
        subnet = docker("network", "inspect", "-f", "{{(index .IPAM.Config 0).Subnet}}", bridge)
        broadcast = IPv4Network(subnet).broadcast_address
        for name in (seat, peer):
            wait_for_logs(name, lambda lines: bool(lines) and lines[0] == "ready")
        docker(
            "exec", seat, "python3", "-c",
            "import socket,sys,time; s=socket.socket(type=socket.SOCK_DGRAM); "
            "s.sendto(str(time.monotonic_ns()).encode(), (sys.argv[1], 3939))",
            peer_ip,
        )
        direct_return_baseline = json.loads(wait_for_logs(peer, lambda lines: len(lines) == 2)[1])
        assert direct_return_baseline[0] == "udp:3939" and direct_return_baseline[2][0] == seat_ip
        cfg = {
            "team": {"delay_ms": 130, "jitter_ms": 45},
            "gc": {"delay_ms": 105},
            "return": {"loss_pct": 100},
        }
        network.apply_network(cfg, seats=[{"container": seat, "network": bridge, "team_number": 7}],
                              run_id=run_id)
        docker("exec", peer, "python3", "-c", _SEND, seat_ip, "3838", "3837")
        docker("exec", seat, "python3", "-c", _SEND, peer_ip, f"10007@{broadcast}", "10008", "3939")
        tcp = float(docker(
            "exec", seat, "python3", "-c",
            "import socket, sys, time; start=time.monotonic(); "
            "s=socket.create_connection((sys.argv[1], 10007), 1); s.sendall(b'echo'); "
            "assert s.recv(4) == b'echo'; print((time.monotonic()-start)*1000)",
            peer_ip,
        ))
        forwarded_port = int(docker("port", seat, "3838/udp").rsplit(":", 1)[1])
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as host:
            host.settimeout(2)
            start = time.monotonic()
            host.sendto(b"host echo", ("::1", forwarded_port))
            assert host.recv(1024) == b"host echo"
            forwarded_gc = (time.monotonic() - start) * 1000

        def udp_log(name):
            by_port = {}
            lines = wait_for_logs(name, lambda rows: len(rows) >= 41)
            for channel, ms, source in map(json.loads, lines[1:]):
                by_port.setdefault(channel, []).append((ms, source))
            return by_port

        received_at_seat, received_at_peer = udp_log(seat), udp_log(peer)
        gc = received_at_seat["udp:3838"]
        team = [ms for ms, _ in received_at_peer["udp:10007"]]
        assert len(gc) == len(team) == 20
        assert all(source[0] == peer_ip and ms >= 90 for ms, source in gc)
        assert len(received_at_seat["udp:3837"]) == len(received_at_peer["udp:10008"]) == 20
        assert len(received_at_peer["udp:3939"]) == 1  # Only the pre-conditioning baseline.
        assert min(team) > 65 and max(team) - min(team) > 10
        assert forwarded_gc >= 90
        assert tcp < 75 and max(ms for ms, _ in received_at_peer["udp:10008"]) < 75
        print(json.dumps({"team_ms": team, "gc_ms": [ms for ms, _ in gc],
                          "return_delivered": 0, "tcp_ms": tcp, "forwarded_gc_ms": forwarded_gc}))
    finally:
        docker("rm", "-f", seat, peer, check=False)
        docker("network", "rm", bridge, check=False)
