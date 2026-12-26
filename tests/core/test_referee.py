"""Auto-referee tests: goal/out detection and how calls reach the arena."""

from __future__ import annotations

import os
from types import SimpleNamespace

import numpy as np
import pytest

os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

from efc_arena.core.arena import (
    ArenaConfig,
    AutoReferee,
    FieldSpec,
    MatchEngine,
    MatchRecorder,
    MatchRunner,
    RobotSpec,
    load_bundle,
)
from efc_arena.core.contracts import (
    AdminCommand,
    AdminVerb,
    MatchPhase,
    PilotKind,
    SessionMode,
)
from efc_arena.core.testing import FakePlant

FIELD = FieldSpec(length=10.0, width=6.0, goal_width=2.0, goal_height=1.0)  # halves: 5 x 3


def referee() -> AutoReferee:
    return AutoReferee(FIELD, team_for_positive_x=0)


def test_goal_in_positive_x_scores_the_attacking_team():
    call = referee().update((5.2, 0.0, 0.3), 1.0)
    assert call is not None
    assert call.kind == "goal"
    assert call.team == 0


def test_goal_in_negative_x_scores_the_other_team():
    call = referee().update((-5.2, 0.4, 0.3), 2.0)
    assert call is not None
    assert call.kind == "goal"
    assert call.team == 1


def test_ball_above_the_crossbar_is_not_a_goal():
    call = referee().update((5.2, 0.0, 1.4), 1.0)
    assert call is not None
    assert call.kind == "out"
    assert call.detail == "goal_line_wide"


def test_whole_ball_must_clear_the_line_and_fit_under_the_crossbar():
    ref = referee()
    assert ref.update((5.10, 0.0, 0.95), 1.0) is None
    assert ref.update((5.20, 0.0, 0.95), 2.0).kind == "out"

@pytest.mark.parametrize("start, detail, crossing", [
    ((5.12, 3.05, .11), "goal_line_wide", (5.13, 3.06875, .11)),
    ((5.05, 3.12, .11), "touch_line", (5.06875, 3.13, .11)),
])
def test_first_corner_crossing_in_same_physics_step(start, detail, crossing):
    ref = AutoReferee(FIELD, team_of=lambda _: 0)
    assert ref.update(start, 2.0) is None
    call = ref.update((5.20, 3.20, .11), 2.002, last_touch=("blue_1", 2.0))
    assert call.detail == detail
    assert call.ball == pytest.approx(crossing)
    assert 2.0 < call.sim_time < 2.002
    assert call.restart == ("goal_kick" if detail == "goal_line_wide" else "throw_in")


def test_wide_shot_on_the_goal_line_is_out():
    call = referee().update((5.2, 2.5, 0.11), 1.0)
    assert call is not None
    assert call.kind == "out"
    assert call.detail == "goal_line_wide"


def test_touchline_exit_is_out():
    call = referee().update((1.0, 3.2, 0.11), 1.0)
    assert call is not None
    assert call.kind == "out"
    assert call.detail == "touch_line"


def test_ball_inside_the_field_is_quiet():
    assert referee().update((0.0, 0.0, 0.11), 1.0) is None
    assert referee().update((4.9, 2.9, 0.11), 2.0) is None


def test_crossing_is_reported_once_and_the_latch_clears():
    ref = referee()
    assert ref.update((5.2, 0.0, 0.11), 1.0) is not None
    assert ref.update((5.3, 0.0, 0.11), 1.1) is None
    assert ref.update((4.0, 0.0, 0.11), 1.2) is None  # back inside
    assert ref.update((-5.2, 0.0, 0.11), 1.3) is not None  # new crossing


def test_ball_just_past_the_line_does_not_swallow_the_call():
    """A ball in the line-margin band must not latch before the real crossing."""

    ref = referee()
    assert ref.update((5.01, 0.0, 0.11), 1.0) is None
    call = ref.update((5.2, 0.0, 0.11), 1.1)
    assert call is not None
    assert call.kind == "goal"


def test_calls_realise_on_the_engine():
    engine = MatchEngine(
        (RobotSpec("blue_1", 1, 1), RobotSpec("red_1", 2, 1)),
        config=ArenaConfig(session_mode=SessionMode.OFFICIAL_MATCH),
    )
    engine.set_phase("ready")
    engine.set_phase("set")
    engine.set_phase("play")
    generation = engine.generation

    call = referee().update((5.2, 0.0, 0.11), 3.0)
    assert call is not None
    results = [engine.apply_admin(command, issuer_kind="auto_referee") for command in call.commands()]
    assert all(result.accepted for result in results)
    assert engine.score == (1, 0)
    assert engine.phase is MatchPhase.READY
    assert engine.generation == generation + 1


def test_official_match_trusts_the_physics_referee():
    engine = MatchEngine((RobotSpec("blue_1", 1, 1),), config=ArenaConfig(session_mode=SessionMode.OFFICIAL_MATCH))
    result = engine.apply_admin(
        AdminCommand(AdminVerb.REFEREE, {"action": "restart"}, issuer="auto_referee"),
        issuer_kind="auto_referee",
    )
    assert result.accepted is True


def test_field_from_existing_dimensions():
    dimensions = SimpleNamespace(length=22.0, width=14.0, goal_width=2.6, goal_height=1.5)
    field = FieldSpec.from_dimensions(dimensions)
    assert field.half_length == pytest.approx(11.0)
    assert field.half_width == pytest.approx(7.0)
    assert field.goal_half_width == pytest.approx(1.3)


def test_runner_applies_and_records_referee_calls(fixture_robot_asset, tmp_path):
    engine = MatchEngine(
        (RobotSpec("blue_1", 1, 1),),
        config=ArenaConfig(session_mode=SessionMode.INTERACTIVE),
    )
    plant = FakePlant(fixture_robot_asset.profile, robot_id="blue_1")
    recorder = MatchRecorder(
        tmp_path / "bundle",
        nq=plant.dof_count,
        robots=[{"robot_id": "blue_1", "team_id": 1, "player_id": 1}],
        decimation=1,
    )
    state = {"ball": (0.0, 0.0, 0.11)}
    calls = []
    ref = AutoReferee(FieldSpec(length=4.0, width=3.0, goal_width=1.2), team_for_positive_x=0)
    runner = MatchRunner(
        engine=engine,
        gateways={},
        external_robots=frozenset({"blue_1"}),
        step_world=lambda n: plant.advance(0.002 * n),
        decimation=1,
        recorder=recorder,
        capture=lambda: plant.dof_pos,
        ball=lambda: state["ball"],
        clock=lambda: plant.sim_time,
        referee=ref,
        on_referee_call=calls.append,
    )
    assert engine.kickoff().accepted
    assert engine.set_phase("play").accepted
    assert engine.phase is MatchPhase.PLAY

    runner.tick()  # ball still inside: no call
    state["ball"] = (2.2, 0.0, 0.11)
    report = runner.tick()
    assert report.referee_call is not None
    assert report.referee_call.kind == "goal"
    assert engine.score == (1, 0)
    assert engine.phase is MatchPhase.READY
    assert len(calls) == 1

    state["ball"] = (0.0, 0.0, 0.11)
    runner.tick()
    assert len(calls) == 1  # latched until the ball leaves again

    runner.close()
    bundle = load_bundle(tmp_path / "bundle")
    assert bundle.events_of("referee"), "referee call must be recorded"
    assert bundle.events_of("referee")[0]["data"]["kind"] == "goal"
