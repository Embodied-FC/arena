"""Deploy the official GC and the controllers for one Arena match."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from hashlib import sha256
from ipaddress import IPv4Address, IPv4Interface
import json
import os
from pathlib import Path
import re
import sys
import time
from uuid import uuid4

from fleet_network import (
    GC_PORT, GC_RETURN_PORT, MATCH_LABEL, apply_network, docker, docker_executable, local_docker_host, prepare_network, validate_network,
)
from match_roster import TEAM_NUMBERS, hardware_body_roster
from seat_identity import SERVER_NAME, issue
from efc_arena.private_paths import private_temporary_directory, private_write, require_private


ROBOT_IMAGE_LABEL = "io.embodied-fc.arena.robot"
BODY_DRIVER_ENV = "EFC_ROS_BODY_DRIVER"
_BODY_DRIVER = re.compile(r"[a-z][a-z0-9_]{0,62}:[A-Za-z][A-Za-z0-9_-]{0,63}:[0-9a-f]{64}")
_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
_OBJECT_ID = re.compile(r"[0-9a-f]{64}")
_IMAGE_REFERENCE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:/@-]{0,255}")
_GC_IMAGE = "efc/arena-gc:local"
_IDENTITY_MOUNT = "/run/efc/identity"
SEAT_IDENTITY_FILES = ("ca.pem", "cert.pem", "key.pem")
_SEAT_FIELDS = {"port", "team", "team_number", "player", "transport", "rgbd", "command_clock",
                "motor_envelope", "actuator_contract", "actuator_curve", "referee_balance", "hardware",
                "body_id", "joint_names"}


class FleetCleanupError(RuntimeError):
    """The match ended without confirming that its resources were released."""


def _is_image_id(value) -> bool:
    return isinstance(value, str) and _IMAGE_ID.fullmatch(value) is not None


def _required_driver(hardware):
    if "driver" not in hardware:
        return None
    driver = hardware["driver"]
    if not isinstance(driver, dict) or driver.keys() != {"package", "executable", "sha256"} or any(
        not isinstance(value, str) or ":" in value for value in driver.values()
    ):
        raise ValueError("Expected hardware.driver with package, executable and sha256")
    token = "{package}:{executable}:{sha256}".format(**driver)
    if not _BODY_DRIVER.fullmatch(token):
        raise ValueError("Invalid hardware.driver package, executable or sha256")
    return token


def _robot_image(row: dict) -> bool:
    config = row.get("Config") or {}
    return (
        row.get("Os") == "linux" and _is_image_id(row.get("Id"))
        and (config.get("Labels") or {}).get(ROBOT_IMAGE_LABEL) == "1"
        and bool(config.get("Entrypoint") or config.get("Cmd"))
    )


def _gc_image(host, cancelled=None) -> str:
    return _image(os.environ.get("EFC_ARENA_GC_IMAGE", _GC_IMAGE), robot=False, host=host, cancelled=cancelled)


def verify_images(images: dict[str, str]) -> dict[str, str]:
    """Resolve the operator's local image references before advertising any aliases."""
    if not isinstance(images, dict) or len(images) > 256 or not all(
        isinstance(alias, str) and _IMAGE_REFERENCE.fullmatch(alias) for alias in images
    ):
        raise ValueError("Expected a map of up to 256 image aliases to local Docker references")
    host = local_docker_host()
    _gc_image(host)
    errors, resolved = [], {}
    for alias, reference in images.items():
        try:
            resolved[alias] = _image(reference, robot=True, host=host)
        except (RuntimeError, ValueError) as exc:
            errors.append(f"{alias}={reference}: {exc}")
    if errors:
        raise ValueError("Invalid local Arena images: " + "; ".join(errors))
    return resolved


def _image(reference: str, *, robot: bool, body_driver: str | None = None, cancelled=None, host=None) -> str:
    if not isinstance(reference, str) or not _IMAGE_REFERENCE.fullmatch(reference):
        raise ValueError(f"Invalid Docker image reference: {reference!r}")
    try:
        row, = json.loads(docker("image", "inspect", reference, cancelled=cancelled, host=host).stdout)
        identity = row["Id"]
        if row.get("Os") != "linux" or not _is_image_id(identity):
            raise ValueError("invalid Linux image")
    except (RuntimeError, ValueError, KeyError) as exc:
        hint = "" if robot else " Build it with `docker build -t efc/arena-gc:local gc`."
        raise RuntimeError(f"Local Docker image {reference!r} is unavailable.{hint}") from exc
    if _is_image_id(reference) and identity != reference:
        raise RuntimeError(f"Local Docker image does not match the requested ID {reference}")
    if robot and not _robot_image(row):
        raise ValueError(f"Image {reference!r} must have a command and label {ROBOT_IMAGE_LABEL}=1")
    if body_driver is not None:
        env = (row.get("Config") or {}).get("Env") or []
        declarations = [entry for entry in env if entry.split("=", 1)[0] == BODY_DRIVER_ENV]
        if declarations != [f"{BODY_DRIVER_ENV}={body_driver}"]:
            raise ValueError(f"Image {reference!r} must declare {BODY_DRIVER_ENV}={body_driver}")
    return identity


def _route(value, *, allow_loopback=False):
    if isinstance(value, str):
        address = IPv4Address(value)
        if (address.is_private and not (address.is_unspecified or address.is_multicast or
                address.is_link_local or address.is_reserved) and (allow_loopback or not address.is_loopback)):
            return str(address)
    raise ValueError("Fleet endpoint routes require numeric private IPv4 addresses")


class Fleet:
    """Own the containers and IPv4 bridges for one local robot match."""

    def __init__(self, out: Path, bodies: dict[str, str], pitch: str, plan: dict, *,
                 assignments: Path | None = None):
        if (not isinstance(plan, dict) or plan.keys() - {"schema", "robots", "network", "remote"}
                or type(plan.get("schema")) is not int or plan["schema"] != 1 or not isinstance(plan.get("robots"), dict)):
            raise ValueError("Expected schema 1 fleet plan with a robots object")
        robots = plan["robots"]
        if not all(_is_image_id(image) for image in robots.values()):
            raise ValueError("Assign an immutable Docker image ID to every local robot")
        seats, blue, red = hardware_body_roster(bodies)
        self._seats = {name: (team, TEAM_NUMBERS[team - 1], player) for name, team, player in seats}
        self._team_sizes = dict(zip(TEAM_NUMBERS, (blue, red)))
        self._remote_targets = {}
        self._endpoint_host = self._endpoint_address = None
        if "remote" in plan:
            remote = plan["remote"]
            if (not isinstance(remote, dict) or remote.keys() - {"host", "address", "targets"}
                    or not isinstance(remote.get("targets"), dict) or not remote["targets"]):
                raise ValueError("Expected remote.host and nonempty remote.targets")
            self._endpoint_host = _route(remote.get("host"), allow_loopback=True)
            self._endpoint_address = _route(remote.get("address", self._endpoint_host), allow_loopback=True)
            self._remote_targets = {seat: _route(host) for seat, host in remote["targets"].items()}
            targets = set(self._remote_targets.values())
            if len(targets) != len(self._remote_targets) or targets & {self._endpoint_host, self._endpoint_address}:
                raise ValueError("Remote GC targets must be distinct and outside the match host addresses")
            if robots and sys.platform.startswith("linux") and IPv4Address(self._endpoint_host).is_loopback:
                raise ValueError("Docker robots on Linux need a non-loopback Arena endpoint host")
        if (robots.keys() & self._remote_targets.keys() or
                robots.keys() | self._remote_targets.keys() != self._seats.keys()):
            raise ValueError("Assign exactly one controller to each seat in the Arena roster")
        if any(self._team_sizes[self._seats[seat][1]] != 1 for seat in self._remote_targets):
            raise ValueError("A remote endpoint must be the only seat on its team")
        self.out = Path(out).resolve()
        self.robots = dict(robots)
        self.pitch = pitch
        self.bodies = dict(bodies)
        self.conditions = validate_network(plan.get("network"))
        if self._remote_targets and self.conditions:
            raise ValueError("Network conditions cannot be applied to remote endpoints")
        self._assignment_path = Path(assignments).absolute() if assignments is not None else None
        if bool(self._remote_targets) != bool(self._assignment_path):
            raise ValueError("Remote seats require a private assignment output")
        if self._assignment_path is not None:
            parent = self._assignment_path.parent
            require_private(parent, directory=True)
            if (self._assignment_path.resolve().is_relative_to(self.out)
                    or self._assignment_path.exists() or self._assignment_path.is_symlink()):
                raise ValueError("Choose a new assignment file in a private directory outside the match evidence")
        self._published = False
        self._staging = None
        self._identity_dir = None
        self.run_id = uuid4().hex
        self._stem = f"efc-arena-{self.run_id}"
        self._gc_name = f"{self._stem}-gc"
        self._gc_id = None
        self._docker_host = None
        self._bootstrap = None
        self._sim_host = None
        self._networks = set()
        self._containers = set()
        self._robot_ids = []

    @property
    def routes(self) -> Path:
        return self.out / "fleet/gc_direct.json"

    @property
    def seats(self):
        return tuple(self._seats)

    def _docker(self, *args, **kwargs):
        return docker(*args, host=self._docker_host, **kwargs)

    def _bridge(self, name, *, cancelled):
        self._networks.add(name)
        return self._create(
            "network", "create", "--driver", "bridge", "--ipv6=false",
            "--label", f"{MATCH_LABEL}={self.run_id}", name, cancelled=cancelled,
        )

    def _create(self, *args, cancelled):
        if cancelled and cancelled():
            raise InterruptedError("Docker match setup cancelled")
        # Allow the daemon to finish a creation already submitted to it so
        # cleanup can see the result even if the user cancels during startup.
        return self._identity(self._docker(*args).stdout)

    @staticmethod
    def _identity(value):
        identity = value.strip()
        if not _OBJECT_ID.fullmatch(identity):
            raise RuntimeError("Docker returned an invalid resource ID")
        return identity

    def prepare(self, cancelled: Callable[[], bool] | None = None) -> list[str]:
        """Create the official GameController; the hardware host starts its attached process."""
        if self._staging is not None:
            raise RuntimeError("Docker match is already prepared")
        if cancelled and cancelled():
            raise InterruptedError("Docker match setup cancelled")
        self._docker_host = local_docker_host()
        self._staging = ExitStack()
        staging = self._staging.enter_context(private_temporary_directory(
            prefix="efc-arena-", dir=None if os.name == "nt" else "/tmp",
        ))
        self._identity_dir = staging.resolve() / "identity"
        issue(self._identity_dir, self.seats)
        # Docker Desktop translates the Windows ACL for its read-only mount.
        for robot in self.robots if os.name != "nt" else ():
            seat = self._identity_dir / "clients" / robot
            # Containers can use any UID. Only this seat directory is mounted;
            # its private ancestors and the host credentials stay outside Docker.
            for name in SEAT_IDENTITY_FILES:
                (seat / name).chmod(0o444)
            seat.chmod(0o755)
        gc_image = _gc_image(self._docker_host, cancelled)
        for image in set(self.robots.values()):
            _image(image, robot=True, cancelled=cancelled, host=self._docker_host)
        prepare_network(self.conditions, cancelled=cancelled, host=self._docker_host)
        self.out.mkdir(parents=True, exist_ok=True)
        self.routes.parent.mkdir()
        (self.routes.parent / "lineup.json").write_text(json.dumps({
            "robots": {seat: {"image_id": image} for seat, image in self.robots.items()},
            **({"remote_seats": sorted(self._remote_targets)} if self._remote_targets else {}),
            "gc_image_id": gc_image,
            "network": self.conditions,
        }, indent=2) + "\n", encoding="utf-8")
        bootstrap = self._bridge(self._gc_name, cancelled=cancelled)
        self._bootstrap = self._gc_name, bootstrap
        self._containers.add(self._gc_name)
        self._gc_id = self._create(
            "container", "create", "--interactive", "--pull=never", "--name", self._gc_name,
            "--label", f"{MATCH_LABEL}={self.run_id}", "--network", bootstrap, "--read-only",
            "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit", "128",
            *(["--publish", f"{self._endpoint_host}:{GC_RETURN_PORT}:{GC_RETURN_PORT}/udp"]
              if self._remote_targets else []),
            gc_image, cancelled=cancelled,
        )
        bind = "127.0.0.1"
        self._sim_host = "host.docker.internal"
        if self._endpoint_host is not None:
            bind = self._endpoint_host
            if sys.platform.startswith("linux") or not IPv4Address(bind).is_loopback:
                self._sim_host = bind
        elif sys.platform.startswith("linux"):
            # Native Docker cannot reach loopback in the host namespace. Bind to
            # the host end of the run's bootstrap bridge, never all interfaces.
            detail, = json.loads(self._docker("network", "inspect", bootstrap, cancelled=cancelled).stdout)
            config, = detail["IPAM"]["Config"]
            bind = str(IPv4Address(config["Gateway"]))
            self._sim_host = bind
        return [
            "--gc-routes", str(self.routes),
            "--gc-command", json.dumps([docker_executable(), "--host", self._docker_host, "container", "start", "-ai", self._gc_id]),
            "--hardware-bind", bind,
            "--identity-dir", str(self._identity_dir),
        ]

    @staticmethod
    def _attachment(row, network, network_id, *, return_host=None):
        settings = row["NetworkSettings"]
        attachment = settings["Networks"].get(network)
        ports = {key: value for key, value in (settings.get("Ports") or {}).items() if value}
        expected = {f"{GC_RETURN_PORT}/udp": [{"HostIp": return_host, "HostPort": str(GC_RETURN_PORT)}]} if return_host else {}
        if not attachment or attachment.get("NetworkID") != network_id or ports != expected:
            raise RuntimeError(f"{row['Name']}: invalid Docker network attachment")
        interface = IPv4Interface(f"{attachment['IPAddress']}/{attachment['IPPrefixLen']}")
        address = interface.ip
        if (not address.is_private or address.is_loopback or address.is_unspecified
                or address in (interface.network.network_address, interface.network.broadcast_address)):
            raise RuntimeError(f"{row['Name']}: invalid Docker IPv4 address")
        return interface

    def _inspect(self, identities, *, cancelled):
        rows = json.loads(self._docker("container", "inspect", *identities, cancelled=cancelled).stdout)
        if {row["Id"] for row in rows} != set(identities):
            raise RuntimeError("Docker container identity changed during setup")
        for row in rows:
            name = row["Name"].removeprefix("/")
            if ((row["Config"].get("Labels") or {}).get(MATCH_LABEL) != self.run_id
                    or name not in self._containers):
                raise RuntimeError(f"{row['Name']}: invalid Docker container owner")
            if not row["State"]["Running"]:
                seat = name.removeprefix(f"{self._stem}-")
                raise RuntimeError(
                    f"{seat}: container stopped during startup (exit {row['State']['ExitCode']}); "
                    f"see docker-logs/{seat}.log"
                )
        return {row["Id"]: row for row in rows}

    def check_running(self, cancelled=None):
        """Before kickoff all containers must be alive; during play Arena judges each seat."""
        self._inspect([self._gc_id, *self._robot_ids], cancelled=cancelled)

    def connect(self, endpoints: Path, cancelled: Callable[[], bool]) -> None:
        """Start the robots, apply netem and atomically publish official GC destinations."""
        if not self._gc_id:
            raise RuntimeError("Prepare the Docker match before connecting robots")
        endpoint_bytes = endpoints.read_bytes()
        lineup = json.loads(endpoint_bytes)
        if not isinstance(lineup, dict) or lineup.keys() != self._seats.keys():
            raise ValueError("Hardware endpoint IDs do not match the robot lineup")
        drivers = {}
        for robot, row in lineup.items():
            if not isinstance(row, dict) or row.get("transport") != "mtls":
                raise ValueError(f"{robot}: hardware endpoint must require mutual TLS (mtls)")
            if row.get("robot_id", robot) != robot:
                raise ValueError(f"{robot}: hardware endpoint identifies another seat")
            if type(row.get("port")) is not int or not 1 <= row["port"] <= 65535:
                raise ValueError(f"{robot}: invalid hardware port")
            for key, expected in zip(("team", "team_number", "player"), self._seats[robot]):
                if type(row.get(key)) is not int or row[key] != expected:
                    raise ValueError(f"{robot}: {key} does not match the GameController lineup")
            if row.get("pitch", self.pitch) != self.pitch:
                raise ValueError(f"{robot}: hardware endpoint pitch does not match the match plan")
            body = self.bodies[robot]
            if row.get("body_id", body) != body:
                raise ValueError(f"{robot}: hardware endpoint body does not match the match plan")
            descriptor = row.get("hardware")
            if (not isinstance(descriptor, dict) or descriptor.get("robot_id") != robot
                    or descriptor.get("body_id") != body):
                raise ValueError(f"{robot}: hardware description does not match the assigned seat and body")
            if not isinstance(descriptor.get("topics"), dict) or not descriptor["topics"]:
                raise ValueError(f"{robot}: hardware description is missing topics")
            try:
                drivers[robot] = _required_driver(descriptor)
            except ValueError as exc:
                raise ValueError(f"{robot}: {exc}") from exc
        checked = set()
        for robot, image in self.robots.items():
            driver = drivers[robot]
            if driver is not None and (image, driver) not in checked:
                try:
                    _image(image, robot=True, body_driver=driver, cancelled=cancelled, host=self._docker_host)
                except (RuntimeError, ValueError) as exc:
                    raise ValueError(f"{robot}: {exc}") from exc
                checked.add((image, driver))
        bridges = {}
        container_teams = {self._seats[seat][1] for seat in self.robots}
        for team in sorted(container_teams):
            name = f"{self._stem}-team-{team}"
            identity = self._bridge(name, cancelled=cancelled)
            self._docker("network", "connect", identity, self._gc_id, cancelled=cancelled)
            bridges[team] = name, identity
        gc = self._inspect([self._gc_id], cancelled=cancelled)[self._gc_id]
        interfaces = {team: self._attachment(gc, *bridge, return_host=self._endpoint_host)
                      for team, bridge in bridges.items()}
        if missing := self._team_sizes.keys() - interfaces.keys():
            remote_interface = self._attachment(gc, *self._bootstrap, return_host=self._endpoint_host)
            interfaces.update(dict.fromkeys(missing, remote_interface))
        seats = {}
        for robot in self.robots:
            endpoint = lineup[robot]
            team = endpoint["team_number"]
            bridge, bridge_id = bridges[team]
            name = f"{self._stem}-{robot}"
            # v2 endpoints carry the validated body ID only in the hardware descriptor.
            settings = dict(endpoint, host=self._sim_host, robot_id=robot, body_id=endpoint["hardware"]["body_id"],
                            team_size=self._team_sizes[team],
                            gc_host=str(interfaces[team].ip), gc_bind="0.0.0.0", gc_port=GC_PORT,
                            identity_dir=_IDENTITY_MOUNT, server_name=SERVER_NAME, pitch=self.pitch)
            seat = self._identity_dir / "clients" / robot
            self._containers.add(name)
            identity = self._create(
                "container", "create", "--init", "--pull=never", "--name", name,
                "--label", f"{MATCH_LABEL}={self.run_id}", "--network", bridge_id,
                "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit", "512",
                "--log-opt", "max-size=10m", "--log-opt", "max-file=2",
                "--mount", f"type=bind,src={seat},dst={_IDENTITY_MOUNT},readonly",
                "--env", f"EFC_ARENA_ROBOT={json.dumps(settings, separators=(',', ':'))}",
                self.robots[robot], cancelled=cancelled,
            )
            self._docker("container", "start", identity, cancelled=cancelled)
            self._robot_ids.append(identity)
            seats[robot] = dict(container=name, container_id=identity, network=bridge, team_number=team)
        objects = self._inspect([seat["container_id"] for seat in seats.values()], cancelled=cancelled) if seats else {}
        targets = dict(self._remote_targets)
        used = {interface.ip for interface in interfaces.values()}
        remote_addresses = {IPv4Address(host) for host in targets.values()}
        # A Docker subnet would make the GC ARP locally instead of routing to
        # the physical endpoint, including when only the two endpoints play.
        if (len(remote_addresses) != len(targets) or
                any(host in interface.network for host in remote_addresses for interface in interfaces.values()) or
                any(host == IPv4Address(self._endpoint_host) for host in remote_addresses)):
            raise ValueError("Remote GC routes must be distinct and outside the match's Docker bridges")
        used.update(remote_addresses)
        for robot, seat in seats.items():
            team = seat["team_number"]
            interface = self._attachment(objects[seat["container_id"]], *bridges[team])
            if interface.network != interfaces[team].network or interface.ip in used:
                raise RuntimeError(f"{robot}: invalid or duplicate GameController destination")
            used.add(interface.ip)
            targets[robot] = str(interface.ip)
        apply_network(self.conditions, seats=seats.values(), run_id=self.run_id,
                      cancelled=cancelled, host=self._docker_host)
        if cancelled():
            raise InterruptedError("Docker match setup cancelled")
        if endpoints.read_bytes() != endpoint_bytes:
            raise RuntimeError("Hardware endpoints changed during Docker setup")
        manifest = self.routes
        pending = manifest.with_suffix(".tmp")
        pending.write_text(json.dumps(
            dict(schema=1, run_id=self.run_id, endpoints_sha256=sha256(endpoint_bytes).hexdigest(), targets=targets,
                 team_interfaces={team: str(interface.ip) for team, interface in interfaces.items()},
                 **({"shared_gc_interface": True} if not bridges else {})),
        ) + "\n", encoding="utf-8")
        if cancelled():
            raise InterruptedError("Docker match setup cancelled")
        pending.replace(manifest)
        if self._assignment_path is not None:
            self._publish_assignments(lineup)

    def _publish_assignments(self, lineup):
        assignments = {}
        for seat in self._remote_targets:
            row = lineup[seat]
            settings = {key: value for key, value in row.items() if key in _SEAT_FIELDS}
            settings["body_id"] = row["hardware"]["body_id"]
            if "joint_names" not in settings and "joints" in row["hardware"]:
                settings["joint_names"] = [joint["name"] for joint in row["hardware"]["joints"]]
            robot = dict(settings, host=self._endpoint_address, robot_id=seat,
                         team_size=self._team_sizes[self._seats[seat][1]], gc_host=self._endpoint_address,
                         gc_bind="0.0.0.0", gc_port=GC_PORT, server_name=SERVER_NAME, pitch=self.pitch)
            identity = self._identity_dir / "clients" / seat
            assignments[seat] = {
                "robot": robot,
                "identity": {name: (identity / name).read_text(encoding="ascii") for name in SEAT_IDENTITY_FILES},
            }
        with private_temporary_directory(prefix=".publish-", dir=self._assignment_path.parent) as folder:
            pending = folder / "assignments.json"
            data = dict(schema=1, match_id=self.out.name, assignments=assignments)
            private_write(pending, json.dumps(data, allow_nan=False).encode("utf-8"))
            os.link(pending, self._assignment_path)
            self._published = True

    def _owned(self, kind, label, names):
        scope = ["--all"] if kind == "container" else []
        found = self._docker(kind, "ls", *scope, "--no-trunc", "--filter", f"label={label}={self.run_id}",
                             "--format", "{{.ID}}", timeout=5).stdout.splitlines()
        ids = {self._identity(identity) for identity in found}
        if not ids:
            return {}
        rows = json.loads(self._docker(kind, "inspect", *sorted(ids), timeout=5).stdout)
        if {row["Id"] for row in rows} != ids:
            raise RuntimeError(f"Docker {kind} identity changed during cleanup")
        owned = {}
        for row in rows:
            labels = (row["Config"] if kind == "container" else row)["Labels"] or {}
            name = row["Name"].removeprefix("/")
            if labels.get(label) != self.run_id or not names(name):
                raise RuntimeError(f"Docker {kind} ownership mismatch: {name}")
            owned[row["Id"]] = name
        return owned

    def close(self) -> None:
        """Remove only this match's Docker resources, retaining useful failure logs."""
        failures = []
        try:
            self._close_docker()
        except (RuntimeError, OSError, ValueError) as exc:
            failures.append(str(exc))
        if self._published:
            try:
                self._assignment_path.unlink(missing_ok=True)
                self._published = False
            except OSError as exc:
                failures.append(f"Remove private assignments: {exc}")
        if self._staging is not None:
            try:
                self._staging.close()
                self._staging = None
            except OSError as exc:
                failures.append(f"Remove private staging: {exc}")
        if failures:
            raise FleetCleanupError(f"Arena fleet cleanup could not be confirmed (run_id={self.run_id}): "
                                    + "; ".join(failures))

    def _close_docker(self) -> None:
        if not self._networks and not self._containers:
            return
        failures = []

        def attempt(description, action, *args, **kwargs):
            try:
                return action(*args, **kwargs)
            except (RuntimeError, ValueError, OSError, KeyError) as exc:
                failures.append(f"{description}: {exc}")
                return None

        def collect_logs(containers):
            folder = self.out / "docker-logs"
            folder.mkdir(exist_ok=True)
            # All seats share a single log budget so a slow daemon cannot
            # consume the launcher's cancellation grace period collecting logs.
            deadline = time.monotonic() + 5
            for identity, name in containers.items():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                filename = name.removeprefix(f"{self._stem}-")
                try:
                    log = self._docker("container", "logs", "--tail", "200", identity, check=False, timeout=remaining)
                except (RuntimeError, OSError) as exc:
                    text = str(exc)
                else:
                    text = log.stdout + log.stderr
                if filename in self.robots and self._identity_dir is not None:
                    seat = self._identity_dir / "clients" / filename
                    for file in SEAT_IDENTITY_FILES:
                        # The retained tail can start in the middle of a PEM block.
                        for line in (seat / file).read_text(encoding="ascii").splitlines():
                            if line and not line.startswith("-----"):
                                text = text.replace(line, "[seat identity removed]")
                (folder / f"{filename}.log").write_text(text, encoding="utf-8")

        for kind, label, names, preserve_logs in (
            ("container", f"{MATCH_LABEL}.netem", re.compile(r"efc-netem-[0-9a-f]{32}").fullmatch, False),
            ("container", MATCH_LABEL, self._containers.__contains__, True),
            ("network", MATCH_LABEL, self._networks.__contains__, False),
        ):
            owned = attempt(f"Inspect {kind} resources with label {label}", self._owned, kind, label, names)
            if not owned:
                continue
            if preserve_logs:
                try:
                    collect_logs(owned)
                except (RuntimeError, OSError, UnicodeError):
                    pass  # Logging must never stop removal.
            flags = ["--force", "--volumes"] if kind == "container" else []
            attempt(f"Remove {kind} resources with label {label}", self._docker, kind, "rm", *flags, *owned, timeout=10)
        if failures:
            raise RuntimeError("; ".join(failures))
        self._networks.clear()
        self._containers.clear()
