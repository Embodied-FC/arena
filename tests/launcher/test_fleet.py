from hashlib import sha256
from ipaddress import IPv4Interface
import json
import os
from pathlib import Path
import sys
from subprocess import CompletedProcess, DEVNULL, PIPE, Popen
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "launcher"))
import fleet as adapter
from match_roster import LEGACY_BODY_ID


ROBOT_IDS = tuple(f"{side}_{number}" for side in ("blue", "red") for number in range(1, 6))
ROBOT_IMAGE = "sha256:" + "1" * 64
RESERVE_IMAGE = "sha256:" + "2" * 64
DRIVER = {"package": "vendor_sim", "executable": "driver", "sha256": "a" * 64}
DRIVER_DECLARATION = f"EFC_ROS_BODY_DRIVER=vendor_sim:driver:{'a' * 64}"


def _fleet(path, images, conditions=None, *, pitch="beijing2026", bodies=None, remote=None, assignments=None):
    plan = {"schema": 1, "robots": images, "network": conditions or {}}
    if remote is not None:
        plan["remote"] = remote
    return adapter.Fleet(path, bodies if bodies is not None else dict.fromkeys(images, LEGACY_BODY_ID),
                         pitch, plan, assignments=assignments)


def _endpoints(tmp_path, robots=ROBOT_IDS):
    rows = {}
    for i, robot in enumerate(robots):
        side, player = robot.split("_")
        team = 1 if side == "blue" else 2
        rows[robot] = dict(team=team, team_number=116 + team, player=int(player),
                           port=28000 + i, transport="mtls",
                           hardware={"robot_id": robot, "body_id": LEGACY_BODY_ID,
                                     "topics": {"/low_state": {"frequency_hz": 100 + i}}})
    endpoints = tmp_path / "hardware_endpoints.json"
    endpoints.write_text(json.dumps(rows))
    return endpoints


def test_cleanup_still_removes_robots_and_bridges_when_helpers_fail(tmp_path, monkeypatch):
    match = _fleet(tmp_path, dict.fromkeys(ROBOT_IDS, ROBOT_IMAGE))
    helper, robot, bridge = "1" * 64, "2" * 64, "3" * 64
    match._containers.add("robot")
    match._networks.add("team")
    attempts = []

    def owned(kind, label, _names):
        if label.endswith(".netem"):
            return {helper: "helper"}
        return {robot: "robot"} if kind == "container" else {bridge: "team"}

    def docker(*args, **_kwargs):
        attempts.append(args)
        if args[1] == "logs":
            raise OSError("logs unavailable")
        if args[-1] == helper:
            raise RuntimeError("helper still running")
        return CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(match, "_owned", owned)
    monkeypatch.setattr(adapter, "docker", docker)
    with pytest.raises(RuntimeError, match="helper still running"):
        match.close()
    assert ("container", "rm", "--force", "--volumes", robot) in attempts
    assert ("network", "rm", bridge) in attempts


def test_cleanup_preserves_binary_log_output_and_removes_the_fleet(tmp_path, monkeypatch):
    match = _fleet(tmp_path, dict.fromkeys(ROBOT_IDS, ROBOT_IMAGE))
    robot, bridge = "2" * 64, "3" * 64
    match._containers.add("robot")
    match._networks.add("team")
    removes = tmp_path / "removes"
    shim = tmp_path / "docker"
    shim.write_text(
        r"""#!/bin/sh
case "$1 $2" in
  'container logs') printf 'robot\377\n'; printf 'error\376\n' >&2;;
  'container rm'|'network rm') printf '%s\n' "$*" >> "$DOCKER_REMOVES";;
  *) exit 2;;
esac
""",
        encoding="ascii",
    )
    shim.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    monkeypatch.setenv("DOCKER_REMOVES", str(removes))

    def owned(kind, label, _names):
        if label != adapter.MATCH_LABEL:
            return {}
        return {robot: "robot"} if kind == "container" else {bridge: "team"}

    monkeypatch.setattr(match, "_owned", owned)
    match.close()
    assert (tmp_path / "docker-logs" / "robot.log").read_text(encoding="utf-8") == "robot\ufffd\nerror\ufffd\n"
    assert removes.read_text().splitlines() == [
        f"container rm --force --volumes {robot}", f"network rm {bridge}",
    ]


def test_cleanup_redacts_private_seat_material_from_container_logs(tmp_path, monkeypatch):
    match = _fleet(tmp_path, {"blue_1": ROBOT_IMAGE})
    match._identity_dir = tmp_path / "private"
    seat = match._identity_dir / "clients/blue_1"
    seat.mkdir(parents=True)
    for name in adapter.SEAT_IDENTITY_FILES:
        (seat / name).write_text(f"-----BEGIN FIXTURE-----\nprivate-data-for-{name}\n-----END FIXTURE-----\n")
    container = f"{match._stem}-blue_1"
    match._containers.add(container)
    monkeypatch.setattr(match, "_owned", lambda kind, label, names:
                        {"a" * 64: container} if kind == "container" and label == adapter.MATCH_LABEL else {})
    monkeypatch.setattr(adapter, "docker", lambda *args, **kwargs:
                        CompletedProcess(args, 0, "seat started\nprivate-data-for-key.pem\n", ""))
    match.close()
    assert (tmp_path / "docker-logs/blue_1.log").read_text() == "seat started\n[seat identity removed]\n"


def test_remote_credentials_require_private_output_outside_match_evidence(tmp_path):
    out = tmp_path / "run"
    private = out / "private"
    private.mkdir(mode=0o700, parents=True)
    with pytest.raises(ValueError, match="outside the match evidence"):
        _fleet(out, {}, bodies={"red_1": LEGACY_BODY_ID}, assignments=private / "assignments.json",
               remote={"host": "127.0.0.1", "targets": {"red_1": "192.168.80.20"}})


@pytest.mark.parametrize("transport", [None, "tcp"])
def test_one_unsecured_endpoint_blocks_all_container_setup(tmp_path, monkeypatch, transport):
    match = _fleet(tmp_path, dict.fromkeys(ROBOT_IDS, ROBOT_IMAGE))
    match._gc_id = "f" * 64
    endpoints = _endpoints(tmp_path)
    lineup = json.loads(endpoints.read_bytes())
    if transport is None:
        del lineup["blue_3"]["transport"]
    else:
        lineup["blue_3"]["transport"] = transport
    endpoints.write_text(json.dumps(lineup))
    monkeypatch.setattr(match, "_bridge", lambda *_args, **_kwargs: pytest.fail("created a network"))
    with pytest.raises(ValueError, match="mutual TLS"):
        match.connect(endpoints, lambda: False)
    assert not match.routes.exists()


@pytest.mark.parametrize(("field", "value"), [
    ("team_number", 118), ("team", 2), ("player", 2), ("pitch", "beijing2026"), ("body_id", "g1/another"),
    ("hardware", {"robot_id": "red_1", "body_id": "g1/v1"}),
    ("hardware", {"robot_id": "blue_1", "body_id": "g1/v1"}),
])
def test_endpoint_mismatch_blocks_all_container_setup(tmp_path, monkeypatch, field, value):
    robots = ("blue_1", "red_1")
    bodies = {"blue_1": "g1/v1", "red_1": "t2/v1p2-games-2026"}
    match = _fleet(tmp_path, dict.fromkeys(robots, ROBOT_IMAGE), pitch="stadium", bodies=bodies)
    match._gc_id = "f" * 64
    endpoints = _endpoints(tmp_path, robots)
    rows = json.loads(endpoints.read_bytes())
    for robot, row in rows.items():
        row["body_id"] = bodies[robot]
        row["hardware"]["body_id"] = bodies[robot]
    rows["blue_1"][field] = value
    endpoints.write_text(json.dumps(rows))
    monkeypatch.setattr(match, "_bridge", lambda *_args, **_kwargs: pytest.fail("created a network"))
    with pytest.raises(ValueError, match="does not match|missing topics"):
        match.connect(endpoints, lambda: False)
    assert not match.routes.exists()


@pytest.mark.parametrize("env", [[], [DRIVER_DECLARATION.replace("a" * 64, "b" * 64)],
                                 [DRIVER_DECLARATION, DRIVER_DECLARATION]])
def test_custom_body_driver_must_be_declared_by_the_pinned_image(tmp_path, monkeypatch, env):
    robots = ("blue_1", "red_1")
    match = _fleet(tmp_path, dict.fromkeys(robots, ROBOT_IMAGE), pitch="stadium")
    match._gc_id = "f" * 64
    endpoints = _endpoints(tmp_path, robots)
    rows = json.loads(endpoints.read_text())
    rows["blue_1"]["hardware"]["driver"] = DRIVER
    endpoints.write_text(json.dumps(rows))
    image = {"Id": ROBOT_IMAGE, "Os": "linux", "Config": {
        "Labels": {adapter.ROBOT_IMAGE_LABEL: "1"}, "Cmd": ["robot"], "Env": env,
    }}

    def docker(*args, **_):
        assert args == ("image", "inspect", ROBOT_IMAGE)
        return CompletedProcess(args, 0, json.dumps([image]), "")

    monkeypatch.setattr(adapter, "docker", docker)
    monkeypatch.setattr(match, "_bridge", lambda *_args, **_kwargs: pytest.fail("created a network"))
    with pytest.raises(ValueError, match="blue_1: Image .* must declare EFC_ROS_BODY_DRIVER"):
        match.connect(endpoints, lambda: False)
    assert not match.routes.exists()


def test_lineup_requires_consecutive_seats(tmp_path):
    with pytest.raises(ValueError, match="numbered consecutively"):
        _fleet(tmp_path, dict.fromkeys(("blue_1", "blue_3", "red_1"), ROBOT_IMAGE))


def test_docker_match_rejects_mutable_tags(tmp_path):
    with pytest.raises(ValueError, match="immutable Docker image ID"):
        _fleet(tmp_path, dict.fromkeys(ROBOT_IDS, "robot:latest"))


def test_docker_inspect_must_return_exact_image_id(monkeypatch):
    row = {"Id": RESERVE_IMAGE, "Os": "linux",
           "Config": {"Labels": {adapter.ROBOT_IMAGE_LABEL: "1"}, "Cmd": ["robot"]}}
    monkeypatch.setattr(adapter, "docker", lambda *_args, **_kwargs:
                        CompletedProcess([], 0, json.dumps([row]), ""))
    with pytest.raises(RuntimeError, match="does not match the requested ID"):
        adapter._image(ROBOT_IMAGE, robot=True)


def test_asymmetric_mixed_lineup_assigns_identity_gc_route_and_hardware(tmp_path, monkeypatch):
    robots = ("blue_1", "blue_2", "red_1")
    images = dict.fromkeys(robots, ROBOT_IMAGE)
    images["blue_2"] = RESERVE_IMAGE
    bodies = {"blue_1": "g1/v1", "blue_2": "t2/v1p2-games-2026", "red_1": "t2/v1p2-games-2026"}
    match = _fleet(tmp_path, images, pitch="stadium", bodies=bodies)
    inspected = []
    socket = "unix:///tmp/first-arena.sock"
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setenv("DOCKER_HOST", socket)
    monkeypatch.setattr(adapter, "_gc_image", lambda *_: "sha256:" + "3" * 64)
    monkeypatch.setattr(adapter, "prepare_network", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(adapter, "apply_network", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(adapter.sys, "platform", "darwin")
    created = {}
    networks = {}

    def docker(*args, **_kwargs):
        assert _kwargs["host"] == socket
        if args[0:2] == ("container", "create"):
            name = args[args.index("--name") + 1]
            identity = f"{len(created) + 1:064x}"
            created[name] = (identity, args)
        elif args[0:2] == ("network", "create"):
            identity = f"{255 - len(networks):064x}"
            networks[args[-1]] = identity
        elif args[0:2] == ("image", "inspect"):
            reference = args[-1]
            inspected.append(reference)
            identity = json.dumps([{"Id": reference, "Os": "linux", "Config": {
                "Labels": {adapter.ROBOT_IMAGE_LABEL: "1"}, "Cmd": ["robot"],
                "Env": [DRIVER_DECLARATION] if reference == RESERVE_IMAGE else [],
            }}])
        else:
            identity = ""
        return CompletedProcess(args, 0, identity, "")

    monkeypatch.setattr(adapter, "docker", docker)
    monkeypatch.setattr(match, "_inspect", lambda identities, **_kwargs: dict(zip(identities, identities)))

    def attachment(identity, bridge, _network_id, *, return_host=None):
        assert return_host is None
        team = int(bridge.rsplit("-", 1)[-1])
        address = 1 if identity == match._gc_id else int(identity, 16)
        return IPv4Interface(f"192.168.{team}.{address}/24")

    monkeypatch.setattr(match, "_attachment", attachment)
    options = match.prepare()
    assert json.loads(options[options.index("--gc-command") + 1])[:3] == ["docker", "--host", socket]
    monkeypatch.setenv("DOCKER_HOST", "unix:///tmp/unrelated.sock")
    assert len(inspected) == 2 and set(inspected) == {ROBOT_IMAGE, RESERVE_IMAGE}
    endpoints = _endpoints(tmp_path, robots)
    rows = json.loads(endpoints.read_bytes())
    for robot, row in rows.items():
        row.update(body_id=bodies[robot], joint_names=[f"{robot}-joint"])
        row["hardware"]["body_id"] = bodies[robot]
    rows["blue_2"]["hardware"]["driver"] = DRIVER
    endpoints.write_text(json.dumps(rows))
    match.connect(endpoints, lambda: False)
    assert inspected[2:] == [RESERVE_IMAGE]

    _, gc = created.pop(match._gc_name)
    assert "--mount" not in gc
    assert len(created) == len(robots)
    for robot in robots:
        _, args = created[f"{match._stem}-{robot}"]
        mount = args[args.index("--mount") + 1]
        seat = match._identity_dir / "clients" / robot
        assert args.count("--mount") == 1
        assert mount == f"type=bind,src={seat},dst=/run/efc/identity,readonly"
        assert (seat / "key.pem").stat().st_mode & 0o777 == 0o444
        variable, value = args[args.index("--env") + 1].split("=", 1)
        assert variable == "EFC_ARENA_ROBOT"
        assert args.count("--env") == 1  # Driver authorization comes from the image.
        config = json.loads(value)
        assert config["robot_id"] == robot
        assert config["identity_dir"] == "/run/efc/identity"
        assert config["server_name"] == "arena.local"
        assert config["transport"] == "mtls"
        assert config["host"] == "host.docker.internal"
        assert config["pitch"] == "stadium"
        assert config["team_size"] == (2 if robot.startswith("blue_") else 1)
        assert config["body_id"] == bodies[robot]
        assert config["joint_names"] == [f"{robot}-joint"]
        assert config["hardware"] == rows[robot]["hardware"]
        assert config["gc_host"] == f"192.168.{config['team_number']}.1"
        assert (config["gc_bind"], config["gc_port"]) == ("0.0.0.0", 3838)
        assert args[args.index("--network") + 1] == networks[f"{match._stem}-team-{config['team_number']}"]
        assert args[-1] == images[robot]
        assert "--pull=never" in args
    manifest = json.loads(match.routes.read_bytes())
    assert manifest["endpoints_sha256"] == sha256(endpoints.read_bytes()).hexdigest()
    assert set(manifest["targets"]) == set(robots)
    assert set(manifest["team_interfaces"]) == {"117", "118"}
    match.close()


def test_linux_container_cannot_use_the_hosts_loopback_for_mixed_play(tmp_path, monkeypatch):
    monkeypatch.setattr(adapter.sys, "platform", "linux")
    with pytest.raises(ValueError, match="non-loopback"):
        _fleet(tmp_path / "run", {"blue_1": ROBOT_IMAGE}, pitch="stadium",
               bodies=dict.fromkeys(("blue_1", "red_1"), LEGACY_BODY_ID),
               remote={"host": "127.0.0.1", "targets": {"red_1": "192.168.80.20"}})


@pytest.mark.parametrize("platform", ["darwin", "linux"])
@pytest.mark.parametrize("local", [True, False])
def test_remote_seats_share_only_the_official_gc_bootstrap_when_needed(tmp_path, monkeypatch, local, platform):
    monkeypatch.setattr(adapter.sys, "platform", platform)
    bind = "192.168.20.1" if local and platform == "linux" else "127.0.0.1"
    robots = ("blue_1", "red_1")
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    handoff = private / "assignments.json"
    routes = {"red_1": "192.168.80.20"}
    if not local:
        routes["blue_1"] = "192.168.80.21"
    out = tmp_path / "run"
    match = _fleet(out, {"blue_1": ROBOT_IMAGE} if local else {}, pitch="stadium",
                   bodies=dict.fromkeys(robots, LEGACY_BODY_ID), assignments=handoff,
                   remote={"host": bind, "address": "192.168.20.2", "targets": routes})
    monkeypatch.setattr(adapter, "_image", lambda reference, **_: reference)
    monkeypatch.setattr(adapter, "local_docker_host", lambda: "unix:///tmp/arena.sock")
    monkeypatch.setattr(adapter, "_gc_image", lambda *_: "sha256:" + "3" * 64)
    created, networks, attached = {}, {}, {}

    def docker(*args, **_):
        result = ""
        if args[:2] == ("network", "create"):
            result = f"{255 - len(networks):064x}"
            networks[result] = args[-1]
        elif args[:2] == ("container", "create"):
            result = f"{10 + len(created):064x}"
            created[result] = args
            attached[result] = [args[args.index("--network") + 1]]
        elif args[:2] == ("network", "connect"):
            attached[args[-1]].append(args[-2])
        return CompletedProcess(args, 0, result, "")

    def inspect(identities, **_):
        return {identity: {"NetworkSettings": dict(
            Ports={"3939/udp": [{"HostIp": bind, "HostPort": "3939"}]} if identity == match._gc_id else {},
            Networks={networks[bridge]: {"NetworkID": bridge, "IPAddress": f"10.0.{int(bridge, 16)}."
                       f"{int(identity, 16)}", "IPPrefixLen": 24} for bridge in attached[identity]},
        )} for identity in identities}

    monkeypatch.setattr(adapter, "docker", docker)
    monkeypatch.setattr(match, "_inspect", inspect)
    match.prepare()
    endpoints = _endpoints(tmp_path, robots)
    rows = json.loads(endpoints.read_text())
    rows["red_1"]["host"] = "arena-internal"
    rows["red_1"]["future_private_url"] = "must-stay-private"
    rows["red_1"]["hardware"]["joints"] = [{"name": "knee"}]
    rows["red_1"]["hardware"]["driver"] = DRIVER
    endpoints.write_text(json.dumps(rows))
    match.connect(endpoints, lambda: False)
    assert handoff.stat().st_mode & 0o777 == 0o600
    private_data = json.loads(handoff.read_text())
    assert (private_data["schema"], private_data["match_id"]) == (1, out.name)
    assert private_data["assignments"].keys() == routes.keys()
    assignments = {seat: data["robot"] for seat, data in private_data["assignments"].items()}
    for seat in routes:
        assert private_data["assignments"][seat]["identity"]["key.pem"] == (
            match._identity_dir / "clients" / seat / "key.pem"
        ).read_text()
    assert assignments["red_1"]["host"] == assignments["red_1"]["gc_host"] == "192.168.20.2"
    assert assignments["red_1"]["gc_port"] == 3838
    assert assignments["red_1"]["body_id"] == LEGACY_BODY_ID
    assert assignments["red_1"]["joint_names"] == ["knee"]
    assert assignments["red_1"]["hardware"] == rows["red_1"]["hardware"]
    if local:
        robot_args = next(args for identity, args in created.items() if identity != match._gc_id)
        seat = json.loads(next(arg.split("=", 1)[1] for arg in robot_args if arg.startswith("EFC_ARENA_ROBOT=")))
        assert seat["body_id"] == rows["blue_1"]["hardware"]["body_id"]
        assert seat["host"] == (bind if platform == "linux" else "host.docker.internal")
    assert "future_private_url" not in assignments["red_1"]
    assert len(created) == (2 if local else 1)
    gc_args = created[match._gc_id]
    assert gc_args[gc_args.index("--publish") + 1] == f"{bind}:3939:3939/udp"
    remote_identity = match._identity_dir / "clients" / "red_1" / "key.pem"
    assert all(str(remote_identity.parent) not in str(args) for args in created.values())
    manifest = json.loads(match.routes.read_text())
    assert all(manifest["targets"][seat] == host for seat, host in routes.items())
    assert (len(set(manifest["team_interfaces"].values())) == 1) != local
    assert bool(manifest.get("shared_gc_interface")) != local
    identity_dir = match._identity_dir
    monkeypatch.setattr(match, "_close_docker", lambda: None)
    match.close()
    assert not handoff.exists() and not identity_dir.exists()


@pytest.mark.skipif(os.environ.get("EFC_TEST_NETEM_DOCKER") != "1", reason="requires local Docker and NET_ADMIN")
def test_docker_match_isolates_teams_and_publishes_gc_only_after_netem(tmp_path, monkeypatch):
    tag = f"efc/arena-fleet-test:{tmp_path.name}"
    adapter.docker(
        "build", "-t", tag, "-",
        script='FROM alpine:3.22\nLABEL io.embodied-fc.arena.robot=1\nUSER 65534:65534\n'
               'CMD ["sh","-c","test -r /run/efc/identity/key.pem && exec sleep 60"]\n',
        timeout=120,
    )
    match = _fleet(tmp_path, dict.fromkeys(ROBOT_IDS, adapter._image(tag, robot=True)),
                   {"team": {"delay_ms": 10}, "gc": {"delay_ms": 5}, "return": {"loss_pct": 1}})
    manifest = tmp_path / "fleet/gc_direct.json"
    apply = adapter.apply_network

    def before_publish(*args, **kwargs):
        assert not manifest.exists()
        apply(*args, **kwargs)
        assert not manifest.exists()

    monkeypatch.setattr(adapter, "apply_network", before_publish)
    gc_process = None
    try:
        flags = match.prepare()
        gc_argv = json.loads(flags[flags.index("--gc-command") + 1])
        gc_process = Popen(gc_argv, stdin=PIPE, stdout=DEVNULL, stderr=DEVNULL)
        # The official GC starts before the hardware host publishes its endpoints.
        deadline = time.monotonic() + 5
        while adapter.docker("container", "inspect", "-f", "{{.State.Running}}", gc_argv[-1]).stdout.strip() != "true":
            assert time.monotonic() < deadline, "GameController did not start"
            time.sleep(0.05)
        endpoints = _endpoints(tmp_path)
        match.connect(endpoints, lambda: False)
        result = json.loads(manifest.read_bytes())
        assert result["endpoints_sha256"] == sha256(endpoints.read_bytes()).hexdigest()
        assert set(result["targets"]) == set(ROBOT_IDS)
        assert len({*result["targets"].values(), *result["team_interfaces"].values()}) == 12
        rows = json.loads(adapter.docker("container", "inspect", *sorted(match._containers)).stdout)
        robots = [row for row in rows if row["Name"] != f"/{match._gc_name}"]
        assert len(robots) == 10
        for row in robots:
            assert len(row["NetworkSettings"]["Networks"]) == 1
            mount, = row["Mounts"]
            robot = row["Name"].removeprefix(f"/{match._stem}-")
            assert mount["Type"] == "bind" and not mount["RW"]
            assert mount["Destination"] == "/run/efc/identity"
            assert mount["Source"].endswith(f"/{robot}")
        assert len({next(iter(row["NetworkSettings"]["Networks"])) for row in robots}) == 2
    finally:
        try:
            match.close()
        finally:
            if gc_process is not None:
                gc_process.communicate(timeout=5)
            adapter.docker("image", "rm", tag)
    for kind, flags in (("container", ["--all"]), ("network", [])):
        assert not adapter.docker(kind, "ls", *flags, "--quiet", "--filter",
                                  f"label={adapter.MATCH_LABEL}={match.run_id}").stdout
