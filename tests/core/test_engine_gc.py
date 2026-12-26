"""Automatic sessions run the official controller as their sole rule authority."""

from contextlib import closing
from dataclasses import replace
import sys
import time

import pytest

from efc_arena.core.arena import ArenaConfig, MatchEngine, RobotSpec
from efc_arena.core.arena.gc_client import ControllerProcess, GameControllerUnavailable
from efc_arena.core.contracts import AdminCommand, AdminVerb, MatchPhase

ROBOTS = (RobotSpec("a", 1, 4), RobotSpec("b", 2, 17))


def call(engine, action, **params):
    return engine.apply_admin(AdminCommand(AdminVerb.REFEREE, {"action": action, **params}))


def test_automatic_gc_keeps_red_roster_and_kickoff_in_red_slot_without_blue():
    robot = RobotSpec("r7", 2, 7)
    config = ArenaConfig(opening_team=2, gc_team_numbers=(117, 118), restrict_set_play=True)
    with closing(MatchEngine((robot,), config=config)) as engine:
        blue, red = engine.gc_state["teams"]
        assert blue["id"] == 117 and blue["players"] == []
        assert red["id"] == 118 and [player["number"] for player in red["players"]] == [7]
        assert engine.gc_state["kicking_team"] == 118
        assert engine.team_index("r7") == 1
        assert engine.robots_of_index(0) == ()
        assert engine.robots_of_index(1) == (robot,)
        assert engine.kickoff() and engine.set_phase("play", preserve_set_play=True)
        assert engine.set_play_team == 1 and engine.ball_touched("r7")


@pytest.mark.parametrize(("blue_id", "red_id"), [(51, 2), (51, 52)])
def test_automatic_gc_fills_available_sides_with_general_team_ids(blue_id, red_id):
    blue, red = RobotSpec("a", blue_id, 4), RobotSpec("b", red_id, 17)
    config = ArenaConfig(opening_team=blue_id, gc_team_numbers=(117, 118))
    with closing(MatchEngine((red, blue), config=config)) as engine:
        assert engine.robots_of_index(0) == (blue,)
        assert engine.robots_of_index(1) == (red,)
        assert engine.gc_state["kicking_team"] == 117


def test_automatic_gc_projects_goal_restart_touch_and_real_jersey_numbers():
    config = ArenaConfig(opening_team=2, gc_team_numbers=(118, 117), restrict_set_play=True)
    with closing(MatchEngine(ROBOTS, config=config)) as engine:
        assert engine.gc_state["kicking_team"] == 117
        assert engine.kickoff()
        assert engine.set_phase("play", preserve_set_play=True)
        assert engine.set_play_team == 1
        assert not engine.can_act("a") and engine.can_act("b")
        assert engine.restart()
        assert engine.phase is MatchPhase.SET and engine.set_play_team == 1
        assert engine.set_phase("play", preserve_set_play=True)
        assert not engine.can_act("a") and engine.can_act("b")
        assert not engine.set_phase("play")  # an unsolicited whistle cannot clear it
        assert not engine.ball_touched("a")
        assert engine.ball_touched("b")
        assert engine.gc_state["set_play"] is None

        epoch = engine.generation
        assert call(engine, "score", team=0)
        assert engine.phase is MatchPhase.READY
        assert engine.generation == epoch + 1
        state = engine.gc_state
        assert state["teams"][0]["score"] == engine.score[0] == 1
        assert state["kicking_team"] == 117
        state["teams"][0]["score"] = 99
        assert engine.gc_state["teams"][0]["score"] == 1

        assert engine.set_phase("play", preserve_set_play=True)
        assert call(engine, "set_play", play="throw_in", team=0, detail="touch_line")
        assert engine.phase is MatchPhase.SET
        assert engine.gc_state["state"] == "playing" and engine.gc_state["stopped"]
        assert not engine.can_act("a") and not engine.can_act("b")
        assert engine.set_phase("play", preserve_set_play=True)
        assert engine.set_play_team == 0 and engine.can_act("a") and not engine.can_act("b")
        assert engine.ball_touched("a")
        assert engine.set_play == "none" and engine.can_act("b")
        assert call(engine, "penalize", robot_id="b", code="pushing")
        red, = (team for team in engine.gc_state["teams"] if team["id"] == 117)
        assert red["players"][0]["number"] == 17
        assert red["players"][0]["penalty"] == "pushing"
        assert not engine.can_act("b")
        assert engine.penalty_seconds("b") is None
        assert call(engine, "unpenalize", robot_id="b", force=False)
        assert engine.penalty_seconds("b") == engine.penalty_duration_seconds("b")

        assert call(engine, "set_play", play="goal_kick", team=0)
        assert engine.set_phase("play", preserve_set_play=True)
        seconds = engine.gc_state["secondary_seconds"]
        engine.tick(seconds)
        assert engine.set_play_team is None and engine.set_play == "none"


def test_pause_reset_clock_and_single_half_are_reflected_in_gc():
    with closing(MatchEngine(ROBOTS, config=ArenaConfig(half_duration_s=1.0))) as engine:
        assert engine.kickoff() and engine.set_phase("play")
        engine.tick(.25)
        assert engine.apply_admin(AdminCommand(AdminVerb.PAUSE, {"paused": True}))
        engine.tick(.5)
        assert engine.clock_s == .25
        assert engine.gc_state["primary_seconds"] == .75
        assert engine.apply_admin(AdminCommand(AdminVerb.PAUSE, {"paused": False}))
        engine.tick(1000)
        assert engine.phase is MatchPhase.FINISHED
        assert engine.gc_state["phase"] == "first_half"
        assert engine.gc_state["state"] == "finished"
        assert engine.clock_s == 1.0

        assert engine.apply_admin(AdminCommand(AdminVerb.RESET_EPISODE))
        engine.config = replace(engine.config, half_duration_s=3.0)
        assert engine.kickoff() and engine.set_phase("play")
        assert engine.gc_state["primary_seconds"] == 3.0
        assert engine.clock_s == 0.0 and engine.score == (0, 0)
        engine.tick(1.1)
        assert engine.phase is MatchPhase.PLAY
        assert engine.clock_s == pytest.approx(1.1)


def test_gc_process_death_blocks_motion_and_close_reaps_process():
    with closing(MatchEngine(ROBOTS)) as engine:
        assert engine.kickoff() and engine.set_phase("play")
        process = engine._gc.transport.process
        process.kill()
        process.wait(timeout=2)
        before = engine.generation
        engine.tick(.02)
        assert engine.paused and not engine.can_act("a")
        assert engine.generation == before + 1
        assert engine.gc_error and not call(engine, "score", team=0)
        assert engine.gc_state["state"] == "playing"  # preserve last confirmed raw state
        engine.tick(.02)
        assert engine.generation == before + 1

    engine = MatchEngine()
    process = engine._gc.transport.process
    assert process.poll() is None
    engine.close()
    engine.close()
    assert process.poll() == 0


def test_gc_timeout_reaps_a_sidecar_that_never_reads_its_pipe():
    with closing(ControllerProcess(command=[sys.executable, "-c", "import time; time.sleep(30)"])) as transport:
        start = time.monotonic()
        with pytest.raises(GameControllerUnavailable, match="timed out during blocked"):
            transport.request("blocked", payload="x" * 1_000_000)
        assert time.monotonic() - start < 5
        assert transport.process.poll() is not None
        with pytest.raises(GameControllerUnavailable, match="stopped"):
            transport.request("status")
