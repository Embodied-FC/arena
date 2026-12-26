"""A physical kickoff formation must work with sparse official jersey numbers."""

from dataclasses import replace

import pytest

from efc_arena.server.app import MatchHost, MatchConfig, RobotSetup, kickoff_pose, robots_for_match
from tests.core.match_helpers import bind_ready_hardware, take_restart, touch_ball


def test_compact_five_per_team_does_not_use_stadium_restart(fixture_robot_asset):
    app = MatchHost(fixture_robot_asset, MatchConfig(
        pitch="compact", robots=robots_for_match(5, pitch="compact"),
    ))
    try:
        assert app._goal_formation(0) is None
        assert app._goal_formation(1) is None
    finally:
        app.stop()


@pytest.mark.parametrize("official_gc", [False, True])
def test_beijing_kickoff_keeps_sparse_jerseys(fixture_robot_asset, official_gc):
    robots = tuple(
        replace(robot, robot_id=f"{robot.team_id}-spare", player_id=20) if robot.player_id == 5 else robot
        for robot in robots_for_match(5, pitch="beijing2026")
    )
    app = MatchHost(fixture_robot_asset, MatchConfig(
        pitch="beijing2026", robots=robots, official_gc=official_gc,
        hardware_only=True, external_robots=frozenset(robot.robot_id for robot in robots),
    ))
    try:
        if official_gc:
            formations = app.official_gc.status()["ready_positions"]["presets"]
            for owner, placements in formations.items():
                assert {(row["team"], row["player"]) for row in placements} == {
                    (team, jersey) for team in (1, 2) for jersey in (1, 2, 3, 4, 20)
                }
                by_member = {(row["team"], row["player"]): row for row in placements}
                assert by_member[1, 20]["x"] == pytest.approx(-6.2)
                assert by_member[2, 20]["x"] == pytest.approx(6.2)
                assert by_member[int(owner), 2]["x"] == pytest.approx(-1.8 if int(owner) == 1 else 1.8)
        else:
            bind_ready_hardware(app)
            app.start_hardware_match()
            take_restart(app, "blue_2")
            touch_ball(app, "2-spare", direction=-1)
            app.scene.place_ball((-app.field_length / 2 - .2, 0.0, .11))
            assert app.tick().referee_call.kind == "goal"
            assert app.scene.robot_pose("1-spare").x == pytest.approx(-6.2)
            assert app.scene.robot_pose("2-spare").x == pytest.approx(6.2)
            assert app.engine.robot("1-spare").player_id == app.engine.robot("2-spare").player_id == 20
    finally:
        app.stop()


def test_solo_practice_resumes_after_a_goal_against_empty_side(fixture_robot_asset):
    pose = kickoff_pose(1, 2, 2, five=True, lineup_size=1)
    app = MatchHost(fixture_robot_asset, MatchConfig(
        pitch="stadium", robots=(RobotSetup("red_1", 2, pose),), five_a_side_formation=True,
        opening_team=2, ball_position=(.3, 0.0, .11),
    ))
    try:
        bind_ready_hardware(app)
        app.start_hardware_match()
        assert app.scene.ball_position()[:2] == (.3, 0)
        app.tick()
        app.scene.place_ball((-app.field_length / 2 - .2, 0.0, .11))
        assert app.tick().referee_call.kind == "goal"
        assert app.engine.score == (0, 1)
        assert app.engine.can_act("red_1")
        assert app.scene.ball_position()[:2] == (0, 0)
    finally:
        app.stop()
