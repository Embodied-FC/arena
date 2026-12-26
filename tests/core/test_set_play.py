"""Last-touch attribution and set-play direction tests."""

from __future__ import annotations

import os

import numpy as np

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
    MatchPhase,
    SessionMode,
)
from efc_arena.core.testing import FakePlant

FIELD = FieldSpec(length=10.0, width=6.0, goal_width=2.0)  # halves: 5 x 3
TEAM_OF = {"blue_1": 0, "red_1": 1}


def referee() -> AutoReferee:
    return AutoReferee(FIELD, team_for_positive_x=0, team_of=TEAM_OF.get)


# -- touch attribution ---------------------------------------------------


# -- set play direction --------------------------------------------------
def test_touchline_throw_in_goes_to_the_other_team():
    call = referee().update((1.0, 3.2, 0.11), 1.0, last_touch=("blue_1", 0.9))
    assert call is not None
    assert call.kind == "out"
    assert call.restart == "throw_in"
    assert call.restart_team == 1  # red throws in
    assert call.restart_position is not None
    assert call.restart_position[1] > 0.0


def test_corner_when_the_defender_puts_it_out():
    # Ball crosses the +x goal line; red (defending +x) touched it last.
    call = referee().update((5.2, 2.5, 0.11), 1.0, last_touch=("red_1", 0.9))
    assert call is not None
    assert call.restart == "corner"
    assert call.restart_team == 0


def test_goal_kick_when_the_attacker_puts_it_out():
    call = referee().update((5.2, 2.5, 0.11), 1.0, last_touch=("blue_1", 0.9))
    assert call is not None
    assert call.restart == "goal_kick"
    assert call.restart_team == 1


def test_goal_line_crossing_without_a_touch_leaves_the_restart_team_unknown():
    call = referee().update((-5.2, 0.0, 1.6), 1.0)
    assert call is not None
    assert call.restart == "goal_kick"
    assert call.restart_team is None


def test_goal_carries_a_kickoff_for_the_conceding_team():
    call = referee().update((5.2, 0.0, 0.11), 1.0, last_touch=("blue_1", 0.9))
    assert call is not None
    assert call.kind == "goal"
    assert call.restart == "kickoff"
    assert call.restart_team == 1  # red conceded, so red kicks off


def test_referee_only_judges_in_play():
    ref = referee()
    assert ref.update((5.2, 0.0, 0.11), 1.0, phase=MatchPhase.SET) is None
    assert ref.update((1.0, 3.2, 0.11), 1.5, phase=MatchPhase.READY) is None
    call = ref.update((5.2, 0.0, 0.11), 2.0, phase=MatchPhase.PLAY)
    assert call is not None and call.kind == "goal"


def test_commands_set_the_play_and_restart_the_match():
    engine = MatchEngine(
        (RobotSpec("blue_1", 1, 1), RobotSpec("red_1", 2, 1)),
        config=ArenaConfig(session_mode=SessionMode.INTERACTIVE),
    )
    engine.set_phase("ready")
    engine.set_phase("set")
    engine.set_phase("play")

    call = referee().update((1.0, 3.2, 0.11), 1.0, last_touch=("blue_1", 0.9))
    assert call is not None
    for command in call.commands():
        assert engine.apply_admin(command, issuer_kind="auto_referee").accepted

    assert engine.set_play == "throw_in"
    assert engine.set_play_team == 1
    assert engine.phase is MatchPhase.SET
    public = engine.public_state("blue_1")
    assert public.set_play == "throw_in"
    assert public.set_play_team == 1

    engine.set_phase("play")  # ball back in play consumes the set play
    assert engine.set_play == "none"


def test_engine_maps_seats_to_score_indices():
    engine = MatchEngine((RobotSpec("blue_1", 1, 1), RobotSpec("red_1", 2, 1)))
    assert engine.team_index("blue_1") == 0
    assert engine.team_index("red_1") == 1
    assert [spec.robot_id for spec in engine.robots_of_index(1)] == ["red_1"]


# -- runner integration --------------------------------------------------
def test_runner_uses_last_touch_for_set_play(fixture_robot_asset, tmp_path):
    engine = MatchEngine(
        (RobotSpec("blue_1", 1, 1), RobotSpec("red_1", 2, 1)),
        config=ArenaConfig(session_mode=SessionMode.INTERACTIVE),
    )
    plants = {spec.robot_id: FakePlant(fixture_robot_asset.profile, robot_id=spec.robot_id) for spec in engine.robots}

    recorder = MatchRecorder(
        tmp_path / "bundle",
        nq=sum(plant.dof_count for plant in plants.values()),
        robots=[{"robot_id": spec.robot_id, "team_id": spec.team_id, "player_id": spec.player_id} for spec in engine.robots],
        decimation=1,
    )
    state = {"ball": (0.0, 0.0, 0.11), "touch": ("blue_1", 0.0)}
    calls = []
    ref = AutoReferee(
        FieldSpec(length=4.0, width=3.0, goal_width=1.2),
        team_for_positive_x=0,
        team_of=engine.team_index,
    )

    def step_world(n: int) -> None:
        for plant in plants.values():
            plant.advance(0.002 * n)

    runner = MatchRunner(
        engine=engine,
        gateways={},
        external_robots=frozenset(plants),
        step_world=step_world,
        decimation=1,
        recorder=recorder,
        capture=lambda: np.concatenate([plant.dof_pos for plant in plants.values()]),
        ball=lambda: state["ball"],
        clock=lambda: min(p.sim_time for p in plants.values()),
        referee=ref,
        on_referee_call=calls.append,
        last_touch=lambda: state["touch"],
    )
    assert engine.kickoff().accepted
    assert engine.set_phase("play").accepted
    assert engine.phase is MatchPhase.PLAY

    runner.tick()
    state["ball"] = (0.0, 1.8, 0.11)  # out over the touchline, blue touched last
    state["touch"] = ("blue_1", 1.0)
    report = runner.tick()
    assert report.referee_call is not None
    assert report.referee_call.restart == "throw_in"
    assert engine.set_play == "throw_in"
    assert engine.set_play_team == 1
    assert engine.phase is MatchPhase.SET

    runner.close()
    bundle = load_bundle(tmp_path / "bundle")
    referee_events = bundle.events_of("referee")
    assert referee_events
    assert referee_events[-1]["data"]["restart"] == "throw_in"
