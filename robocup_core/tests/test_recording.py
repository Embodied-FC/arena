"""Recording, runner and replay tests.

Part A drives a whole loop through ``MatchRunner`` with fake plants (no physics).
Part B records a real MuJoCo scene and applies a replay frame back to it.
"""

from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pytest

os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

from robocup_core.arena import (
    ArenaConfig,
    ArenaSeatProvider,
    GCPacket,
    GCTeamInfo,
    MatchEngine,
    MatchRecorder,
    MatchRunner,
    SeatSpec,
    apply_frame,
    encode_gc_packet,
    load_bundle,
    summary,
)
from robocup_core.contracts import (
    BackendKind,
    MatchPhase,
    PilotKind,
    SessionMode,
    SkillCommand,
)
from robocup_core.robot.authority import SingleSourceAuthority
from robocup_core.robot.executor import SkillExecutor
from robocup_core.robot.gates import MatchPhaseGate
from robocup_core.robot.gateway import RobotGateway
from robocup_core.robot.sensors.providers import ScriptedSensorProvider
from robocup_core.robot.skill_registry import default_skill_registry
from robocup_core.testing import FakePlant, ScriptedPilot

SEATS = (SeatSpec("blue_1", 1, "blue_1"), SeatSpec("red_1", 2, "red_1"))
SEAT_BY_PLAYER = {(0, 1): "blue_1", (1, 1): "red_1"}


def gc_packet(state: int) -> bytes:
    return encode_gc_packet(GCPacket(state=state, players_per_team=1))


def build_loop(t2_asset, capability_factory):
    engine = MatchEngine(SEATS, config=ArenaConfig(session_mode=SessionMode.INTERACTIVE))
    plants: dict[str, FakePlant] = {}
    gateways: dict[str, RobotGateway] = {}
    pilots: dict[str, ScriptedPilot] = {}
    for spec in SEATS:
        packs = default_skill_registry().build(t2_asset, backend=BackendKind.MUJOCO, device="cpu")
        plant = FakePlant(t2_asset.profile, robot_id=spec.seat)
        capabilities = capability_factory(robot_id=spec.seat)
        provider = ArenaSeatProvider(engine, ScriptedSensorProvider(seat=spec.seat))
        authority = SingleSourceAuthority(capabilities, lease_timeout_s=60.0)
        executor = SkillExecutor(
            capabilities=capabilities, packs=packs, gate=MatchPhaseGate()
        )
        gateway = RobotGateway(
            plant=plant,
            sensors=provider,
            capabilities=capabilities,
            authority=authority,
            executor=executor,
        )
        pilot = ScriptedPilot(f"test:{spec.seat}", PilotKind.SCRIPTED)
        assert gateway.claim(pilot, force=True) is True
        plants[spec.seat] = plant
        gateways[spec.seat] = gateway
        pilots[spec.seat] = pilot
    return engine, plants, gateways, pilots


def test_runner_records_a_match_and_replay_loads_it(t2_asset, capability_factory, tmp_path):
    engine, plants, gateways, pilots = build_loop(t2_asset, capability_factory)
    nq = sum(plant.dof_count for plant in plants.values())
    recorder = MatchRecorder(
        tmp_path / "bundle",
        nq=nq,
        seats=[{"seat": spec.seat, "robot_id": spec.robot_id, "team_id": spec.team_id} for spec in SEATS],
        session_mode="interactive",
        decimation=1,
        dt_s=0.02,
        chunk_frames=8,
    )

    def step_world(n: int) -> None:
        for plant in plants.values():
            plant.advance(0.002 * n)

    def capture():
        return np.concatenate([plant.dof_pos for plant in plants.values()])

    runner = MatchRunner(
        engine=engine,
        gateways=gateways,
        step_world=step_world,
        decimation=1,
        dt_s=0.02,
        recorder=recorder,
        capture=capture,
        clock=lambda: min(plant.sim_time for plant in plants.values()),
    )

    # Phase flow through the official GameController adapter.
    for state in (1, 2):
        runner.apply_gc(gc_packet(state), seat_by_player=SEAT_BY_PLAYER)
    assert engine.phase is MatchPhase.SET

    pilots["blue_1"].push_command(SkillCommand("walk", 1, {"vx": 0.3}))
    report = runner.tick()
    assert report.can_act["blue_1"] is False
    assert gateways["blue_1"].active_skill == "hold"

    runner.apply_gc(gc_packet(3), seat_by_player=SEAT_BY_PLAYER)
    assert engine.phase is MatchPhase.PLAY
    pilots["blue_1"].push_command(SkillCommand("walk", 2, {"vx": 0.3}))
    for _ in range(20):
        runner.tick()
    assert gateways["blue_1"].active_skill == "walk"

    runner.close()
    bundle = load_bundle(tmp_path / "bundle")
    assert len(bundle.frames) == 21  # 1 SET tick + 20 PLAY ticks
    assert bundle.manifest["frames"] == 21
    assert len(bundle.manifest["chunks"]) == 3  # chunk_frames=8 exercises rotation
    assert bundle.events_of("phase")
    kinds = [event["kind"] for event in bundle.events]
    assert "phase" in kinds
    assert len(bundle.commands) >= 1
    assert bundle.commands[-1]["skill"] == "walk"
    assert bundle.commands[-1]["seat"] == "blue_1"

    digest = summary(bundle)
    assert digest["frames"] == 21
    assert digest["duration_s"] >= 0.0
    assert digest["commands"] >= 1

    first = bundle.frame_at(0)
    last = bundle.frame_at(-1)
    assert first.qpos.shape == (nq,)
    assert bundle.frame_at_time(last.sim_time).index == last.index


def test_bundle_rejects_missing_manifest(tmp_path):
    with pytest.raises(Exception):
        load_bundle(tmp_path / "nope")


def test_recording_real_mujoco_scene_replays_back(t2_hardware_asset, tmp_path):
    pytest.importorskip("mujoco", reason="real scene recording requires mujoco")
    from robocup_core.backends.mujoco import MujocoScene
    from robocup_core.contracts import WorldPose

    def build() -> MujocoScene:
        scene = MujocoScene()
        scene.add_robot(t2_hardware_asset, robot_id="blue_1", team_id=1, pose=WorldPose(0.0, 0.0, 0.0))
        scene.add_ball(position=(1.0, 0.0, 0.11))
        return scene.build()

    scene = build()
    recorder = MatchRecorder(
        tmp_path / "bundle",
        nq=scene.model.nq,
        seats=[{"seat": "blue_1", "robot_id": "blue_1", "team_id": 1}],
        decimation=10,
    )
    for _ in range(10):
        scene.step(10)
        recorder.frame(scene.data.qpos, scene.sim_time, ball=scene.ball_position())
    recorder.close()

    bundle = load_bundle(tmp_path / "bundle")
    assert len(bundle.frames) == 10
    replay_scene = build()
    apply_frame(replay_scene, bundle.frames[-1])
    assert np.allclose(replay_scene.data.qpos, bundle.frames[-1].qpos)
    assert replay_scene.ball_position() == pytest.approx(bundle.frames[-1].ball, abs=1e-5)


def test_demo_script_runs_headless():
    """The demo is a deliverable; keep it working."""

    import subprocess
    import sys

    root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "KMP_DUPLICATE_LIB_OK": "TRUE"}
    result = subprocess.run(
        [sys.executable, str(root / "scripts" / "core_demo.py"), "--seconds", "1", "--no-record"],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=180,
        env=env,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert "demo ok" in result.stdout
    assert "phase       play" in result.stdout
