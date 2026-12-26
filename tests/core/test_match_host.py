"""Exercise physical match composition and referee controls through the match host."""

from __future__ import annotations

import json
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from efc_arena.core.contracts import WorldPose
from efc_arena.server.app import MatchConfig, MatchHost, RobotSetup, robots_for_match
from tests.core.match_helpers import bind_ready_hardware


def create_hardware_match(asset, robots=None, **options):
    robots = robots_for_match(1) if robots is None else robots
    match = MatchHost(asset, MatchConfig(
        robots=robots, hardware_only=True,
        external_robots=frozenset(robot.robot_id for robot in robots), **options,
    ))
    bind_ready_hardware(match)
    return match


def test_match_host_builds_and_runs_a_match(fixture_robot_asset):
    match = create_hardware_match(fixture_robot_asset)
    try:
        url = match.start()
        assert url.startswith("http://127.0.0.1:")
        assert match.engine.phase.value == "initial"
        assert match.match_view.state["waiting_for_robots"]
        match.start_hardware_match()
        assert not match.match_view.state["waiting_for_robots"]
        for _ in range(3):
            report = match.tick()
        assert report.phase.value == "play"
        assert match.runner.frame_count == 3
        assert match.scene.sim_time == pytest.approx(3 * match.config.dt_s)
        assert match.engine.clock_s == pytest.approx(match.scene.sim_time)
        assert match.console.url == url
        assert not match.gateways
    finally:
        match.stop()


def test_robots_for_match_builds_a_symmetric_roster():
    robots = robots_for_match(5)
    assert len(robots) == 10
    assert len({setup.robot_id for setup in robots}) == 10
    blue = [setup for setup in robots if setup.team_id == 1]
    red = [setup for setup in robots if setup.team_id == 2]
    assert len(blue) == len(red) == 5
    assert {robot.player_id for robot in blue} == {robot.player_id for robot in red} == set(range(1, 6))
    assert all(setup.pose.x < 0 for setup in blue)
    assert all(setup.pose.x > 0 for setup in red)


def test_two_match_hosts_can_start_together_with_custom_robots(fixture_robot_asset):
    def start(pitch):
        app = create_hardware_match(
            fixture_robot_asset, (RobotSetup("keeper", 1, WorldPose(-0.9, 0.0, 0.0), player_id=4),),
            pitch=pitch,
        )
        app.start()
        app.start_hardware_match()
        return app

    with ThreadPoolExecutor(max_workers=2) as pool:
        apps = list(pool.map(start, ("compact", "stadium")))
    try:
        paths = [Path(app._scene_dir.name) / "pitch_only.xml" for app in apps]
        assert paths[0] != paths[1]
        assert paths[0].read_bytes() != paths[1].read_bytes()
        assert apps[0].console.url != apps[1].console.url
        for app in apps:
            app.tick()
            assert app.engine.phase.value == "play"
            assert app.player_numbers["keeper"] == 4
            assert app.engine.robot("keeper").player_id == 4
        apps[0].stop()
        assert not paths[0].exists() and paths[1].is_file()
    finally:
        for app in apps:
            app.stop()


@pytest.mark.parametrize("pitch, expected_x, expected_y", [("compact", 1.14, 0.54), ("stadium", 9, 2.5)])
def test_goal_kick_repositions_ball_and_only_defender_can_act(fixture_robot_asset, pitch, expected_x, expected_y):
    app = create_hardware_match(fixture_robot_asset, pitch=pitch)
    try:
        observed = {}
        for robot_id in app.config.external_robots:
            app.external_sensors[robot_id] = lambda robot_id=robot_id: observed.update({
                robot_id: app.engine.public_state(robot_id),
            })
        app.start_hardware_match()
        app.tick()
        assert all(state.can_act for state in observed.values())

        # Give the referee a real last touch from the attacking side.
        app.scene.plant("blue_1").reset(WorldPose(-1.0, 0.0, 0.0))
        app.scene.place_ball((-0.94, 0.0, 0.11))
        app.tick()
        assert app.touches[-1][0] == "blue_1"
        app.scene.place_ball((app.field_length / 2 + 0.2, -app.field_width / 2 + 0.05, 0.11))
        call = app.tick().referee_call
        assert call.restart == "goal_kick"
        assert app.scene.ball_position() == pytest.approx((expected_x, -expected_y, 0.11))
        assert not app.engine.can_act("blue_1") and app.engine.can_act("red_1")
        app.tick()
        for robot_id, awarded in observed.items():
            assert awarded.phase.value == "play"
            assert awarded.set_play == "goal_kick" and awarded.set_play_team == 1
            assert awarded.can_act == (robot_id == "red_1")

        # The defending team legally puts the ball back in play.
        app.scene.plant("red_1").reset(WorldPose(expected_x - .06, -expected_y, 0.0))
        app.tick()
        assert app.touches[-1][0] == "red_1"
        # Contact alone does not release a restart; the ball must move.
        assert app.engine.set_play == "goal_kick"
        app.scene.place_ball(app.scene.ball_position(), velocity=(-3.0, 0.0, 0.0))
        for _ in range(4):
            app.tick()
            if app.engine.set_play == "none":
                break
        app.tick()  # Poll observations produced after the release.
        for cleared in observed.values():
            assert cleared.set_play == "none" and cleared.set_play_team is None
            assert cleared.can_act
    finally:
        app.stop()


def test_referee_auth_acknowledges_freeze_and_manual_restart(fixture_robot_asset):
    app = create_hardware_match(fixture_robot_asset)
    url = app.start()

    def post(action, token, robot_id=None, generation=None):
        req = urllib.request.Request(
            url + "api/referee/action",
            data=json.dumps({"action": action, "robot_id": robot_id, "generation": generation}).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(req, timeout=4) as response:
            return json.load(response)["state"]

    def apply(pool, action, robot_id=None, *, generation=None):
        future = pool.submit(post, action, app.match_view.token, robot_id, generation)
        deadline = time.monotonic() + 4.0
        while not future.done() and time.monotonic() < deadline:
            app.tick()
            time.sleep(0.01)
        return future.result(timeout=1)

    try:
        with pytest.raises(urllib.error.HTTPError) as blocked:
            post("pause", "not-a-referee")
        assert blocked.value.code == 403
        app.tick()
        with ThreadPoolExecutor(max_workers=1) as pool:
            initial = app.match_view.state
            assert initial["phase"] == "initial"
            for action in ("start", "new_match"):
                with pytest.raises(urllib.error.HTTPError) as pending:
                    apply(pool, action)
                assert pending.value.code == 409
                assert json.load(pending.value)["reason"] == "hardware_start_pending"
                assert app.match_view.state["generation"] == initial["generation"]
            app.start_hardware_match()
            assert app.engine.phase.value == "play" and app.engine.generation > initial["generation"]
            with pytest.raises(urllib.error.HTTPError) as invalid:
                apply(pool, "penalize", "unknown")
            assert invalid.value.code == 409
            penalized = apply(pool, "penalize", "blue_1")
            assert penalized["penalties"] == {"blue_1": "manual"}
            assert not penalized["inspection"]["blue_1"]["can_act"]
            assert penalized["inspection"]["red_1"]["can_act"]
            assert penalized["events"][-1]["robot_id"] == "blue_1"
            assert apply(pool, "unpenalize", "blue_1")["penalties"] == {}
            app.scene.place_ball((-app.field_length / 2 - .2, 0.0, 0.11))
            assert app.tick().referee_call.kind == "goal"
            paused = apply(pool, "pause")
            assert paused["score"] == [0, 1]
            qpos = app.scene.data.qpos.copy()
            frame = app.runner.frame_count
            app.tick()
            assert paused["paused"]
            assert (app.scene.data.qpos == qpos).all()
            assert app.runner.frame_count == frame
            restarted = apply(pool, "restart")
            assert restarted["phase"] == "set" and restarted["paused"]
            assert restarted["clock_s"] == paused["clock_s"]
            assert restarted["score"] == [0, 1]
            assert restarted["ball"] == [0, 0, 0.11]
            resumed = apply(pool, "resume")
            assert resumed["phase"] == "play" and not resumed["paused"]

            app.scene.place_ball((1, -1, 0.11))
            assert apply(pool, "penalize", "blue_1")["penalties"] == {"blue_1": "manual"}
            app.engine.tick(app.engine.config.half_duration_s - app.engine.clock_s)
            app.tick()
            finished = app.match_view.state
            assert finished["phase"] == "finished"
            with pytest.raises(urllib.error.HTTPError) as denied:
                post("new_match", "not-a-referee")
            assert denied.value.code == 403
            with pytest.raises(urllib.error.HTTPError) as invalid:
                apply(pool, "restart")
            assert invalid.value.code == 409
            new_match = apply(pool, "new_match", generation=finished["generation"])
            assert new_match["phase"] == "set" and new_match["paused"]
            assert new_match["generation"] == finished["generation"] + 1
            assert new_match["score"] == [0, 0] and new_match["clock_s"] == 0
            assert new_match["penalties"] == {}
            assert new_match["set_play"] == "kickoff" and new_match["set_play_team"] == 0
            assert new_match["ball"] == [0, 0, 0.11]
            for setup in app.robots:
                robot = new_match["robots"][setup.robot_id]
                assert (robot["x"], robot["y"]) == pytest.approx((setup.pose.x, setup.pose.y))
            assert new_match["events"][-1]["previous_score"] == [0, 1]
            assert new_match["sim_time_s"] >= finished["sim_time_s"]
            with pytest.raises(urllib.error.HTTPError) as duplicate:
                apply(pool, "new_match")
            assert duplicate.value.code == 409
            app.external_status["blue_1"] = lambda: "hold"
            with pytest.raises(urllib.error.HTTPError) as waiting:
                apply(pool, "resume")
            assert waiting.value.code == 409
            assert json.load(waiting.value)["reason"] == "hardware_not_ready"
            app.external_status["blue_1"] = lambda: "ready"
            next_kickoff = apply(pool, "resume")
            assert next_kickoff["phase"] == "play" and not next_kickoff["paused"]
            with pytest.raises(urllib.error.HTTPError) as stale:
                apply(pool, "restart", generation=finished["generation"])
            assert stale.value.code == 409
            assert json.load(stale.value)["reason"] == "stale_generation"

    finally:
        app.stop()
