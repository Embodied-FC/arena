"""Arena tests: phase machine, action rights, privilege planes."""

from __future__ import annotations

import numpy as np
import pytest

from robocup_core.arena import AdminResult, ArenaConfig, MatchEngine, SeatSpec
from robocup_core.arena.binding import ArenaSeatProvider
from robocup_core.contracts import (
    AdminCommand,
    AdminVerb,
    MatchPhase,
    ProprioState,
    SessionMode,
    SkillCommand,
)
from robocup_core.robot.gates import MatchPhaseGate
from robocup_core.robot.sensors.providers import ScriptedSensorProvider


def engine(mode: SessionMode = SessionMode.INTERACTIVE) -> MatchEngine:
    return MatchEngine(
        (
            SeatSpec("blue_1", 1, "blue_1"),
            SeatSpec("blue_2", 1, "blue_2"),
            SeatSpec("red_1", 2, "red_1"),
        ),
        config=ArenaConfig(session_mode=mode),
    )


def proprio(sim_time: float = 0.0) -> ProprioState:
    return ProprioState(
        sim_time=sim_time,
        dof_pos=np.zeros(4),
        dof_vel=np.zeros(4),
        base_ang_vel=np.zeros(3),
        projected_gravity=np.asarray((0.0, 0.0, -1.0)),
    )


def referee(action: str, issuer: str = "game_controller", **params) -> AdminCommand:
    return AdminCommand(AdminVerb.REFEREE, {"action": action, **params}, issuer=issuer)


def test_roster_rejects_duplicates():
    with pytest.raises(ValueError, match="duplicate seat"):
        MatchEngine((SeatSpec("blue_1", 1, "blue_1"), SeatSpec("blue_1", 1, "blue_9")))


def test_roster_queries():
    arena = engine()
    assert {seat.seat for seat in arena.team_seats(1)} == {"blue_1", "blue_2"}
    with pytest.raises(KeyError):
        arena.seat("green_1")


def test_play_requires_set():
    arena = engine()
    assert arena.set_phase("play").accepted is False
    assert arena.set_phase("ready").accepted is True
    assert arena.set_phase("set").accepted is True
    assert arena.set_phase("play").accepted is True
    assert arena.phase is MatchPhase.PLAY


def test_kickoff_moves_to_set_and_bumps_generation():
    arena = engine()
    arena.set_phase("ready")
    before = arena.generation
    result = arena.kickoff()
    assert result.accepted is True
    assert arena.phase is MatchPhase.SET
    assert arena.generation == before + 1


def test_finished_match_is_terminal():
    arena = engine()
    arena.set_phase("ready")
    arena.set_phase("set")
    arena.set_phase("play")
    arena.set_phase("finished")
    assert arena.set_phase("play").accepted is False
    assert arena.set_phase("initial").accepted is True


def test_can_act_only_in_play_and_without_penalty():
    arena = engine()
    assert arena.public_state("blue_1").can_act is False
    arena.set_phase("ready")
    arena.set_phase("set")
    arena.set_phase("play")
    assert arena.public_state("blue_1").can_act is True
    assert arena.apply_admin(referee("penalize", seat="blue_1", code="illegal_position")).accepted
    assert arena.public_state("blue_1").can_act is False
    assert arena.public_state("blue_2").can_act is True
    arena.apply_admin(referee("unpenalize", seat="blue_1"))
    assert arena.public_state("blue_1").can_act is True


def test_pause_stops_action_and_clock():
    arena = engine()
    arena.set_phase("ready")
    arena.set_phase("set")
    arena.set_phase("play")
    arena.apply_admin(AdminCommand(AdminVerb.PAUSE, {"paused": True}, issuer="human:alice"))
    arena.tick(1.0)
    assert arena.clock_s == 0.0
    assert arena.public_state("blue_1").can_act is False


def test_clock_finishes_the_half():
    arena = MatchEngine((SeatSpec("blue_1", 1, "blue_1"),), config=ArenaConfig(half_duration_s=1.0))
    arena.set_phase("ready")
    arena.set_phase("set")
    arena.set_phase("play")
    arena.tick(0.4)
    assert arena.phase is MatchPhase.PLAY
    arena.tick(0.7)
    assert arena.phase is MatchPhase.FINISHED
    assert arena.last_event == "half_time"


def test_official_match_forbids_physical_administration():
    arena = engine(SessionMode.OFFICIAL_MATCH)
    place = AdminCommand(AdminVerb.PLACE_ROBOT, {"seat": "blue_1", "x": 1.0, "y": 0.0, "yaw": 0.0})
    result = arena.apply_admin(place, issuer_kind="human_referee")
    assert result.accepted is False
    assert result.reason == "forbidden_in_official_match"


def test_official_match_only_accepts_the_game_controller_as_referee():
    arena = engine(SessionMode.OFFICIAL_MATCH)
    human = arena.apply_admin(referee("set_phase", issuer="human:alice", phase="ready"))
    assert human.accepted is False
    assert human.reason.startswith("referee_issuer_not_authorised")
    controller = arena.apply_admin(referee("set_phase", phase="ready"))
    assert controller.accepted is True
    assert arena.phase is MatchPhase.READY


def test_official_referee_rejects_empty_issuer_and_restart_preserves_penalty():
    arena = engine(SessionMode.OFFICIAL_MATCH)
    assert not arena.apply_admin(referee("set_phase", issuer="", phase="ready")).accepted
    assert arena.apply_admin(referee("penalize", seat="blue_1", code="illegal_position")).accepted
    assert arena.apply_admin(referee("restart")).accepted
    assert arena.penalties["blue_1"] == "illegal_position"


def test_interactive_allows_placing_bodies():
    arena = engine(SessionMode.INTERACTIVE)
    result = arena.apply_admin(
        AdminCommand(AdminVerb.PLACE_ROBOT, {"seat": "blue_1", "x": 1.0, "y": 0.0, "yaw": 0.0})
    )
    assert result.accepted is True
    assert arena.last_event == "place:blue_1"


def test_training_mode_can_tune_physics_outside_play_only():
    arena = engine(SessionMode.TRAINING_DEBUG)
    assert arena.apply_admin(AdminCommand(AdminVerb.SET_PHYSICS, {"friction": 0.5})).accepted is True
    arena.set_phase("ready")
    arena.set_phase("set")
    arena.set_phase("play")
    locked = arena.apply_admin(AdminCommand(AdminVerb.SET_PHYSICS, {"friction": 0.2}))
    assert locked.accepted is False
    assert locked.reason == "physics_locked_during_play"


def test_snapshot_and_public_state_agree():
    arena = engine()
    arena.set_phase("ready")
    arena.set_phase("set")
    arena.set_phase("play")
    arena.apply_admin(referee("score", team=0))
    snapshot = arena.snapshot()
    public = arena.public_state("blue_1")
    assert snapshot.score == public.score == (1, 0)
    assert snapshot.phase is public.phase


def test_arena_state_drives_the_rule_gate():
    arena = engine()
    arena.set_phase("ready")
    arena.set_phase("set")
    provider = ArenaSeatProvider(arena, ScriptedSensorProvider(seat="blue_1"))
    gate = MatchPhaseGate()

    observation = provider.observe("blue_1", proprio())
    assert observation.match.can_act is False
    decision = gate.evaluate(observation, SkillCommand("walk", 1, {"vx": 0.5}))
    assert decision.allowed is False
    assert decision.reason == "motion_blocked:set"
    assert decision.override is not None and decision.override.skill == "hold"

    arena.set_phase("play")
    observation = provider.observe("blue_1", proprio())
    assert gate.evaluate(observation, SkillCommand("walk", 2, {"vx": 0.5})).allowed is True

    arena.apply_admin(referee("penalize", seat="blue_1", code="pushing"))
    observation = provider.observe("blue_1", proprio())
    assert gate.evaluate(observation, SkillCommand("walk", 3, {"vx": 0.5})).allowed is False
