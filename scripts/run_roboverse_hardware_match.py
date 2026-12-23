#!/usr/bin/env python3
"""Run a RoboVerse match with ten native T2 hardware seats."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import ExitStack
from datetime import UTC, datetime
import json
import math
import os
from pathlib import Path
import signal
import sys
import time

TEAM_NUMBERS = (117, 118)
ROLES = ("goal_keeper", "striker", "striker", "defender", "defender")
RESTARTS = {"throw_in": 4, "goal_kick": 5, "corner": 6}
PENALTY_SUBSTITUTE = 11
RECEIPT_MAX_AGE_S = 5.0


def write_json(path: Path, data) -> None:
    staged = path.with_suffix(path.suffix + ".tmp")
    staged.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    staged.replace(path)


def write_private_json(path: Path, data, stack: ExitStack) -> None:
    staged = path.with_suffix(".tmp")
    fd = os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, allow_nan=False)
        os.link(staged, path)
        stack.callback(path.unlink, missing_ok=True)
    finally:
        staged.unlink()


def referee_packet(match, number: int) -> bytes:
    from robocup_core.arena.game_controller import (
        GCPacket, GCTeamInfo, MAX_PLAYERS, STATE_TO_PHASE, TEAM_OFFSET, TEAM_SIZE, encode_gc_packet,
    )

    engine = match.engine
    lineup = {spec.seat for spec in engine.seats}

    def penalty(side: str, player: int) -> int:
        seat = f"{side}_{player}"
        if seat not in lineup:
            return PENALTY_SUBSTITUTE
        return int(seat in engine.penalties)

    teams = tuple(
        GCTeamInfo(
            team_number=team_number,
            score=engine.score[index],
            penalties=tuple(penalty(side, player) for player in range(1, MAX_PLAYERS + 1)),
        )
        for index, (team_number, side) in enumerate(zip(TEAM_NUMBERS, ("blue", "red")))
    )
    packet = GCPacket(
        packet_number=number % 256,
        players_per_team=5,
        stopped=engine.paused,
        state=next(value for value, phase in STATE_TO_PHASE.items() if phase is engine.phase),
        set_play=RESTARTS.get(engine.set_play, 0),
        kicking_team=255 if engine.set_play_team is None else TEAM_NUMBERS[engine.set_play_team],
        secs_remaining=max(0, math.ceil(match.config.duration_s - engine.clock_s)),
        teams=teams,
    )
    data = bytearray(encode_gc_packet(packet, native_little_endian=True))
    # Each team's color and designated keeper follow the packed native header.
    for color in range(2):
        start = TEAM_OFFSET + TEAM_SIZE * color + 1
        data[start:start + 3] = bytes((color, color, 1))
    return bytes(data)


def fleet_readiness(run_dir: Path, endpoints: Path, expected: dict) -> tuple[dict, set[str]]:
    try:
        fleet = json.loads((run_dir / "fleet.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}, set()
    if fleet.get("endpoints") != str(endpoints):
        raise ValueError("Fleet manifest does not identify this match's hardware endpoints")
    if not isinstance(fleet.get("run_id"), str) or not fleet["run_id"]:
        raise ValueError("Fleet manifest does not have a run ID")
    lineup = {row["name"]: row for row in fleet["seats"]}
    if set(lineup) != expected.keys() or len(lineup) != len(fleet["seats"]):
        raise ValueError("Fleet manifest lineup does not match the hardware lineup")
    domains = {row["domain_id"] for row in lineup.values()}
    if len(domains) != len(lineup) or not all(type(domain) is int and 0 <= domain <= 101 for domain in domains):
        raise ValueError("Fleet manifest must assign a distinct valid ROS domain to each seat")
    accepted = set()
    now = time.time()
    for seat, row in lineup.items():
        local = expected[seat]
        for key, local_key in (
            ("port", "port"), ("role", "role"), ("player", "player"),
            ("team", "team"), ("brain_team", "team_number"),
        ):
            if row[key] != local[local_key]:
                raise ValueError(f"Fleet manifest {seat} {key} does not match the selected hardware endpoint")
        if row["rgbd"] is not local["rgbd"]:
            raise ValueError(f"Fleet manifest {seat} rgbd does not match the selected hardware endpoint")
        if row.get("referee_balance", False) is not local.get("referee_balance", False):
            raise ValueError(f"Fleet manifest {seat} referee balance does not match the hardware endpoint")
        if (
            row.get("motor_envelope", False) is not local["motor_envelope"]
            or row.get("actuator_contract") != local.get("actuator_contract")
        ):
            raise ValueError(f"Fleet manifest {seat} actuator contract does not match the hardware endpoint")
        path = run_dir / seat / "readiness.json"
        try:
            if now - path.stat().st_mtime >= RECEIPT_MAX_AGE_S:
                continue
            receipt = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            continue
        if (
            receipt.get("ready") is True and receipt.get("run_id") == fleet["run_id"]
            and receipt.get("seat") == seat and receipt.get("domain_id") == row["domain_id"]
            and receipt.get("rgbd") is local["rgbd"]
            and receipt.get("motor_envelope", False) is local["motor_envelope"]
            and receipt.get("actuator_contract") == local.get("actuator_contract")
            and (not local["motor_envelope"] or receipt.get("actuator_state") == "verified")
            and local["team_number"] in receipt.get("observed", {}).get("/robocup/game_controller", {}).get("teams", [])
            and row.get("container_id")
        ):
            accepted.add(seat)
    return fleet, accepted


def seat_status(name, seat, fleet_ready, match, *, now, rgbd: bool, started: bool) -> str:
    if not seat.connected:
        return "disconnected" if started else "connecting"
    has_sensors = (
        seat.state_count and seat.observation_count
        and (seat.camera_count > 0 if rgbd else seat.camera_count == 0)
    )
    if not (has_sensors and name in fleet_ready and seat.command_available(now=now)):
        return "hold" if started else "connecting"
    return "active" if started and match.engine.can_act(name) else "ready"


def clock_boundary(sim_time_s, hardware) -> tuple[int, int, int]:
    """Capture the physical time, ROS time, and retained warmup offset."""
    clocks = {(seat.ros_clock_ns, seat.ros_warmup_offset_ns) for seat in hardware.values()}
    if len(clocks) != 1:
        raise ValueError("Hardware seats disagree on the ROS clock or warmup offset")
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

    def step(self, seat, *, enabled: bool) -> None:
        watchdog_before = seat.watchdog_hold_steps
        seat.before_step(enabled=enabled)
        if enabled and seat.watchdog_hold_steps > watchdog_before:
            self.streak_steps += 1
            self.max_streak_steps = max(self.streak_steps, self.max_streak_steps)
        else:
            self.streak_steps = 0


def health(match, hardware, physical, watchdog, status, *, rgbd: bool, zero=None) -> dict:
    result = {}
    for name, seat in hardware.items():
        result[name] = {
            "control_path": "hardware", "connected": seat.connected,
            "status": status(name),
            "perception": "geometric", "localization": "ground_truth", "rgbd": rgbd,
            "command_count": seat.command_count,
            "state_count": seat.state_count, "rgbd_count": seat.camera_count,
            "observation_count": seat.observation_count,
            "invalid_command_count": seat.invalid_command_count,
            "stale_command_count": seat.stale_command_count,
            "last_queued_state_stamp_ns": seat.last_state_stamp_ns,
            "enabled_steps": seat.applied_command_steps + seat.watchdog_hold_steps,
            "applied_command_steps": seat.applied_command_steps,
            "watchdog_hold_steps": seat.watchdog_hold_steps,
            "referee_hold_steps": seat.referee_hold_steps,
            "max_watchdog_streak_steps": watchdog[name].max_streak_steps,
            "legacy_skill_gateway": False, "simulator_skill_fallback_count": 0,
            "hardware_diagnostics": seat.diagnostics(),
        }
        if result[name]["hardware_diagnostics"].get("referee_balance"):
            result[name]["restricted_steps"] = seat.restricted_steps
            result[name]["referee_balance_applied_steps"] = seat.referee_balance_applied_steps
    for name, row in result.items():
        row.update(
            team=match.config.teams[name], player=match.player_numbers[name],
            role=ROLES[match.player_numbers[name] - 1], can_act=match.engine.can_act(name), **physical[name],
        )
        if zero is not None:
            row["commands_during_play"] = row["command_count"] - zero[name]
    return result


def run(args: argparse.Namespace) -> int:
    if args.referee_balance and not args.motor_envelope:
        raise ValueError("--referee-balance requires --motor-envelope")
    observation_workers = getattr(args, "observation_workers", 0)
    async_send = getattr(args, "async_send", False)
    sim_root = args.sim_root.resolve()
    if not (sim_root / "robocup_core").is_dir():
        raise ValueError("Choose the simulator checkout with --sim-root")
    sys.path.insert(0, str(sim_root))
    os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
    from robocup_core.contracts import MatchPhase
    from robocup_core.hardware import T2HardwareSeat, configure_t2_hardware
    from robocup_core.hardware.geometric import GeometricObserver
    from robocup_core.hardware.t2 import T2_MOTOR_ENVELOPE_CONTRACT
    from robocup_core.robot import t2_actuators
    from robots.t2 import hardware_asset
    from workbench.app import Workbench, WorkbenchConfig, seats_for_match
    from workbench.observations import geometric_pitch_features

    args.out = args.out.resolve()
    args.fleet_run_dir = args.fleet_run_dir.resolve()
    args.out.mkdir(parents=True, exist_ok=False)
    actuator_metadata = {
        "motor_envelope": args.motor_envelope,
        "actuator_contract": T2_MOTOR_ENVELOPE_CONTRACT if args.motor_envelope else None,
        "actuator_curve": getattr(t2_actuators, "T2_CURVE_ID", "unversioned") if args.motor_envelope else None,
    }
    if args.referee_balance:
        actuator_metadata["referee_balance"] = True
    results = {
        "schema_version": 2, "match_mode": "hardware_only", "run_id": args.out.name,
        "intended_duration_s": args.duration,
        "hardware_bind": "127.0.0.1", "phase": "boot", "complete": False,
        "team_numbers": TEAM_NUMBERS, "opening_team": args.opening_team,
        "perception": "geometric", "localization": "ground_truth", "rgbd": args.rgbd,
        "observation_hz": args.observation_hz, "state_hz": args.state_hz,
        "observation_workers": observation_workers, "async_send": async_send,
        "rgbd_hz": args.rgbd_hz if args.rgbd else None,
        "fleet_readiness_required": True, "fleet_run_dir": str(args.fleet_run_dir),
        "control_step_ns": None,
        "physical_start_ns": None, "physical_end_ns": None,
        "ros_clock_start_ns": None, "ros_clock_end_ns": None, "ros_clock_warmup_offset_ns": None,
        "wall_start_utc": None, "wall_end_utc": None,
        **actuator_metadata,
    }
    write_json(args.out / "match.json", results)
    roster = seats_for_match(5, pitch="beijing2026", opening_team=args.opening_team)
    names = frozenset(seat.seat for seat in roster)

    started = time.monotonic()
    physical = {
        s.seat: {"path_m": 0.0, "max_displacement_m": 0.0, "ball_contact_steps": 0, "down_s": 0.0}
        for s in roster
    }
    hardware = {}
    watchdog = {name: WatchdogEvidence() for name in names}
    fleet_ready = set()
    match, zero, match_start = None, None, None
    last_tick_wall_utc = None

    def status(name, *, now=None):
        return seat_status(
            name, hardware[name], fleet_ready, match,
            now=time.monotonic() if now is None else now,
            rgbd=args.rgbd, started=match_start is not None,
        )

    def capture_health():
        return health(match, hardware, physical, watchdog, status, rgbd=args.rgbd, zero=zero)

    try:
        with ExitStack() as stack:
            asset = hardware_asset(sim_root)
            match = Workbench(
                asset, WorkbenchConfig(
                    pitch="beijing2026", seats=roster, duration_s=args.duration,
                    hardware_only=True, referee_controls=False, opening_team=args.opening_team,
                    external_seats=names, record=args.out, record_analysis=True, port=args.view_port,
                ), configure_robot_spec=configure_t2_hardware,
            )
            stack.callback(match.stop)
            if match.gateways or match.pilots:
                raise RuntimeError("Hardware-only match must not have a simulator control gateway")
            results["control_step_ns"] = round(match.dt_s * 1e9)
            rgbd_renderer = None
            if args.rgbd:
                from robocup_core.hardware.rgbd import SharedRgbdRenderer

                match.scene.model.geom("ball_geom").rgba[:] = (1.0, 0.16, 0.011, 1.0)
                rgbd_renderer = SharedRgbdRenderer(match.scene.model, asset.profile.camera.image_size)
                stack.callback(rgbd_renderer.close)
            observation_pipeline = None
            if observation_workers:
                from robocup_core.hardware.observation_pipeline import ObservationPipeline

                observation_pipeline = ObservationPipeline(match.scene.model, workers=observation_workers)
                stack.callback(observation_pipeline.close)
            observation_data = (lambda: match.scene.data) if observation_pipeline is not None else None
            send_worker = None
            if async_send:
                from robocup_core.hardware.transport import SeatSendWorker

                send_worker = SeatSendWorker()
                stack.callback(send_worker.close)
            log = stack.enter_context((args.out / "physical_events.jsonl").open("x", buffering=1))

            def event(kind, **fields):
                data = {
                    "kind": kind, "game_clock_s": match.engine.clock_s,
                    "sim_time_s": match.scene.sim_time, **fields,
                }
                log.write(json.dumps(data, allow_nan=False, separators=(",", ":")) + "\n")

            pitch_features = geometric_pitch_features(match.view_dimensions, model=match.scene.model)
            for index, name in enumerate(sorted(names)):
                seat = T2HardwareSeat(
                    match.scene.plant(name), host="127.0.0.1", port=0,
                    team_id=match.config.teams[name],
                    state_hz=args.state_hz, camera_hz=args.observation_hz,
                    rgbd=args.rgbd, observer=GeometricObserver(match.scene, name, **pitch_features),
                    sensor_data=match.scene.forwarded_sensor_data,
                    observation_phase_s=index / (len(names) * args.observation_hz),
                    rgbd_hz=args.rgbd_hz if args.rgbd else None,
                    rgbd_phase_s=index / (len(names) * args.rgbd_hz) if args.rgbd else 0.0,
                    rgbd_renderer=rgbd_renderer,
                    observation_pipeline=observation_pipeline,
                    observation_data=observation_data,
                    send_worker=send_worker,
                    motor_envelope=args.motor_envelope,
                    referee_balance=args.referee_balance,
                )
                stack.callback(seat.close)
                hardware[name] = seat
                match.external_motion[name] = (
                    lambda name=name, seat=seat: watchdog[name].step(seat, enabled=match.engine.can_act(name))
                )
                match.external_sensors[name] = seat.after_step
                match.external_status[name] = lambda name=name: status(name)
            info = {}
            for name, seat in hardware.items():
                host, port = seat.address
                player = match.player_numbers[name]
                team = match.config.teams[name]
                info[name] = dict(
                    host=host, port=port, team=team, team_number=TEAM_NUMBERS[team - 1], player=player,
                    role=ROLES[player - 1], rgbd=args.rgbd, **actuator_metadata,
                )
            endpoints = args.out / "hardware_endpoints.json"
            write_json(endpoints, info)
            print(f"Hardware listeners ready: {endpoints}", flush=True)
            if args.view:
                match.start()
                view_path = args.out / "view.json"
                write_private_json(view_path, {
                    "watch_url": match.console.watch_access_url,
                    "referee_url": match.console.referee_url,
                }, stack)
                print(f"Read-only match view links: {view_path}", flush=True)

            truth = None
            if args.truth:
                from robocup_core.privileged import TruthServer, capture_truth

                truth = TruthServer()
                host, port, token = truth.start()
                stack.callback(truth.stop)
                write_private_json(args.out / "spectator.json", dict(host=host, port=port, token=token), stack)

            number, next_referee = 0, 0.0
            prior_game_state = None

            def game_control():
                nonlocal number, prior_game_state, next_referee
                now = time.monotonic()
                if args.referee_balance and match_start is not None:
                    for name, seat in hardware.items():
                        seat.set_referee_permission(enabled=match.engine.can_act(name))
                game_state = (
                    match.engine.phase, match.engine.paused, match.engine.set_play,
                    match.engine.set_play_team, match.engine.score, tuple(match.engine.penalties.items()),
                )
                if game_state == prior_game_state and now < next_referee:
                    return
                packet = referee_packet(match, number)
                for seat in hardware.values():
                    seat.publish_game_controller(packet)
                number += 1
                prior_game_state, next_referee = game_state, now + .5

            warmup_started = time.monotonic()
            deadline = warmup_started + args.warmup_timeout
            next_warm_log = 0.0
            next_readiness = 0.0
            fleet = {}
            while True:
                now = time.monotonic()
                if now >= next_readiness:
                    fleet, fleet_ready = fleet_readiness(args.fleet_run_dir, endpoints, info)
                    next_readiness = now + .2
                game_control()
                with match.scene.sensor_batch():
                    for seat in hardware.values():
                        seat.warmup(clock_s=now - warmup_started)
                match.tick()
                now = time.monotonic()
                kickoff_status = {name: status(name, now=now) for name in hardware}
                pending = [name for name, state in kickoff_status.items() if state != "ready"]
                if not pending:
                    break
                if now >= deadline:
                    raise RuntimeError(f"Warmup timed out: pending hardware={pending}")
                if now >= next_warm_log:
                    event("warmup", pending_hardware=pending, seats=capture_health())
                    next_warm_log = now + 5.0
                time.sleep(.01)

            for seat in hardware.values():
                seat.flush_observations()
            zero = {name: seat.command_count for name, seat in hardware.items()}
            results.update(
                fleet_run_id=fleet["run_id"], fleet_app=fleet.get("app"), fleet_image_id=fleet.get("image_id"),
            )
            origin = {s.seat: s.pose.as_tuple()[:2] for s in roster}
            last_pose = dict(origin)
            # Goal resets reposition the entire roster; distinguish that from walking.
            touches = Counter()
            next_health = 0.0
            referee_calls = Counter()
            match.start_hardware_match()
            match_start = clock_boundary(match.scene.sim_time, hardware)
            start_bounds = dict(zip(
                ("physical_start_ns", "ros_clock_start_ns", "ros_clock_warmup_offset_ns"),
                match_start,
            ))
            start_bounds["wall_start_utc"] = datetime.now(UTC).isoformat()
            results.update(phase=match.engine.phase.value, started=True, **start_bounds)
            write_json(args.out / "match.json", results)
            print(f"All ten seats ready. Starting {args.duration:g} sim seconds.", flush=True)
            game_control()
            start_health = capture_health()
            if args.referee_balance:
                # The successful kickoff gate verified readiness before restricted seats invalidated warmup commands.
                for name, row in start_health.items():
                    row["ready_at_kickoff"] = kickoff_status[name] == "ready"
            event("start", **start_bounds, seats=start_health)
            while match.engine.phase is not MatchPhase.FINISHED:
                tick_start = time.monotonic()
                deliveries = {}
                report = match.tick()
                last_tick_wall_utc = datetime.now(UTC).isoformat()
                game_control()
                if truth is not None:
                    truth.publish(capture_truth(
                        match.scene, generation=match.engine.generation,
                        player_numbers=match.player_numbers,
                    ))
                for name, at in match.touches:
                    touches[name] += 1
                    deliveries[name] = at
                call = report.referee_call
                reset = call is not None and call.kind == "goal"
                if call is not None:
                    referee_calls[call.kind] += 1
                    event("referee", call=call.to_payload(), score=list(report.score))
                for name, plant in match.scene.plants.items():
                    x, y, _ = plant.body_position()
                    state = physical[name]
                    if not reset:
                        state["path_m"] += math.dist(last_pose[name], (x, y))
                        state["max_displacement_m"] = max(
                            state["max_displacement_m"], math.dist(origin[name], (x, y)),
                        )
                    else:
                        origin[name] = (x, y)
                    last_pose[name] = (x, y)
                    state["ball_contact_steps"] = touches[name]
                    if plant.read_proprio().upright_cos < .55:
                        state["down_s"] += match.dt_s
                if deliveries:
                    event("touch", last_touches=deliveries)
                if match.engine.clock_s >= next_health or match.engine.phase is MatchPhase.FINISHED:
                    current_fleet, fleet_ready = fleet_readiness(args.fleet_run_dir, endpoints, info)
                    if current_fleet.get("run_id") != results["fleet_run_id"]:
                        raise RuntimeError("The fleet manifest changed during play")
                    event("health", phase=report.phase.value, score=list(report.score),
                          frame=report.frame_index, seats=capture_health())
                    next_health = match.engine.clock_s + 1.0
                time.sleep(max(0.0, match.dt_s - (time.monotonic() - tick_start)))
            for seat in hardware.values():
                seat.flush_observations()
                if send_worker is not None:
                    seat.flush_transport()
            if send_worker is not None and not send_worker.drain(timeout=0.25):
                raise RuntimeError("hardware send worker did not finish its final flush")
            end_bounds = clock_end(match_start, match.scene.sim_time, hardware)
            end_bounds["wall_end_utc"] = last_tick_wall_utc
            results.update(end_bounds)
            results["referee_calls"] = dict(referee_calls)
            results["seats"] = capture_health()
            results["complete"] = set(results["seats"]) == names == fleet_ready and all(
                row["connected"] and row["commands_during_play"] > 0 and row["applied_command_steps"] > 0
                and row["invalid_command_count"] == row["hardware_diagnostics"]["zero_gain_applied_steps"] == 0
                and row["max_watchdog_streak_steps"] * match.dt_s < 1.0
                for row in results["seats"].values()
            )
            event("finish", score=list(match.engine.score), complete=results["complete"], **end_bounds)
        print(f"Finished {results['run_id']}: {match.engine.score}; complete={results['complete']}", flush=True)
        return 0 if results["complete"] else 1
    except (Exception, KeyboardInterrupt) as error:
        results["error"] = str(error) or type(error).__name__
        raise
    finally:
        if match is not None:
            results.update(
                phase=match.engine.phase.value, score=list(match.engine.score),
                sim_time_s=match.scene.sim_time, game_clock_s=match.engine.clock_s,
                frames=match.runner.frame_count, batch_pd_substeps=match.scene.batch_pd_substeps,
            )
            if "seats" not in results:
                results["seats"] = capture_health()
            if match_start is not None and results["ros_clock_end_ns"] is None:
                try:
                    results.update(clock_end(match_start, match.scene.sim_time, hardware),
                                   wall_end_utc=last_tick_wall_utc)
                except ValueError as clock_error:
                    results["clock_error"] = str(clock_error)
        results["wall_time_s"] = time.monotonic() - started
        write_json(args.out / "match.json", results)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--sim-root", type=Path, default=Path(__file__).resolve().parents[1],
                        help="simulator checkout (required when using the staged script)")
    parser.add_argument("--duration", type=float, default=900.0, help="simulated seconds; >=12 for a match smoke")
    parser.add_argument("--warmup-timeout", type=float, default=180.0)
    parser.add_argument("--state-hz", type=float, default=100.0)
    parser.add_argument("--rgbd", action="store_true", help="also stream RGB and depth; detections and own pose are always sent")
    parser.add_argument("--motor-envelope", action=argparse.BooleanOptionalAction, default=True,
                        help="apply virtual T2 torque-speed limits and require matching fleet settings (default: enabled)")
    parser.add_argument("--referee-balance", action="store_true",
                        help="allow tagged balance commands during referee restrictions (simulation only)")
    parser.add_argument("--observation-hz", type=float, default=15.0)
    parser.add_argument("--observation-workers", type=int, default=0, metavar="N",
                        help="parallel geometric observer threads (default: 0, compute synchronously)")
    parser.add_argument("--async-send", action="store_true",
                        help="move hardware seat socket writes and framing to a background thread")
    parser.add_argument("--rgbd-hz", type=float, default=0.3,
                        help="per-seat RGB/depth rate with --rgbd (default: 0.3 Hz; minimum: 0.25 Hz)")
    parser.add_argument("--fleet-run-dir", type=Path, required=True, help="require each seat's ROS readiness receipt")
    parser.add_argument("--opening-team", type=int, default=1, choices=(1, 2))
    parser.add_argument("--truth", action="store_true", help="enable ephemeral host-only privileged stream")
    parser.add_argument("--view", action="store_true", help="serve the read-only local match view during the run")
    parser.add_argument("--view-port", type=int, default=0, help="local view port (0 selects a free port)")
    args = parser.parse_args()
    for name in ("duration", "warmup_timeout", "state_hz", "observation_hz"):
        value = getattr(args, name)
        if not math.isfinite(value) or value <= 0:
            parser.error(f"--{name.replace('_', '-')} must be finite and positive")
    if args.rgbd and (not math.isfinite(args.rgbd_hz) or args.rgbd_hz < 0.25):
        parser.error("--rgbd-hz must be finite and at least 0.25 with --rgbd")
    if args.observation_workers < 0:
        parser.error("--observation-workers must be nonnegative")
    if args.duration > 32767:
        parser.error("--duration exceeds the signed GameController clock range")
    if not 0 <= args.view_port <= 65535:
        parser.error("--view-port must be in 0..65535")
    if args.referee_balance and not args.motor_envelope:
        parser.error("--referee-balance requires --motor-envelope")
    signal.signal(signal.SIGTERM, lambda *_: signal.raise_signal(signal.SIGINT))
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
