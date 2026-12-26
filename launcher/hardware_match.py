#!/usr/bin/env python3
"""Run an Arena match with external virtual-hardware robots."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import ExitStack, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from ipaddress import IPv4Address, ip_address
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import signal
import sys
import time

from match_roster import (
    DEFAULT_FIELD, HARDWARE_FIELDS, HARDWARE_TEAM_LIMIT, LEGACY_BODY_ID, TEAM_NUMBERS,
    hardware_body_roster, hardware_seats, resolve_robot_bodies,
)


def parse_robot_bodies(value):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate robot IDs in body roster")
        return result

    try:
        result = json.loads(value, object_pairs_hook=unique)
        hardware_body_roster(result)
        return result
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid --robot-bodies: {exc}") from exc


def parse_analysis(value):
    # When invoked as a script, --sim-root is installed on sys.path by run().
    # Parse the JSON after that, with the same schema checks as match.yaml.
    if len(value) > 16384:
        raise argparse.ArgumentTypeError("Expected analysis JSON up to 16 KiB")
    return value


def write_json(path: Path, data) -> None:
    staged = path.with_suffix(path.suffix + ".tmp")
    staged.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    staged.replace(path)


def write_private_json(path: Path, data, stack: ExitStack) -> None:
    staged = path.with_suffix(".tmp")
    payload = json.dumps(data, allow_nan=False).encode("utf-8")
    if os.name == "nt":
        from efc_arena.private_paths import private_write

        private_write(staged, payload)
    else:
        fd = os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        if os.name != "nt":
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
        os.link(staged, path)
        stack.callback(path.unlink, missing_ok=True)
    finally:
        staged.unlink()


def robot_status(name, robot, match, *, now, gc_ready: bool, rgbd: bool, started: bool,
                paused: bool = False, geometric: bool = True) -> str:
    if not robot.connected:
        return "disconnected" if started else "connecting"
    has_sensors = (
        robot.state_count and (not geometric or robot.observation_count)
        and (robot.camera_ready if rgbd else robot.camera_count == 0)
    )
    # A paused match stops producing command sources. Keep the referee gate
    # usable while motion itself remains guarded by the robot's command watchdog.
    if not (gc_ready and has_sensors and (paused or robot.command_available(now=now))):
        return "hold" if started else "connecting"
    return "active" if started and match.engine.can_act(name) else "ready"


def poll_paused_hardware(hardware, verified_connections, *, rgbd: bool, debug: bool, command_clock) -> None:
    for name, robot in hardware.items():
        robot.poll_paused(refresh_on_connect=debug or rgbd)
        if rgbd and not debug:
            connection = robot.telemetry_connection
            if (connection is not None and verified_connections.get(name) != connection
                    and robot.command_available(now=command_clock())):
                # The frozen sensor state can verify the peer once. Its
                # command still expires normally in the hardware watchdog.
                verified_connections[name] = connection


def clock_boundary(sim_time_s, hardware) -> tuple[int, int, int]:
    """Capture the physical time, ROS time, and retained warmup offset."""
    clocks = {(robot.ros_clock_ns, robot.ros_warmup_offset_ns) for robot in hardware.values()}
    if len(clocks) != 1:
        raise ValueError("Hardware robots disagree on the ROS clock or warmup offset")
    ros_ns, warmup_ns = clocks.pop()
    return round(sim_time_s * 1e9), ros_ns, warmup_ns


def clock_end(start, sim_time_s, hardware) -> dict:
    physical_ns, ros_ns, warmup_ns = clock_boundary(sim_time_s, hardware)
    physical_start_ns, ros_start_ns, warmup_start_ns = start
    if warmup_ns != warmup_start_ns or ros_ns - ros_start_ns != physical_ns - physical_start_ns:
        raise ValueError("ROS and physical clock spans differ after warmup")
    return {"physical_end_ns": physical_ns, "ros_clock_end_ns": ros_ns}


class WatchdogEvidence:
    def __init__(self):
        self.streak_steps = 0
        self.max_streak_steps = 0

    def step(self, robot, *, enabled: bool) -> None:
        watchdog_before = robot.watchdog_hold_steps
        robot.before_step(enabled=enabled)
        if enabled and robot.watchdog_hold_steps > watchdog_before:
            self.streak_steps += 1
            self.max_streak_steps = max(self.streak_steps, self.max_streak_steps)
        else:
            self.streak_steps = 0


class RuntimePace:
    """Measure only ticks that advanced physics, including their pacing sleep."""

    def __init__(self, state_hz, *, debug, stamped):
        from efc_arena.core.contracts.control import COMMAND_TIMEOUT_S

        self.state_hz, self.debug, self.stamped = state_hz, debug, stamped
        self.timeout = COMMAND_TIMEOUT_S
        self.sim_s = self.wall_s = self.window_sim = self.window_wall = 0.
        self.slowest = None
        self.overdue = 0

    def tick(self, sim_s, wall_s, *, final=False):
        if sim_s > 0:
            self.sim_s += sim_s
            self.wall_s += wall_s
            self.window_sim += sim_s
            self.window_wall += wall_s
        if self.window_wall and (self.window_wall >= 1 or final):
            factor = self.window_sim / self.window_wall
            self.slowest = factor if self.slowest is None else min(self.slowest, factor)
            if self.stamped and not self.debug and factor * self.state_hz * self.timeout <= 1:
                self.overdue += 1
            self.window_sim = self.window_wall = 0.

    def snapshot(self):
        return {
            "command_deadline_s": self.timeout, "command_clock": "simulation" if self.debug else "wall",
            "active_wall_s": self.wall_s, "active_sim_s": self.sim_s,
            "realtime_factor": self.sim_s / self.wall_s if self.wall_s else None,
            "slowest_window_factor": self.slowest,
            "min_realtime_factor_for_stamped_commands": (
                1 / (self.state_hz * self.timeout) if self.stamped and not self.debug else None
            ),
            "state_deadline_risk_windows": self.overdue,
        }


def health(match, hardware, physical, watchdog, status, *, rgbd: bool, zero=None, perception="geometric") -> dict:
    result = {}
    for name, robot in hardware.items():
        result[name] = {
            "control_path": "hardware", "connected": robot.connected,
            "status": status(name),
            "perception": perception, "localization": "ground_truth" if perception == "geometric" else "none",
            "rgbd": rgbd,
            "command_count": robot.command_count,
            "state_count": robot.state_count, "rgbd_count": robot.camera_count,
            "observation_count": robot.observation_count,
            "invalid_command_count": robot.invalid_command_count,
            "stale_command_count": robot.stale_command_count,
            "last_queued_state_stamp_ns": robot.last_state_stamp_ns,
            "enabled_steps": robot.applied_command_steps + robot.watchdog_hold_steps,
            "applied_command_steps": robot.applied_command_steps,
            "watchdog_hold_steps": robot.watchdog_hold_steps,
            "referee_hold_steps": robot.referee_hold_steps,
            "max_watchdog_streak_steps": watchdog[name].max_streak_steps,
            "legacy_skill_gateway": False, "simulator_skill_fallback_count": 0,
            "hardware_diagnostics": robot.diagnostics(),
        }
        if result[name]["hardware_diagnostics"].get("referee_balance"):
            result[name]["restricted_steps"] = robot.restricted_steps
            result[name]["referee_balance_applied_steps"] = robot.referee_balance_applied_steps
    for name, row in result.items():
        spec = match.engine.robot(name)
        row.update(
            robot_id=spec.robot_id, team_id=TEAM_NUMBERS[spec.team_id - 1], player_id=spec.player_id,
            can_act=match.engine.can_act(name), **physical[name],
        )
        if zero is not None:
            commands, invalid = zero[name]
            row["commands_during_play"] = row["command_count"] - commands
            row["invalid_commands_before_play"] = invalid
            row["invalid_commands_during_play"] = row["invalid_command_count"] - invalid
            row["warnings"] = [reason for reason, observed in (
                ("disconnected", not row["connected"]),
                ("invalid_before_play", invalid),
                ("invalid_during_play", row["invalid_commands_during_play"]),
                ("no_applied_commands", row["enabled_steps"] and not row["applied_command_steps"]),
                ("long_watchdog_hold", row["max_watchdog_streak_steps"] * match.dt_s >= 1.0),
            ) if observed]
    return result


def read_gc_routes(path: Path, endpoints: Path, names):
    """Load external GC routes bound to this match's hardware endpoints."""
    try:
        data = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    if (not isinstance(data, dict) or data.get("schema") != 1
            or not isinstance(data.get("run_id"), str) or not data["run_id"]
            or data.get("endpoints_sha256") != hashlib.sha256(endpoints.read_bytes()).hexdigest()
            or not isinstance(data.get("targets"), dict)
            or set(data["targets"]) != set(names)
            or not isinstance(data.get("team_interfaces"), dict)
            or set(data["team_interfaces"]) != set(map(str, TEAM_NUMBERS))):
        raise ValueError("GC network does not identify the current hardware endpoints")
    targets = tuple(str(IPv4Address(value)) for value in data["targets"].values())
    interfaces = {int(team): str(IPv4Address(value)) for team, value in data["team_interfaces"].items()}
    # Two endpoint-only sides may return via the same GC container interface.
    # The match orchestrator must opt in; distinct robot routes are still required.
    shared = data.get("shared_gc_interface", False)
    interface_addresses = set(interfaces.values())
    if type(shared) is not bool or shared != (len(interface_addresses) == 1):
        raise ValueError("GC team interfaces must be distinct unless explicitly shared")
    addresses = (*targets, *interface_addresses)
    if len(set(addresses)) != len(addresses) or any(
            not IPv4Address(ip).is_private or IPv4Address(ip).is_loopback or IPv4Address(ip).is_unspecified
            for ip in addresses):
        raise ValueError("Expected distinct private GC and robot addresses")
    return data["run_id"], targets, interfaces


def gc_network_options(targets, team_interfaces):
    direct, interfaces = [], {}
    for value in targets or ():
        try:
            address = ip_address(value)
        except ValueError as exc:
            raise ValueError("--gc-target requires an IP address; official GameController uses UDP port 3838") from exc
        if address.is_unspecified or "%" in value:
            raise ValueError("--gc-target requires a numeric destination address without a scope")
        direct.append(str(address))
    for value in team_interfaces or ():
        team, sep, host = value.partition("=")
        if not sep or team not in {str(number) for number in TEAM_NUMBERS} or int(team) in interfaces:
            raise ValueError(f"--gc-team-interface requires a unique TEAM_ID=IPv4 for teams {TEAM_NUMBERS}")
        address = IPv4Address(host)
        if address.is_unspecified or address.is_multicast:
            raise ValueError("--gc-team-interface requires an IPv4 interface address")
        interfaces[int(team)] = str(address)
    return tuple(direct), interfaces


def parse_gc_command(value: str) -> tuple[str, ...]:
    try:
        argv = json.loads(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("--gc-command requires a JSON array of arguments") from exc
    if (not isinstance(argv, list) or not argv or not all(isinstance(arg, str) and "\0" not in arg for arg in argv)
            or not argv[0]):
        raise argparse.ArgumentTypeError("--gc-command requires a nonempty executable and string arguments")
    return tuple(argv)


def validate_replay_options(debug, replay_from, replay_time):
    if (replay_from is None) != (replay_time is None):
        raise ValueError("--replay-from and --replay-time must be used together")
    if replay_from is not None and not debug:
        raise ValueError("Replay restore requires --debug")
    if replay_time is not None and (not math.isfinite(replay_time) or replay_time < 0):
        raise ValueError("--replay-time must be finite and nonnegative")


def result_artifacts(root: Path) -> dict[str, str]:
    entries = {
        "summary": "match.json", "scene": "scene.json", "physical_events": "physical_events.jsonl",
        "analysis": "analysis.json.gz", "replay_manifest": "manifest.json",
        "replay_events": "events.jsonl", "replay_commands": "commands.jsonl",
    }
    artifacts = {kind: ref for kind, ref in entries.items() if (root / ref).is_file()}
    if "replay_manifest" in artifacts:
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
        artifacts.update({f"replay_frames_{i}": ref for i, ref in enumerate(manifest["chunks"])})
    return artifacts


def run(args: argparse.Namespace) -> int:
    if args.referee_balance and not args.motor_envelope:
        raise ValueError("--referee-balance requires --motor-envelope")
    debug_telemetry = getattr(args, "debug_telemetry", False)
    debug = getattr(args, "debug", False)
    official_gc = getattr(args, "official_gc", False)
    if official_gc and (debug or debug_telemetry):
        raise ValueError("--official-gc cannot be combined with --debug or --debug-telemetry")
    validate_replay_options(debug, getattr(args, "replay_from", None), getattr(args, "replay_time", None))
    sim_root = args.sim_root.resolve()
    if not (sim_root / "efc_arena/core").is_dir():
        raise ValueError("Choose the simulator checkout with --sim-root")
    sys.path.insert(0, str(sim_root))
    os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
    from efc_arena.server.match_control import MatchCancelled, MatchControl

    args.out = args.out.resolve()
    control = MatchControl.from_environment()
    auto_start = control is None
    with ExitStack() as stack:
        if auto_start:
            # A direct host uses the same attempt and result without a control socket.
            attempt = secrets.token_hex(16)
            control = MatchControl(args.out, attempt, attempt, secrets.token_hex(32))
        else:
            stack.enter_context(control)
        args.out.mkdir(parents=True, exist_ok=False)
        try:
            run_match(args, sim_root, control, auto_start=auto_start)
            control.check_cancelled()
            artifacts = result_artifacts(args.out)
            result = control.finish(root=args.out, artifacts=artifacts)
            return 0 if result["state"] == "finished" else 130
        except (MatchCancelled, KeyboardInterrupt) as exc:
            control.cancelled(str(exc) or "Arena interrupted", root=args.out, artifacts=result_artifacts(args.out))
            return 130
        except Exception as exc:
            control.fail(str(exc) or type(exc).__name__, root=args.out, artifacts=result_artifacts(args.out))
            raise
        finally:
            # The supervisor may never poll again after the result is sealed.
            write_json(args.out / "match_status.json", control.status())


def _lineup(args):
    bodies = getattr(args, "robot_bodies", None)
    if bodies is None:
        blue, red = getattr(args, "blue_players", None), getattr(args, "red_players", None)
        blue, red = 5 if blue is None else blue, 5 if red is None else red
        seats = hardware_seats(blue, red)
    else:
        seats, blue, red = hardware_body_roster(bodies)
    opening_team = args.opening_team if blue and red else 1 if blue else 2
    return seats, blue, red, opening_team


def _match_setup(args, sim_root, seats, blue, red, opening_team):
    from efc_arena.core.contracts.control import validate_command_cadence
    from efc_arena.server.analysis_assets import load_analysis_plugin, parse_analysis_json
    from efc_arena.server.app import MatchConfig, RobotSetup, kickoff_pose

    args.halves = getattr(args, "halves", None) or (2 if getattr(args, "official_gc", False) else 1)
    if args.halves == 2 and not (blue and red):
        raise ValueError("Two halves require players on both sides")
    args.perception = getattr(args, "perception", "geometric")
    if args.perception == "vision":
        if not args.rgbd or args.observation_hz is not None:
            raise ValueError("vision requires --rgbd and forbids --observation-hz")
        args.observation_hz = 0.0
    elif args.observation_hz is None:
        args.observation_hz = 15.0
    validate_command_cadence(args.state_hz, referee_balance=args.referee_balance)
    bodies = getattr(args, "robot_bodies", None)
    body_by_seat = bodies if bodies is not None else dict.fromkeys(
        (name for name, _, _ in seats), LEGACY_BODY_ID,
    )
    analysis_plugin = None
    if (selection := getattr(args, "analysis", None)) is not None:
        analysis_plugin = load_analysis_plugin(sim_root, parse_analysis_json(selection), body_by_seat)
    assets = resolve_robot_bodies(sim_root, body_by_seat)

    def actuator_metadata(asset):
        enabled = args.motor_envelope and asset.motor_envelope_factory is not None
        return {
            "motor_envelope": enabled,
            "actuator_contract": asset.motor_envelope_contract if enabled else None,
            "actuator_curve": asset.motor_envelope_curve if enabled else None,
            **({"referee_balance": True} if args.referee_balance else {}),
        }

    seat_actuators = {name: actuator_metadata(asset) for name, asset in assets.items()}
    # The two fields have the same dimensions and share a kickoff formation.
    roster = tuple(
        RobotSetup(name, team, kickoff_pose(player, team, opening_team, five=True,
                                           lineup_size=(blue, red)[team - 1]), player_id=player)
        for name, team, player in seats
    )
    config = MatchConfig(
        pitch=getattr(args, "field", DEFAULT_FIELD), robots=roster, duration_s=args.duration,
        analysis_plugin=analysis_plugin, halves=args.halves,
        referee_controls=False, opening_team=opening_team, five_a_side_formation=True, gc_team_numbers=TEAM_NUMBERS,
    )
    return assets, seat_actuators, config


def _seat_description(match, name, args, actuator):
    from efc_arena.core.hardware.descriptor import describe_hardware

    return describe_hardware(
        match.scene.plant(name), control_step_s=match.dt_s, state_hz=args.state_hz,
        observation_hz=args.observation_hz, rgbd_hz=args.rgbd_hz if args.rgbd else None,
        rgbd_wall_clock=args.rgbd, motor_envelope=actuator["motor_envelope"],
        referee_balance=args.referee_balance,
    )


def describe_match(sim_root, options):
    """Compile the same lineup and sensors as run_match without opening any services."""
    from efc_arena.core.hardware.virtual import configure_virtual_hardware
    from efc_arena.server.app import CompiledMatch

    args = _match_parser().parse_args(options)
    assets, actuators, config = _match_setup(args, sim_root, *_lineup(args))
    match = CompiledMatch(assets, config, configure_robot_spec=configure_virtual_hardware)
    try:
        return {name: _seat_description(match, name, args, actuator) for name, actuator in actuators.items()}
    finally:
        match.close_scene()


def run_match(args, sim_root, control, *, auto_start: bool = False) -> None:
    observation_workers = getattr(args, "observation_workers", 0)
    async_send = getattr(args, "async_send", False)
    debug = getattr(args, "debug", False)
    debug_telemetry = debug or getattr(args, "debug_telemetry", False)
    official_gc = getattr(args, "official_gc", False)
    gc_bin = getattr(args, "gc_bin", None)
    gc_command = getattr(args, "gc_command", None)
    gc_targets = getattr(args, "gc_target", None)
    gc_routes = args.gc_routes
    routes_pending = gc_routes is not None
    pitch = getattr(args, "field", DEFAULT_FIELD)
    hardware_bind = getattr(args, "hardware_bind", "127.0.0.1")
    seats, blue, red, opening_team = _lineup(args)
    bodies = getattr(args, "robot_bodies", None)
    if official_gc and not (blue and red):
        raise ValueError("--official-gc requires both blue and red rosters")
    identity_dir = getattr(args, "identity_dir", None)
    if bodies is not None and identity_dir is None:
        raise ValueError("--robot-bodies requires --identity-dir")
    seat_options = None
    if identity_dir is not None:
        from seat_identity import server_options

        seat_options = server_options(identity_dir, [robot_id for robot_id, _, _ in seats])
    direct_targets, team_interfaces = gc_network_options(
        gc_targets, getattr(args, "gc_team_interface", None),
    )
    if debug and (gc_routes is not None or not ip_address(hardware_bind).is_loopback
                  or any(not ip_address(ip).is_loopback for ip in (*direct_targets, *team_interfaces.values()))):
        raise ValueError("--debug requires loopback robot and GameController connections")
    from efc_arena.core.contracts import MatchPhase
    from efc_arena.core.hardware.geometric import GeometricObserver
    from efc_arena.core.hardware.virtual import VirtualHardware, configure_virtual_hardware
    from efc_arena.server.app import MatchHost
    from efc_arena.core.field import geometric_pitch_features

    assets, seat_actuators, config = _match_setup(args, sim_root, seats, blue, red, opening_team)
    geometric = args.perception == "geometric"
    if not geometric:
        observation_workers = 0
    match_actuators = (next(iter(seat_actuators.values())) if bodies is None else
                       {"referee_balance": args.referee_balance})
    results = {
        "schema_version": 2, "match_mode": "hardware_only", "run_id": args.out.name,
        "intended_duration_s": args.duration * args.halves, "halves": args.halves,
        "half_duration_s": args.duration,
        "official_gc": official_gc,
        "hardware_bind": hardware_bind, "pitch": pitch, "phase": "boot", "complete": False,
        "team_numbers": TEAM_NUMBERS, "opening_team": opening_team,
        "roster": {"blue": blue, "red": red} if bodies is None else bodies,
        "perception": args.perception, "localization": "ground_truth" if geometric else "none", "rgbd": args.rgbd,
        "observation_hz": args.observation_hz, "state_hz": args.state_hz,
        "observation_workers": observation_workers, "async_send": async_send,
        "rgbd_hz": args.rgbd_hz if args.rgbd else None,
        "control_step_ns": None,
        "physical_start_ns": None, "physical_end_ns": None,
        "ros_clock_start_ns": None, "ros_clock_end_ns": None, "ros_clock_warmup_offset_ns": None,
        "wall_start_utc": None, "wall_end_utc": None,
        **match_actuators,
    }
    write_json(args.out / "match.json", results)
    roster = config.robots
    names = frozenset(robot.robot_id for robot in roster)
    control.prepare({
        "runtime": "robot", "pitch": pitch, "duration_s": args.duration,
        "players_per_team": max(blue, red), "roster": results["roster"],
        "halves": args.halves, "referee": (
            "manual" if official_gc else "automatic"
        ),
        "opening_team_id": TEAM_NUMBERS[opening_team - 1],
        "perception": results["perception"], "rgbd": args.rgbd, **match_actuators,
    })
    control.check_cancelled()

    started = time.monotonic()
    physical = {
        s.robot_id: {"path_m": 0.0, "max_displacement_m": 0.0, "ball_contact_steps": 0, "down_s": 0.0}
        for s in roster
    }
    hardware = {}
    watchdog = {name: WatchdogEvidence() for name in names}
    verified_connections = {}
    match, zero, match_start = None, None, None
    last_tick_wall_utc = None
    kickoff_gate_time = None
    control_paused = False
    command_epoch = None

    def command_clock():
        # Warmup remains wall-clock driven. Once debugging starts, waiting at
        # a paused boundary must not age a valid joint target.
        return time.monotonic() if command_epoch is None else command_epoch + match.scene.sim_time

    def clock_paused():
        return match.debug_clock.mode == "paused" if debug else control_paused

    def holding():
        return clock_paused() or (match_start is not None and match.engine.paused)

    def status(name, *, now=None):
        if now is None:
            now = kickoff_gate_time
        robot = hardware[name]
        return robot_status(
            name, robot, match, gc_ready=not routes_pending,
            now=command_clock() if now is None or command_epoch is not None else now,
            rgbd=args.rgbd, geometric=geometric, started=match_start is not None,
            paused=holding() and verified_connections.get(name) == robot.telemetry_connection,
        )

    def capture_health():
        return health(match, hardware, physical, watchdog, status, rgbd=args.rgbd, zero=zero,
                      perception=args.perception)

    def wait_blockers(pending):
        return [f"waiting_for_robot:{name}" for name in pending]

    next_snapshot = 0.0

    def observe_control(blockers=None, *, publish=False):
        nonlocal next_snapshot
        now = command_clock()
        states = {name: status(name, now=now) for name in hardware}
        if debug and blockers is None and match_start is not None:
            blockers = wait_blockers(name for name, state in states.items() if state not in ("ready", "active"))
        control.observe_match(
            match, connected={name: robot.connected for name, robot in hardware.items()}, blockers=blockers,
            paused=clock_paused() if debug else None, statuses=states,
        )
        now = time.monotonic()
        if publish or now >= next_snapshot:
            write_json(args.out / "match_status.json", control.status())
            next_snapshot = now + .2

    try:
        with ExitStack() as stack:
            match = MatchHost(
                assets, replace(config,
                    record=args.out, record_analysis=True, port=args.view_port,
                    debug_telemetry=debug_telemetry, official_gc=official_gc,
                    gc_command=gc_command,
                    **({"debug_clock": True} if debug else {}),
                    **({"gc_binary": gc_bin} if gc_bin is not None else {}),
                ), configure_robot_spec=configure_virtual_hardware,
            )
            stack.callback(match.stop)
            if match.gateways or match.pilots:
                raise RuntimeError("Hardware-only match must not have a simulator control gateway")
            if (replay_from := getattr(args, "replay_from", None)) is not None:
                from efc_arena.server.playtest_replay import restore_replay_scene

                results["replay_origin"] = restore_replay_scene(match, replay_from, args.replay_time)
                write_json(args.out / "match.json", results)
            results["control_step_ns"] = round(match.dt_s * 1e9)
            rgbd_renderer = None
            rgbd_capture_batch = nullcontext
            if args.rgbd:
                from efc_arena.server.rgbd import create_rgbd_renderer

                rgbd_renderer = create_rgbd_renderer(match.scene, match.view_dimensions.to_payload(), match.config.teams)
                stack.callback(rgbd_renderer.close)
                rgbd_capture_batch = rgbd_renderer.capture_batch
                match.external_sensor_scope = rgbd_capture_batch
            observation_pipeline = None
            if observation_workers:
                from efc_arena.core.hardware.observation_pipeline import ObservationPipeline

                observation_pipeline = ObservationPipeline(match.scene.model, workers=observation_workers)
                stack.callback(observation_pipeline.close)
            observation_data = (lambda: match.scene.data) if observation_pipeline is not None else None
            send_worker = None
            if async_send:
                from efc_arena.core.hardware.transport import HardwareSendWorker

                send_worker = HardwareSendWorker()
                stack.callback(send_worker.close)
            log = stack.enter_context((args.out / "physical_events.jsonl").open("x", buffering=1, encoding="utf-8"))

            def event(kind, **fields):
                data = {
                    "kind": kind, "game_clock_s": match.engine.clock_s,
                    "sim_time_s": match.scene.sim_time, "half": match.engine.half, **fields,
                }
                log.write(json.dumps(data, allow_nan=False, separators=(",", ":")) + "\n")

            def removal_generation(name: str) -> int | None:
                engine = match.engine
                if (match_start is not None and engine.phase is MatchPhase.PLAY
                        and not engine.paused and name not in engine.penalties):
                    return engine.generation
                return None

            pitch_features = geometric_pitch_features(match.view_dimensions, model=match.scene.model) if geometric else None
            for index, name in enumerate(sorted(names)):
                robot = VirtualHardware(
                    match.scene.plant(name), host=hardware_bind, port=0,
                    team_id=match.config.teams[name],
                    state_hz=args.state_hz, camera_hz=args.observation_hz,
                    rgbd=args.rgbd, observer=GeometricObserver(match.scene, name, **pitch_features) if geometric else None,
                    sensor_data=match.scene.forwarded_sensor_data,
                    observation_phase_s=index / (len(names) * args.observation_hz) if geometric else 0.0,
                    rgbd_hz=args.rgbd_hz if args.rgbd else None,
                    rgbd_renderer=rgbd_renderer,
                    observation_pipeline=observation_pipeline,
                    observation_data=observation_data,
                    observation_match_generation=lambda: match.engine.generation,
                    blue_defends=lambda: match.engine.blue_defends,
                    send_worker=send_worker,
                    motor_envelope=seat_actuators[name]["motor_envelope"],
                    referee_balance=args.referee_balance,
                    request_removal=lambda name=name: match.request_removal(name),
                    removal_match_generation=lambda name=name: removal_generation(name),
                    recovery_attempts=True,
                    **({"command_clock": command_clock} if debug else {}),
                    **(seat_options[name] if seat_options is not None else {}),
                )
                stack.callback(robot.close)
                hardware[name] = robot
                match.external_motion[name] = (
                    lambda name=name, robot=robot: watchdog[name].step(robot, enabled=match.engine.can_act(name))
                )
                match.external_sensors[name] = robot.after_step
                match.external_observations[name] = lambda robot=robot: robot.published_observation
                match.external_status[name] = lambda name=name: status(name)
                match.external_get_up[name] = robot.get_up_in_progress
                if debug_telemetry:
                    match.external_telemetry[name] = lambda robot=robot: robot.telemetry_connection
            info = {}
            for name, robot in hardware.items():
                host, port = robot.address
                spec = match.engine.robot(name)
                team, player = spec.team_id, spec.player_id
                info[name] = dict(
                    host=host, port=port, team=team, team_number=TEAM_NUMBERS[team - 1], player=player,
                    perception=args.perception, rgbd=args.rgbd, command_clock="simulation" if debug else "wall",
                    **seat_actuators[name],
                    hardware=_seat_description(match, name, args, seat_actuators[name]),
                )
                if bodies is not None:
                    asset = match.scene.plant(name).asset
                    info[name].update(body_id=asset.key, joint_names=asset.profile.actuator_names)
                if identity_dir is not None:
                    info[name]["transport"] = "mtls"
            endpoints = args.out / "hardware_endpoints.json"
            if not routes_pending:
                (match.official_gc or match.engine).configure_network(
                    targets=direct_targets or ("127.0.0.1",), team_interfaces=team_interfaces,
                )
            if args.view or debug_telemetry or official_gc:
                match.enable_3d()
                match.start()
                view_path = args.out / "view.json"
                view = {
                    "watch_url": match.console.watch_access_url,
                    "referee_url": match.console.referee_url,
                }
                if official_gc:
                    view["official_gc_url"] = match.console.official_gc_url
                if debug:
                    view["clock_url"] = match.console.url + "api/playtest/clock"
                    view["telemetry_url"] = match.console.url + "api/referee/telemetry"
                write_private_json(view_path, view, stack)
                print(f"Private match links: {view_path}", flush=True)
                if debug_telemetry:
                    credentials = args.out / "debug_telemetry.json"
                    write_private_json(credentials, match.debug_telemetry.hardware_credentials(
                        match.console.url + "api/debug/telemetry",
                    ), stack)
                    print(f"Debug telemetry credentials (private): {credentials}", flush=True)

            truth = None
            if args.truth:
                from efc_arena.core.privileged import TruthServer, capture_truth

                truth = TruthServer()
                host, port, token = truth.start()
                stack.callback(truth.stop)
                write_private_json(args.out / "spectator.json", dict(host=host, port=port, token=token), stack)

            # Endpoint publication is the trigger for launching seat programs.
            # Their scene and private debug credentials must already exist.
            write_json(endpoints, info)
            print(f"Hardware listeners ready: {endpoints}", flush=True)

            def game_control():
                if match.engine.gc_error is not None:
                    raise RuntimeError(f"Official GameController unavailable: {match.engine.gc_error}")
                if args.referee_balance and match_start is not None:
                    for name, robot in hardware.items():
                        robot.set_referee_permission(enabled=not control_paused and match.engine.can_act(name))

            def poll_frozen_hardware(now=None):
                with match.scene.sensor_batch(), rgbd_capture_batch(now):
                    poll_paused_hardware(
                        hardware, verified_connections, rgbd=args.rgbd, debug=debug, command_clock=command_clock,
                    )

            warmup_started = time.monotonic()
            deadline = warmup_started + args.warmup_timeout
            next_warm_log = 0.0
            next_readiness = 0.0

            def configure_external_gc():
                nonlocal routes_pending
                if not routes_pending:
                    return
                network = read_gc_routes(gc_routes, endpoints, names)
                if network is None:
                    return
                run_id, targets, interfaces = network
                (match.official_gc or match.engine).configure_network(targets=targets, team_interfaces=interfaces)
                results["fleet_run_id"] = run_id
                routes_pending = False

            def refresh_readiness():
                if not holding():
                    now = command_clock()
                    for name, robot in hardware.items():
                        if robot.command_available(now=now):
                            verified_connections[name] = robot.telemetry_connection

            def pause():
                nonlocal control_paused
                if debug:
                    result = match.debug_clock.command("pause")
                    return [] if result.accepted else [result.reason]
                control_paused = True

            def resume():
                nonlocal control_paused
                refresh_readiness()
                now = time.monotonic()
                pending = [name for name in hardware if status(name, now=now) not in ("ready", "active")]
                if pending:
                    return wait_blockers(pending)
                if debug:
                    result = match.debug_clock.command("resume")
                    return [] if result.accepted else [result.reason]
                control_paused = False
                return []

            hardware_started = False

            def kickoff():
                nonlocal kickoff_gate_time, kickoff_status, hardware_started, command_epoch
                # Draining results can outlast a command deadline. Check again
                # at the tick boundary whether every robot can still start.
                drain_start = time.monotonic()
                for robot in hardware.values():
                    robot.flush_observations()
                drain_s = time.monotonic() - drain_start
                configure_external_gc()
                for robot in hardware.values():
                    robot.poll_warmup_commands()
                kickoff_gate_time = time.monotonic()
                try:
                    if kickoff_gate_time >= deadline:
                        raise RuntimeError("Warmup timed out during final hardware checks")
                    kickoff_status = {name: status(name) for name in hardware}
                    pending = match.try_start_hardware_match()
                finally:
                    kickoff_gate_time = None
                if pending:
                    event("kickoff_deferred", pending_hardware=pending, observation_drain_s=drain_s)
                    return wait_blockers(pending)
                verified_connections.update((name, robot.telemetry_connection) for name, robot in hardware.items())
                if debug:
                    command_epoch = time.monotonic()
                hardware_started = True
                return []

            while True:
                now = time.monotonic()
                if now >= next_readiness:
                    configure_external_gc()
                    next_readiness = now + .2
                game_control()
                with match.scene.sensor_batch(), rgbd_capture_batch(now):
                    for robot in hardware.values():
                        robot.warmup(clock_s=now - warmup_started)
                match.tick()
                now = time.monotonic()
                kickoff_status = {name: status(name, now=now) for name in hardware}
                pending = [name for name, state in kickoff_status.items() if state != "ready"]
                observe_control(wait_blockers(pending))
                control.poll(start=kickoff, pause=pause, resume=resume, auto_start=auto_start)
                if hardware_started:
                    observe_control([], publish=True)
                    break
                if now >= deadline:
                    waiting = f"pending hardware={pending}" if pending else "waiting for Match start"
                    raise RuntimeError(f"Warmup timed out: {waiting}")
                if now >= next_warm_log:
                    event("warmup", pending_hardware=pending, robots=capture_health())
                    next_warm_log = now + 5.0
                time.sleep(.01)

            if official_gc:
                print(f"All {len(roster)} robots ready. Waiting for Ready in the official GameController.", flush=True)
                event("waiting_for_referee", robots=capture_health())
                while match.engine.phase is MatchPhase.INITIAL:
                    now = time.monotonic()
                    control.poll(start=kickoff, pause=pause, resume=resume)
                    if now >= next_readiness:
                        refresh_readiness()
                        next_readiness = now + .2
                    game_control()
                    if control_paused:
                        poll_frozen_hardware(now)
                    else:
                        with match.scene.sensor_batch(), rgbd_capture_batch(now):
                            for robot in hardware.values():
                                robot.warmup(clock_s=now - warmup_started)
                    # Ready can itself unfreeze the runner. Process the action
                    # without ticking so every robot retains the same ROS offset
                    # before the first physical interval.
                    kickoff_gate_time = time.monotonic()
                    try:
                        kickoff_status = {name: status(name) for name in hardware}
                        match.official_gc.apply_operator_action()
                        if match.engine.phase is not MatchPhase.INITIAL:
                            verified_connections.update(
                                (name, hardware[name].telemetry_connection)
                                for name, state in kickoff_status.items() if state == "ready"
                            )
                    finally:
                        kickoff_gate_time = None
                    observe_control()
                    if match.engine.phase is MatchPhase.INITIAL:
                        time.sleep(.01)

            zero = {name: (robot.command_count, robot.invalid_command_count) for name, robot in hardware.items()}
            pace = RuntimePace(args.state_hz, debug=debug, stamped=args.referee_balance)
            origin = {setup.robot_id: setup.pose.as_tuple()[:2] for setup in roster}
            if "replay_origin" in results:
                origin = {name: plant.body_position()[:2] for name, plant in match.scene.plants.items()}
            last_pose = dict(origin)
            # Referee relocations must not be counted as walking.
            reset_counts = {name: plant.reset_count for name, plant in match.scene.plants.items()}
            touches = Counter()
            next_health = match.scene.sim_time + 1.0
            referee_calls = Counter()
            match_start = clock_boundary(match.scene.sim_time, hardware)
            start_bounds = dict(zip(
                ("physical_start_ns", "ros_clock_start_ns", "ros_clock_warmup_offset_ns"),
                match_start,
            ))
            start_bounds["wall_start_utc"] = datetime.now(UTC).isoformat()
            results.update(phase=match.engine.phase.value, started=True, **start_bounds)
            write_json(args.out / "match.json", results)
            if not official_gc:
                print(f"All {len(roster)} robots ready. Starting {args.halves} × {args.duration:g} sim seconds.", flush=True)
            game_control()
            start_health = capture_health()
            if args.referee_balance:
                # The successful kickoff gate verified readiness before restricted robots invalidated warmup commands.
                for name, row in start_health.items():
                    row["ready_at_kickoff"] = kickoff_status[name] == "ready"
            event("start", **start_bounds, robots=start_health)
            while not match.engine.match_complete:
                tick_start = time.monotonic()
                control.poll(start=kickoff, pause=pause, resume=resume)
                if holding():
                    poll_frozen_hardware()
                if tick_start >= next_readiness:
                    refresh_readiness()
                    next_readiness = tick_start + .2
                if control_paused:
                    match.tick(control_paused=True)
                    game_control()
                    observe_control()
                    time.sleep(max(0.0, match.dt_s - (time.monotonic() - tick_start)))
                    continue
                sim_time_before = match.scene.sim_time
                deliveries = {}
                report = match.tick()
                advanced_s = match.scene.sim_time - sim_time_before
                last_tick_wall_utc = datetime.now(UTC).isoformat()
                game_control()
                observe_control()
                if truth is not None:
                    truth.publish(capture_truth(
                        match.scene, generation=match.engine.generation,
                        player_numbers=match.player_numbers,
                    ))
                for name, at in match.touches:
                    touches[name] += 1
                    deliveries[name] = at
                call = report.referee_call
                if call is not None:
                    referee_calls[call.kind] += 1
                    event("referee", call=call.to_payload(), score=list(report.score))
                for recovery in match.recovery_events:
                    event(recovery["kind"], call=recovery)
                for name, plant in match.scene.plants.items():
                    x, y, _ = plant.body_position()
                    state = physical[name]
                    if reset_counts[name] == plant.reset_count:
                        state["path_m"] += math.dist(last_pose[name], (x, y))
                        state["max_displacement_m"] = max(
                            state["max_displacement_m"], math.dist(origin[name], (x, y)),
                        )
                    else:
                        origin[name] = (x, y)
                        reset_counts[name] = plant.reset_count
                    last_pose[name] = (x, y)
                    state["ball_contact_steps"] = touches[name]
                    if advanced_s > 0 and plant.read_proprio().upright_cos < .55:
                        state["down_s"] += advanced_s
                if deliveries:
                    event("touch", last_touches=deliveries)
                time.sleep(max(0.0, match.dt_s - (time.monotonic() - tick_start)))
                pace.tick(advanced_s, time.monotonic() - tick_start, final=match.engine.match_complete)
                if match.scene.sim_time >= next_health or match.engine.match_complete:
                    refresh_readiness()
                    event("health", phase=report.phase.value, score=list(report.score),
                          frame=report.frame_index, robots=capture_health(), timing=pace.snapshot())
                    next_health = match.scene.sim_time + 1.0
            control.check_cancelled()
            # Publish the last GC tick before releasing hardware. Controllers
            # can exit on EOF while the recording is still being sealed.
            write_json(args.out / "match_status.json", control.status())
            for robot in hardware.values():
                robot.flush_observations()
                robot.flush_transport()
            if send_worker is not None and not send_worker.drain(timeout=0.25):
                raise RuntimeError("hardware send worker did not finish its final flush")
            end_bounds = clock_end(match_start, match.scene.sim_time, hardware)
            end_bounds["wall_end_utc"] = last_tick_wall_utc
            results.update(end_bounds)
            results["referee_calls"] = dict(referee_calls)
            results["timing"] = pace.snapshot()
            results["robots"] = capture_health()
            event("finish", score=list(match.engine.score), complete=True, **end_bounds)
        results["complete"] = True
        print(f"Finished {results['run_id']}: {match.engine.score}; complete={results['complete']}", flush=True)
    except (Exception, KeyboardInterrupt) as error:
        results["error"] = str(error) or type(error).__name__
        raise
    finally:
        if match is not None:
            results.update(
                phase=match.engine.phase.value, half=match.engine.half, score=list(match.engine.score),
                sim_time_s=match.scene.sim_time, game_clock_s=match.engine.clock_s,
                frames=match.runner.frame_count, batch_pd_substeps=match.scene.batch_pd_substeps,
            )
            if "robots" not in results:
                results["robots"] = capture_health()
            if match_start is not None and results["ros_clock_end_ns"] is None:
                try:
                    results.update(clock_end(match_start, match.scene.sim_time, hardware),
                                   wall_end_utc=last_tick_wall_utc)
                except ValueError as clock_error:
                    results["clock_error"] = str(clock_error)
        results["wall_time_s"] = time.monotonic() - started
        write_json(args.out / "match.json", results)


def _match_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--duration", type=float, default=900.0,
                        help="simulated seconds per half")
    parser.add_argument("--halves", type=int, choices=(1, 2), help="default: automatic 1, manual 2")
    parser.add_argument("--field", choices=HARDWARE_FIELDS, default=DEFAULT_FIELD, help="field preset")
    parser.add_argument("--blue-players", type=int, metavar=f"0–{HARDWARE_TEAM_LIMIT}",
                        help="blue seats for the legacy preset (default: 5)")
    parser.add_argument("--red-players", type=int, metavar=f"0–{HARDWARE_TEAM_LIMIT}",
                        help="red seats for the legacy preset (default: 5)")
    parser.add_argument("--robot-bodies", type=parse_robot_bodies, metavar="JSON",
                        help="body ID by seat, as emitted by the match configuration launcher")
    parser.add_argument("--analysis", type=parse_analysis, metavar="JSON",
                        help="Workshop analysis selection, as emitted by the match configuration launcher")
    parser.add_argument("--state-hz", type=float, default=100.0)
    parser.add_argument("--perception", choices=("geometric", "vision"), default="geometric")
    parser.add_argument("--rgbd", action="store_true", help="stream RGB and depth; required for vision")
    parser.add_argument("--motor-envelope", action=argparse.BooleanOptionalAction, default=True,
                        help="apply virtual torque-speed limits when the body provides them (default: enabled)")
    parser.add_argument("--referee-balance", action="store_true",
                        help="allow tagged balance commands during referee restrictions (simulation only)")
    parser.add_argument("--observation-hz", type=float, help="geometric observations per second (default: 15)")
    parser.add_argument("--rgbd-hz", type=float, default=0.3,
                        help="per-robot RGB/depth rate with --rgbd (default: 0.3 Hz; minimum: 0.25 Hz)")
    parser.add_argument("--opening-team", type=int, default=1, choices=(1, 2))
    return parser


def main() -> int:
    if os.name == "nt":
        from _windows_process import contain_children

        contain_children()
    parser = _match_parser()
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--sim-root", type=Path, default=Path(__file__).resolve().parents[1],
                        help="simulator checkout (default: the host's own source directory)")
    parser.add_argument("--hardware-bind", type=IPv4Address, default="127.0.0.1", metavar="IPV4",
                        help="local interface for the robot TCP listeners (default: loopback)")
    parser.add_argument("--identity-dir", type=Path, help="private hardware seat credentials")
    parser.add_argument("--warmup-timeout", type=float, default=180.0)
    parser.add_argument("--observation-workers", type=int, default=0, metavar="N",
                        help="parallel geometric observer threads (default: 0, compute synchronously)")
    parser.add_argument("--async-send", action="store_true",
                        help="move hardware robot socket writes and framing to a background thread")
    gc_process = parser.add_mutually_exclusive_group()
    gc_process.add_argument("--gc-bin", type=Path, help="override the official Arena GameController executable")
    gc_process.add_argument("--gc-command", type=parse_gc_command, metavar="JSON_ARGV",
                            help="launch the official GC with an argument array, e.g. Docker attach")
    parser.add_argument("--gc-routes", type=Path, metavar="PATH",
                        help="absolute path to the external GameController route file for this match")
    parser.add_argument("--gc-target", action="append", metavar="IP",
                        help="send official UDP packets to port 3838 on this IP (repeatable)")
    parser.add_argument("--gc-team-interface", action="append", metavar="TEAM_ID=IPV4",
                        help="listen for official team traffic on this interface in the GC network (repeatable)")
    parser.add_argument("--official-gc", action="store_true",
                        help="open the private referee console (default: two halves)")
    parser.add_argument("--truth", action="store_true", help="enable ephemeral host-only privileged stream")
    parser.add_argument("--view", action="store_true", help="serve the read-only local match view during the run")
    parser.add_argument("--debug", action="store_true", help="enable private local clock controls and robot telemetry")
    parser.add_argument("--replay-from", type=Path, help="seed the physical scene from a recorded match directory")
    parser.add_argument("--replay-time", type=float, help="absolute simulation time in the source recording")
    parser.add_argument("--debug-telemetry", action="store_true",
                        help="enable private loopback debug telemetry with per-robot credentials")
    parser.add_argument("--view-port", type=int, default=0, help="local view port (0 selects a free port)")
    args = parser.parse_args()
    for name in ("duration", "warmup_timeout", "state_hz", "observation_hz"):
        value = getattr(args, name)
        if value is not None and (not math.isfinite(value) or value <= 0):
            parser.error(f"--{name.replace('_', '-')} must be finite and positive")
    if args.rgbd and (not math.isfinite(args.rgbd_hz) or args.rgbd_hz < 0.25):
        parser.error("--rgbd-hz must be finite and at least 0.25 with --rgbd")
    if args.observation_workers < 0:
        parser.error("--observation-workers must be nonnegative")
    if args.duration > 32767:
        parser.error("--duration exceeds the signed GameController clock range")
    if not 0 <= args.view_port <= 65535:
        parser.error("--view-port must be in 0..65535")
    if args.hardware_bind.is_unspecified or args.hardware_bind.is_multicast:
        parser.error("--hardware-bind requires a specific local unicast IPv4 address")
    args.hardware_bind = str(args.hardware_bind)
    try:
        if args.robot_bodies is None:
            blue = 5 if args.blue_players is None else args.blue_players
            red = 5 if args.red_players is None else args.red_players
            hardware_seats(blue, red)
        else:
            if args.blue_players is not None or args.red_players is not None:
                raise ValueError("--robot-bodies already specifies the seats; omit --blue-players and --red-players")
            _, blue, red = hardware_body_roster(args.robot_bodies)
            if args.identity_dir is None:
                raise ValueError("--robot-bodies requires --identity-dir")
        gc_network_options(args.gc_target, args.gc_team_interface)
        validate_replay_options(args.debug, args.replay_from, args.replay_time)
    except ValueError as exc:
        parser.error(str(exc))
    if args.gc_routes is not None:
        if not args.gc_routes.is_absolute():
            parser.error("--gc-routes requires an absolute file path")
        if not args.gc_command or args.gc_target or args.gc_team_interface:
            parser.error("--gc-routes requires --gc-command and cannot be combined with static GC routes")
    if args.referee_balance and not args.motor_envelope:
        parser.error("--referee-balance requires --motor-envelope")
    if args.official_gc and (args.debug or args.debug_telemetry):
        parser.error("--official-gc cannot be combined with --debug or --debug-telemetry")
    if args.official_gc and not (blue and red):
        parser.error("--official-gc requires both blue and red rosters")
    signal.signal(signal.SIGTERM, lambda *_: signal.raise_signal(signal.SIGINT))
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
