"""Apply match-specific Linux netem to a match's official IPv4 UDP channels."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from hashlib import sha256
from ipaddress import IPv4Address
import json
import os
import re
import signal
import shutil
import subprocess
import time
from uuid import uuid4


_FIELDS = {"delay_ms": 60_000, "jitter_ms": 60_000, "loss_pct": 100}
_CHANNELS = ("team", "gc", "return")
MATCH_LABEL = "io.embodied-fc.arena.match"
_TEAM_PORT_BASE = 10_000
GC_PORT = 3838
GC_RETURN_PORT = 3939

# Keep the toolchain out of the team's image. Its capabilities are available
# only to the short-lived helper, with the robot's network namespace.
_HELPER_DOCKERFILE = """\
FROM alpine:3.22@sha256:49340b346798875b5592e5d420241f2f9cfba5f47e62ebb1446a1b34734e898f
RUN apk add --no-cache iproute2-minimal iproute2-tc
"""
_HELPER_IMAGE = f"efc/arena-netem:{sha256(_HELPER_DOCKERFILE.encode()).hexdigest()[:12]}"


def _check_cancelled(cancelled: Callable[[], bool] | None) -> None:
    if cancelled and cancelled():
        raise InterruptedError("match network setup cancelled")


def validate_network(config: object) -> dict[str, dict[str, float]]:
    """Return the nonzero conditions, rejecting invalid match settings."""
    if config is None:
        return {}
    if not isinstance(config, Mapping):
        raise ValueError("network must be an object")
    unknown = config.keys() - set(_CHANNELS)
    if unknown:
        raise ValueError(f"unknown network channel: {', '.join(sorted(map(str, unknown)))}")
    result = {}
    for channel in _CHANNELS:
        if channel not in config:
            continue
        settings = config[channel]
        if not isinstance(settings, Mapping):
            raise ValueError(f"network.{channel} must be an object")
        unknown = settings.keys() - _FIELDS.keys()
        if unknown:
            raise ValueError(f"unknown network.{channel} setting: {', '.join(sorted(map(str, unknown)))}")
        active = {}
        for key, maximum in _FIELDS.items():
            value = settings.get(key, 0)
            if isinstance(value, bool) or not isinstance(value, (float, int)) or not 0 <= value <= maximum:
                raise ValueError(f"network.{channel}.{key} must be a number from 0 to {maximum}")
            if value:
                active[key] = float(value)
        if active:
            result[channel] = active
    return result


def docker_executable() -> str:
    if os.name == "nt":
        # CreateProcess searches the working directory before PATH for bare names.
        binary = shutil.which("docker.exe")
        if not binary:
            raise FileNotFoundError("Docker Desktop is not installed or not on PATH")
        return binary
    return "docker"


def local_docker_host() -> str:
    """Resolve the local socket once; the selected context can change mid-match."""
    host = None if os.environ.get("DOCKER_CONTEXT") else os.environ.get("DOCKER_HOST")
    if not host:
        host = docker("context", "inspect", "--format", '{{(index .Endpoints "docker").Host}}', timeout=5).stdout.strip()
    if os.name == "nt":
        if not re.fullmatch(r"npipe:////\./pipe/[a-zA-Z0-9_.-]+", host):
            raise ValueError("Arena requires a local Docker Desktop named pipe")
    elif not re.fullmatch(r"unix:///[^\r\n]+", host):
        raise ValueError("Arena requires a local Docker engine (Unix socket)")
    return host


def docker(*args: str, script: str | None = None, timeout: float = 20, host: str | None = None,
            check: bool = True, cancelled: Callable[[], bool] | None = None) -> subprocess.CompletedProcess[str]:
    argv = [docker_executable(), *(["--host", host] if host else []), *args]
    _check_cancelled(cancelled)
    # A text-mode pipe would rewrite the Linux helper's shell script to CRLF on Windows.
    payload = script.encode("utf-8") if script is not None else None
    try:
        if not cancelled:
            result = subprocess.run(
                argv, input=payload, capture_output=True, timeout=timeout,
            )
        else:
            deadline = time.monotonic() + timeout
            with subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=os.name != "nt",
            ) as process:
                try:
                    while True:
                        _check_cancelled(cancelled)
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(argv, timeout)
                        try:
                            out, err = process.communicate(payload, timeout=min(remaining, 0.25))
                            result = subprocess.CompletedProcess(argv, process.returncode, out, err)
                            break
                        except subprocess.TimeoutExpired:
                            payload = None  # communicate has already buffered stdin.
                finally:
                    if process.poll() is None and os.name == "nt":
                        process.kill()
                    elif process.poll() is None:
                        with suppress(ProcessLookupError):
                            os.killpg(process.pid, signal.SIGTERM)
                        try:
                            process.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            with suppress(ProcessLookupError):
                                os.killpg(process.pid, signal.SIGKILL)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Docker {args[0]} timed out") from exc
    result = subprocess.CompletedProcess(argv, result.returncode, result.stdout.decode("utf-8", "replace"),
                                         result.stderr.decode("utf-8", "replace"))
    if check and result.returncode:
        lines = (result.stderr or result.stdout).strip().splitlines()
        raise RuntimeError(f"Docker {args[0]}: {' '.join(lines[-8:]) or f'exit {result.returncode}'}")
    return result


def _seat_networks(seats: Iterable[Mapping[str, object]], run_id: str, cancelled, host) -> list[tuple[str, str, IPv4Address, int]]:
    rows = list(seats)
    if not rows:
        raise ValueError("network conditions require robots")
    names = [row.get("container") for row in rows]
    if any(not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name)
           for name in names) or len(set(names)) != len(names):
        raise ValueError("network conditions require unique robot container names")
    containers = {
        detail["Name"].removeprefix("/"): detail
        for detail in json.loads(docker("container", "inspect", *names, cancelled=cancelled, host=host).stdout)
    }
    endpoints = []
    for name, row in zip(names, rows):
        detail = containers.get(name, {})
        if ((detail.get("Config", {}).get("Labels") or {}).get(MATCH_LABEL) != run_id
                or not detail.get("State", {}).get("Running")):
            raise RuntimeError(f"{name} is not a running container of match {run_id}")
        container_id = detail.get("Id", "")
        if not re.fullmatch(r"[0-9a-f]{64}", container_id) or row.get("container_id", container_id) != container_id:
            raise RuntimeError(f"Docker container identity changed for robot {name}")
        network = row.get("network")
        bridge = detail.get("NetworkSettings", {}).get("Networks", {}).get(network)
        if not bridge or not bridge.get("IPAddress"):
            raise RuntimeError(f"robot {name} has no IPv4 address on {network}")
        address = IPv4Address(bridge["IPAddress"])
        team = row.get("team_number")
        if not isinstance(team, int) or isinstance(team, bool) or not 1 <= team <= 254:
            raise ValueError(f"robot {name} requires a team number from 1 to 254")
        endpoints.append((name, container_id, address, _TEAM_PORT_BASE + team))
    return endpoints


def _netem(settings: dict[str, float]) -> str:
    def number(key):
        return f"{settings.get(key, 0):.9f}".rstrip("0").rstrip(".")

    command = "netem"
    if "delay_ms" in settings or "jitter_ms" in settings:
        command += f" delay {number('delay_ms')}ms"
        if "jitter_ms" in settings:
            command += f" {number('jitter_ms')}ms"
    if "loss_pct" in settings:
        command += f" loss {number('loss_pct')}%"
    return command


def _script(address: IPv4Address, team_port: int, config: dict[str, dict[str, float]]) -> str:
    def udp_destination(port):
        return f"u32 match ip protocol 17 0xff match u16 0 0x1fff at 6 match ip dport {port} 0xffff"

    commands = [
        f"""device=$(ip -o -4 addr show to {address}/32 | awk 'NR == 1 {{ sub(/@.*/, "", $2); print $2 }}')""",
        """test -n "$device" || { echo "robot interface is missing" >&2; exit 1; }""",
    ]
    egress = [("team", team_port, 2), ("return", GC_RETURN_PORT, 3)]
    if config.keys() & {"team", "return"}:
        # Unclassified packets always use the first band, without netem.
        commands.append('tc qdisc replace dev "$device" root handle 1: prio bands 3 priomap' + " 0" * 16)
        for channel, port, band in egress:
            if channel in config:
                commands += [
                    f'tc qdisc replace dev "$device" parent 1:{band} {_netem(config[channel])}',
                    f'tc filter replace dev "$device" parent 1: protocol ip pref {band} '
                    f'{udp_destination(port)} flowid 1:{band}',
                ]
    if "gc" in config:
        # Netem only queues egress. LinuxKit has no IFB, so queue the selected
        # incoming UDP frames through a veth pair in this same namespace.
        # The receiving end uses the original MAC to retain unicast delivery.
        commands += [
            'mtu=$(cat "/sys/class/net/$device/mtu")',
            'mac=$(cat "/sys/class/net/$device/address")',
            "ip link add efc-gc-tx type veth peer name efc-gc-rx",
            'ip link set dev efc-gc-rx address "$mac" mtu "$mtu" addrgenmode none up',
            'ip link set dev efc-gc-tx mtu "$mtu" addrgenmode none up',
            f'tc qdisc replace dev efc-gc-tx root {_netem(config["gc"])}',
            'tc qdisc replace dev "$device" ingress',
            f'tc filter replace dev "$device" parent ffff: protocol ip pref 2 '
            f'{udp_destination(GC_PORT)} action mirred egress redirect dev efc-gc-tx',
        ]
    return "\n".join(commands) + "\n"


def prepare_network(config: object, *, cancelled: Callable[[], bool] | None = None, host=None) -> None:
    """Cache the helper before starting the match's readiness timer."""
    if validate_network(config) and docker(
        "image", "inspect", _HELPER_IMAGE, check=False, cancelled=cancelled, host=host,
    ).returncode:
        docker("build", "--tag", _HELPER_IMAGE, "-", script=_HELPER_DOCKERFILE, timeout=180,
               cancelled=cancelled, host=host)


def _run_helper(container_id: str, script: str, run_id: str, cancelled: Callable[[], bool] | None, host) -> None:
    name = f"efc-netem-{uuid4().hex}"
    # Allocate a known container before the cancellable attach. Closing the
    # Docker client alone does not guarantee that a running helper stops.
    try:
        docker(
            "create", "-i", "--name", name, "--label", f"{MATCH_LABEL}.netem={run_id}",
            "--pull=never", "--read-only", "--cap-drop=ALL", "--cap-add=NET_ADMIN",
            "--security-opt=no-new-privileges", "--network", f"container:{container_id}",
            _HELPER_IMAGE, "sh", "-es", timeout=10, host=host,
        )
        docker("start", "-ai", name, script=script, cancelled=cancelled, host=host)
    finally:
        removal = docker("rm", "-f", name, check=False, timeout=10, host=host)
        if removal.returncode and "No such container:" not in removal.stderr:
            raise RuntimeError(f"Cannot remove network helper {name}: {removal.stderr.strip()}")


def apply_network(config: object, *, seats: Iterable[Mapping[str, object]], run_id: str,
                  cancelled: Callable[[], bool] | None = None, host=None) -> None:
    """Configure the fresh, labelled robot containers before starting play.

    The caller owns teardown if setup fails. Conditions disappear with the
    robots, and no helper runs for an empty or all-zero configuration.
    """
    conditions = validate_network(config)
    if not conditions:
        return
    if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise ValueError("network conditions require the match run ID")
    _check_cancelled(cancelled)
    endpoints = _seat_networks(seats, run_id, cancelled, host)
    prepare_network(conditions, cancelled=cancelled, host=host)
    for seat, container_id, address, team_port in endpoints:
        _check_cancelled(cancelled)
        try:
            _run_helper(container_id, _script(address, team_port, conditions), run_id, cancelled, host)
        except RuntimeError as exc:
            raise RuntimeError(f"Cannot apply match network conditions to {seat}: {exc}") from exc
    _check_cancelled(cancelled)
