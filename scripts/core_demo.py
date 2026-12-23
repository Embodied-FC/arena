#!/usr/bin/env python3
"""Headless 2-seat demo of the robocup_core stack.

What it shows, end to end:

* a MuJoCo 4 scene with two T2 robots and a physical ball;
* official GameController packets driving INITIAL -> READY -> SET -> PLAY;
* one seat controlled by a scripted "human" and one by a standing policy;
* the rule gate blocking motion during SET, then letting it through in PLAY;
* a recorded bundle that can be replayed (``--replay``).

Usage::

    python scripts/core_demo.py                    # 6 s, records to logs/core_demo_*
    python scripts/core_demo.py --seconds 2 --no-record
    python scripts/core_demo.py --replay logs/core_demo_20261208_.../
"""

from __future__ import annotations

import argparse
import math
import os
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")


def build_world(asset):
    from robocup_core.backends.mujoco import CameraPerception, MujocoScene
    from robocup_core.contracts import WorldPose

    scene = MujocoScene()
    scene.add_robot(asset, robot_id="blue_1", team_id=1, pose=WorldPose(-1.2, 0.0, 0.0))
    scene.add_robot(asset, robot_id="red_1", team_id=2, pose=WorldPose(1.2, 0.8, math.pi))
    scene.add_ball(position=(-0.35, 0.0, 0.11))
    return scene.build(), CameraPerception(scene)


def build_gateways(scene, perception, engine, asset, registry):
    from robocup_core.arena import ArenaSeatProvider
    from robocup_core.backends.mujoco import SceneSensorProvider
    from robocup_core.contracts import BackendKind, PilotKind
    from robocup_core.robot.authority import SingleSourceAuthority
    from robocup_core.robot.executor import SkillExecutor
    from robocup_core.robot.gates import MatchPhaseGate
    from robocup_core.robot.gateway import RobotGateway
    from robocup_core.robot.sensors.registry import default_sensor_registry
    from robocup_core.testing import ScriptedPilot

    sensors = default_sensor_registry("mujoco").capabilities()
    gateways, pilots = {}, {}
    for spec in engine.seats:
        specs = registry.specs(asset, backend=BackendKind.MUJOCO)
        capabilities = asset.capabilities(
            backend=BackendKind.MUJOCO, skills=specs, sensors=sensors, robot_id=spec.seat
        )
        packs = registry.build(asset, backend=BackendKind.MUJOCO, device="cpu")
        provider = ArenaSeatProvider(engine, SceneSensorProvider(scene, perception=perception))
        gateway = RobotGateway(
            plant=scene.plant(spec.seat),
            sensors=provider,
            capabilities=capabilities,
            authority=SingleSourceAuthority(capabilities, lease_timeout_s=120.0),
            executor=SkillExecutor(capabilities=capabilities, packs=packs, gate=MatchPhaseGate()),
        )
        pilot = ScriptedPilot(f"demo:{spec.seat}", PilotKind.SCRIPTED)
        assert gateway.claim(pilot, force=True)
        gateways[spec.seat] = gateway
        pilots[spec.seat] = pilot
    return gateways, pilots


def run_demo(seconds: float, record_dir: Path | None, device: str = "cpu", ai: str = "none") -> dict:
    from robocup_core.arena import (
        ArenaConfig,
        AutoReferee,
        FieldSpec,
        GCPacket,
        MatchEngine,
        MatchRecorder,
        MatchRunner,
        SeatSpec,
        encode_gc_packet,
        load_bundle,
        summary,
    )
    from robocup_core.contracts import AdminCommand, AdminVerb
    from robocup_core.contracts import PilotKind, SessionMode, SkillCommand
    from robots import discover
    from robocup_core.robot.skill_registry import default_skill_registry

    asset = discover(ROOT).get("t2")
    scene, perception = build_world(asset)
    engine = MatchEngine(
        (SeatSpec("blue_1", 1, "blue_1"), SeatSpec("red_1", 2, "red_1")),
        config=ArenaConfig(session_mode=SessionMode.INTERACTIVE),
    )
    gateways, pilots = build_gateways(
        scene, perception, engine, asset, default_skill_registry()
    )

    recorder = None
    if record_dir is not None:
        recorder = MatchRecorder(
            record_dir,
            nq=scene.model.nq,
            seats=[
                {"seat": spec.seat, "robot_id": spec.robot_id, "team_id": spec.team_id}
                for spec in engine.seats
            ],
            session_mode=engine.config.session_mode.value,
            decimation=10,
            dt_s=0.02,
        )
    # The demo pitch is intentionally compact so a short run can actually score.
    from robocup_core.backends.mujoco import TouchTracker

    touch = TouchTracker(scene)
    referee = AutoReferee(
        FieldSpec(length=3.0, width=2.4, goal_width=1.2),
        team_for_positive_x=0,
        team_of=engine.team_index,
    )
    referee_calls: list = []
    state: dict = {}

    def on_referee_call(call) -> None:
        referee_calls.append(call)
        restart_at = call.restart_position or (0.0, 0.0, 0.11)
        scene.place_ball(tuple(restart_at))
        print(f"  referee   t={call.sim_time:5.2f} {call.kind} {call.detail} "
              f"restart={call.restart}/{call.restart_team}")
        # Restart whistle -> SET; the demo resumes play immediately.
        state["runner"].apply_admin(
            AdminCommand(
                AdminVerb.REFEREE, {"action": "set_phase", "phase": "play"}, issuer="auto_referee"
            ),
            issuer_kind="auto_referee",
        )

    runner = MatchRunner(
        engine=engine,
        gateways=gateways,
        step_world=lambda n: scene.step(n),
        decimation=10,
        dt_s=0.02,
        recorder=recorder,
        capture=lambda: scene.data.qpos,
        ball=scene.ball_position,
        clock=lambda: scene.sim_time,
        referee=referee,
        on_referee_call=on_referee_call,
        last_touch=touch.update,
    )
    state["runner"] = runner

    seat_by_player = {(0, 1): "blue_1", (1, 1): "red_1"}
    ticks = max(20, int(round(seconds / 0.02)))
    ready_ticks = max(5, ticks // 8)
    set_ticks = max(10, ticks // 4)
    phases = (
        (1, ready_ticks, "READY"),
        (2, set_ticks, "SET"),
        (3, ticks - ready_ticks - set_ticks, "PLAY"),
    )
    walk_seq = 1000
    chase_seq = 5000
    kick_prepared = False
    started = time.time()
    for gc_state, count, label in phases:
        runner.apply_gc(
            encode_gc_packet(GCPacket(state=gc_state, players_per_team=1)),
            seat_by_player=seat_by_player,
        )
        for _ in range(count):
            if label == "PLAY":
                if not kick_prepared:
                    # Scripted "striker kick": shows the referee goal path without
                    # waiting for a slow physical dribble to reach the line.
                    scene.place_ball((0.9, 0.0, 0.11), velocity=(1.6, 0.0, 0.0))
                    kick_prepared = True
                walk_seq += 1
                pilots["blue_1"].push_command(SkillCommand("walk", walk_seq, {"vx": 0.45}))
                if ai == "red":
                    chase_seq += 1
                    pilots["red_1"].push_command(SkillCommand("chase", chase_seq, {}))
            runner.tick()
    runner.close()
    elapsed = time.time() - started

    result = {
        "phase": engine.phase.value,
        "score": list(engine.score),
        "frames": runner.frame_count,
        "wall_s": round(elapsed, 2),
        "ball": [round(value, 3) for value in (scene.ball_position() or (0.0, 0.0, 0.0))],
        "blue": round(scene.robot_pose("blue_1").x, 3),
        "red": round(scene.robot_pose("red_1").x, 3),
        "goals": sum(1 for call in referee_calls if call.kind == "goal"),
        "referee_calls": [call.to_payload() for call in referee_calls],
        "last_touch": touch.last,
        "ai": ai,
        "blue_skill": gateways["blue_1"].active_skill,
        "red_skill": gateways["red_1"].active_skill,
        "blue_receipt": None
        if gateways["blue_1"].latest_receipt is None
        else gateways["blue_1"].latest_receipt.to_payload(),
    }
    if record_dir is not None:
        bundle = load_bundle(record_dir)
        result["record"] = str(record_dir)
        result["replay"] = summary(bundle)
    return result


def print_replay(path: Path) -> dict:
    from robocup_core.arena import load_bundle, summary

    bundle = load_bundle(path)
    digest = summary(bundle)
    first, last = bundle.frame_at(0), bundle.frame_at(-1)
    print(f"bundle      {path}")
    print(f"frames      {digest['frames']}  duration={digest['duration_s']}s")
    print(f"first/last  t={first.sim_time:.3f} -> {last.sim_time:.3f}")
    print(f"seats       {digest['seats']}")
    print(f"events      {[event['kind'] for event in bundle.events]}")
    for event in bundle.events:
        if event["kind"] == "phase":
            print(f"  phase     t={event['sim_time_s']:.2f} -> {event['data']['phase']}")
    print(f"commands    {digest['commands']}")
    if bundle.commands:
        print(f"  first     {bundle.commands[0]}")
        print(f"  last      {bundle.commands[-1]}")
    return digest


def main() -> int:
    parser = argparse.ArgumentParser(description="robocup_core headless 2-seat demo")
    parser.add_argument("--seconds", type=float, default=8.0, help="match length in simulated seconds")
    parser.add_argument("--record", type=Path, default=None, help="bundle directory (default: logs/core_demo_<ts>)")
    parser.add_argument("--no-record", action="store_true", help="run without writing a bundle")
    parser.add_argument("--replay", type=Path, default=None, help="inspect an existing bundle instead of running")
    parser.add_argument("--device", default="cpu")
    parser.add_argument(
        "--ai", choices=("none", "red"), default="none",
        help="let the red seat chase the ball instead of standing",
    )
    args = parser.parse_args()

    if args.replay is not None:
        print_replay(args.replay)
        print("demo ok: replay")
        return 0

    record_dir = None
    if not args.no_record:
        record_dir = args.record or (
            ROOT / "logs" / f"core_demo_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        )
    result = run_demo(args.seconds, record_dir, args.device, args.ai)
    for key, value in result.items():
        if key not in {"replay", "referee_calls"}:
            print(f"{key:<12}{value}")
    if "replay" in result:
        print(f"replay      {result['replay']}")
    print(f"demo ok: frames={result['frames']} phase={result['phase']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
