"""Kickoff geometry and the real referee-to-MuJoCo placement path."""

import json
import math
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from dataclasses import replace
from types import SimpleNamespace

import pytest

pytest.importorskip("mujoco")

from efc_arena.core.backends.mujoco import MujocoScene
from efc_arena.core.contracts import WorldPose
from efc_arena.core.robot.assets.registry import RobotAsset
from tests.core.test_official_gc_console import request
from efc_arena.server import MatchHost, MatchConfig
from efc_arena.server import app as app_module
from efc_arena.server.app import RobotSetup, kickoff_pose
from efc_arena.integrations.official_gc import DEFAULT_GC_BINARY
from efc_arena.core.field import demo_field_dimensions
from efc_arena.server.ready_positions import ReadyPositions, ReadyPositionsRejected


ROBOTS = (
    RobotSetup("blue_1", 1, WorldPose(-2.0, 0.0, 0.0)),
    RobotSetup("blue_2", 1, WorldPose(-3.0, -1.0, 0.0), player_id=2),
    RobotSetup("red_1", 2, WorldPose(2.0, 0.0, math.pi)),
    RobotSetup("red_2", 2, WorldPose(3.0, 1.0, math.pi), player_id=2),
)


def build_rules(assets):
    scene = MujocoScene()
    for robot, asset in zip(ROBOTS, assets, strict=True):
        scene.add_robot(asset, robot_id=robot.robot_id, team_id=robot.team_id, pose=robot.pose)
    scene.add_ball()
    scene.build()
    wb = SimpleNamespace(
        robots=ROBOTS,
        view_dimensions=demo_field_dimensions(8.0, 6.0, 1.2),
        _referee=SimpleNamespace(field=SimpleNamespace(ball_radius=0.11)),
        full_match=False,
        scene=scene,
        gateways={},
    )
    state = {
        "state": "initial", "set_play": None, "kicking_team": 1, "stopped": False,
        "teams": [{"id": 1, "defends": "left"}, {"id": 2, "defends": "right"}],
    }
    return ReadyPositions(wb), state, scene


def wide_body(asset):
    return RobotAsset(replace(asset.profile, placement_radius_m=0.30), asset.root_dir, hardware_only=True)


@pytest.fixture
def rules(fixture_robot_asset):
    formation, state, _ = build_rules([wide_body(fixture_robot_asset)] * len(ROBOTS))
    return formation, state


@pytest.mark.parametrize(("changes", "reason"), [
    ([(0, {"x": -4.01})], "outside the field"),
    ([(0, {"x": -3.92, "y": 0.65})], "too close to a goalpost"),
    ([(2, {"x": 0.5})], "outside the centre circle"),
    ([(2, {"x": -2})], "defend from your own half"),
    ([(0, {"x": 1.25})], "staying in the centre circle"),
    ([(0, {"x": 0.48, "y": 0.39}), (1, {"x": 0.48, "y": -0.39})], "only one kicker"),
    ([(0, {"x": -0.12})], "too close to the ball"),
    ([(0, {"x": -2.9, "y": -1})], "positions overlap"),
    ([(0, {"yaw": float("nan")})], "finite numbers"),
    ([(0, {"x": True})], "finite numbers"),
    ([(0, {"player": 2})], "repeated player"),
])
def test_invalid_formation_is_rejected_without_mutating_saved_preset(rules, changes, reason):
    formation, state = rules
    original = formation.status(state)["presets"][1]
    formation.execute("set_ready_positions", state, team=1, positions=original)
    invalid = [dict(row) for row in original]
    for index, values in changes:
        invalid[index].update(values)
    with pytest.raises(ReadyPositionsRejected, match=reason):
        formation.execute("set_ready_positions", state, team=1, positions=invalid)
    assert formation.status(state)["presets"][1] == original


def test_presets_preserve_kickoff_owner_and_follow_the_teams_across_halves(rules):
    formation, state = rules
    presets = formation.status(state)["presets"]
    blue = [dict(row) for row in presets[1]]
    blue[0].update(x=0.5, y=0.2, yaw=32)
    formation.execute("set_ready_positions", state, team=1, positions=blue)
    state["teams"][0]["defends"] = "right"
    state["teams"][1]["defends"] = "left"
    mirrored = formation.status(state)["presets"]
    assert mirrored[1][0] == pytest.approx(dict(team=1, player=1, x=-0.5, y=-0.2, yaw=-148))
    assert mirrored[2][0] == pytest.approx(dict(team=1, player=1, x=2, y=0, yaw=180))


def test_mixed_clearance_uses_each_robot_for_pair_ball_and_post(fixture_robot_asset):
    small = fixture_robot_asset
    large = wide_body(small)
    formation, state, _ = build_rules([small, large, small, small])
    positions = formation.status(state)["presets"][1]

    # A small and a large robot can stand half a metre apart, but not 35 cm apart.
    positions[0].update(x=-2.5, y=-1.0)
    formation.execute("set_ready_positions", state, team=1, positions=positions)
    positions[0].update(x=-2.65)
    with pytest.raises(ReadyPositionsRejected, match="positions overlap"):
        formation.execute("set_ready_positions", state, team=1, positions=positions)

    # The same distance to the goalpost is safe for the small body, but not the large body.
    positions[0].update(x=-3.8, y=0.65)
    formation.execute("set_ready_positions", state, team=1, positions=positions)
    positions[0].update(x=-2.0, y=0.0)
    positions[1].update(x=-3.8, y=0.65)
    with pytest.raises(ReadyPositionsRejected, match="blue_2: too close to a goalpost"):
        formation.execute("set_ready_positions", state, team=1, positions=positions)

    positions[1].update(x=-3.0, y=-1.0)
    positions[0].update(x=-0.25)
    formation.execute("set_ready_positions", state, team=1, positions=positions)
    positions[0].update(x=-2.0)
    positions[1].update(x=-0.25, y=0.0)
    with pytest.raises(ReadyPositionsRejected, match="blue_2: too close to the ball on the centre mark"):
        formation.execute("set_ready_positions", state, team=1, positions=positions)


def test_ready_places_non_t2_bodies_using_their_own_current_ball_clearance(fixture_robot_asset):
    small = fixture_robot_asset
    formation, state, scene = build_rules([small] * len(ROBOTS))
    state.update(state="ready", set_play="kickoff")
    for team in state["teams"]:
        team["players"] = [
            {"robot_id": robot.robot_id, "penalty": None} for robot in ROBOTS if robot.team_id == team["id"]
        ]
    positions = formation.status(state)["presets"][1]
    positions[0].update(x=-0.25)
    formation.execute("set_ready_positions", state, team=1, positions=positions)

    scene.place_ball((-0.25, 0.18, 0.11))
    with pytest.raises(ReadyPositionsRejected, match="current ball position"):
        formation.execute("apply_ready_positions", state, team=1)
    assert scene.robot_pose("blue_1") == ROBOTS[0].pose
    assert scene.sim_time == 0.0

    scene.place_ball((-0.25, 0.25, 0.11), velocity=(0.3, 0.2, 0.0))
    formation.execute("apply_ready_positions", state, team=1)
    assert scene.robot_pose("blue_1") == WorldPose(-0.25, 0.0, 0.0)
    assert scene.ball_position() == pytest.approx((-0.25, 0.25, 0.11))
    assert scene.ball_velocity() == pytest.approx((0.3, 0.2, 0.0))
    assert scene.sim_time == 0.0


@pytest.mark.parametrize(("official_gc", "large_seats", "radius", "reason"), [
    (False, {"red_1"}, 1.71, r"restart for team 2.*red_1: too close to the ball"),
    (True, {"red_1"}, 1.71, r"restart for team 2.*red_1: too close to the ball"),
    (False, {"blue_1"}, 1.80, r"opening.*blue_1: too close to a goalpost"),
    (True, {"blue_2", "blue_3"}, 1.63, r"opening.*blue_2 and blue_3: positions overlap"),
])
def test_live_match_preflights_opening_and_both_restart_formations(
    fixture_robot_asset, monkeypatch, official_gc, large_seats, radius, reason,
):
    small = fixture_robot_asset
    large = RobotAsset(replace(small.profile, placement_radius_m=radius), small.root_dir, hardware_only=True)
    robots = tuple(
        RobotSetup(f"{side}_{player}", team, kickoff_pose(player, team, 1, five=True, lineup_size=count),
                   player_id=player)
        for side, team, count in (("blue", 1, 3), ("red", 2, 1))
        for player in range(1, count + 1)
    )
    assets = {robot.robot_id: large if robot.robot_id in large_seats else small for robot in robots}

    def unexpected_gc(*args, **kwargs):
        pytest.fail("unsafe kickoff formations must be rejected before starting GameController")

    monkeypatch.setattr(app_module, "MatchEngine", unexpected_gc)
    monkeypatch.setattr(app_module, "OfficialGameControllerBridge", unexpected_gc)
    with pytest.raises(ValueError, match=reason):
        MatchHost(assets, MatchConfig(
            robots=robots, pitch="beijing2026", five_a_side_formation=True, official_gc=official_gc,
        ))


@pytest.mark.parametrize(("phase", "set_play", "stopped"), [
    ("ready", "throw_in", False), ("ready", "kickoff", True), ("set", "kickoff", False),
    ("playing", "kickoff", False), ("finished", None, False),
])
def test_no_save_or_apply_during_other_match_states(rules, phase, set_play, stopped):
    formation, state = rules
    state.update(state=phase, set_play=set_play, stopped=stopped)
    assert formation.actions(state) == []
    with pytest.raises(ReadyPositionsRejected, match="only be saved"):
        formation.execute(
            "set_ready_positions", state, team=1, positions=formation.status(state)["presets"][1],
        )
    with pytest.raises(ReadyPositionsRejected, match="can be applied in READY"):
        formation.execute("apply_ready_positions", state, team=1)


@pytest.mark.skipif(
    not DEFAULT_GC_BINARY.is_file(), reason="build gc/target/release/arena-gc for real GC coverage",
)
def test_official_console_applies_only_current_kickoff_and_leaves_ball_clock_and_bench(fixture_robot_asset):
    from tests.core.match_helpers import bind_ready_hardware

    app = MatchHost(fixture_robot_asset, MatchConfig(
        official_gc=True, robots=ROBOTS, field_length=8.0, field_width=6.0,
        hardware_only=True, external_robots=frozenset(robot.robot_id for robot in ROBOTS),
    ))
    bridge = app.official_gc
    assert bridge is not None

    try:
        bind_ready_hardware(app)
        app.start_hardware_match()
        app.start()
        auth = {
            "Authorization": f"Bearer {app.match_view.token}",
            "Origin": app.console.url.rstrip("/"),
        }
        with ThreadPoolExecutor(max_workers=1) as pool:
            def action(action, *, code=200, **fields):
                payload = json.dumps({"action": action, **fields}).encode()
                pending = pool.submit(
                    request, app.console, "/api/gc/action", post=payload,
                    **{"Content-Type": "application/json", **auth},
                )
                for _ in range(100):
                    try:
                        status, _, body = pending.result(timeout=0.01)
                        assert status == code, body
                        return body
                    except TimeoutError:
                        # Drive the match thread without advancing either clock.
                        bridge.apply_operator_action()
                pytest.fail("referee action was not acknowledged")

            initial = request(app.console, "/api/gc/state", **auth)[2]
            blue = initial["ready_positions"]["presets"]["1"]
            blue[0].update(x=0.56, y=0.2, yaw=32)
            red = initial["ready_positions"]["presets"]["2"]
            red[2].update(x=-0.55, y=0.18, yaw=-130)
            action("set_ready_positions", team=1, positions=blue)
            action("set_ready_positions", team=2, positions=red)
            action("apply_ready_positions", team=1, code=409)

            action("ready")
            assert app.scene.robot_pose("blue_1") == ROBOTS[0].pose
            action("apply_ready_positions", team=2, code=409)
            action("penalize", team=2, player=1, call="send_off")
            benched = app.scene.robot_pose("red_1")
            assert abs(benched.y) > app.field_width * 0.5

            before = bridge.status()["state"]
            sim_time = app.scene.sim_time
            app.scene.place_ball((0.56, 0.2, 0.11))
            rejected = action("apply_ready_positions", team=1, code=409)
            assert "current ball position" in rejected["message"]
            assert app.scene.robot_pose("blue_1") == ROBOTS[0].pose

            app.scene.place_ball((0.35, 0.65, 0.11), velocity=(0.3, 0.2, 0.0))
            action("apply_ready_positions", team=1)
            moved = app.scene.robot_pose("blue_1")
            assert (moved.x, moved.y, moved.yaw) == pytest.approx((0.56, 0.2, math.radians(32)))
            assert app.scene.robot_pose("red_1") == benched
            assert app.scene.ball_position() == pytest.approx((0.35, 0.65, 0.11))
            assert app.scene.ball_velocity() == pytest.approx((0.3, 0.2, 0.0))
            assert app.scene.sim_time == sim_time
            assert bridge.status()["state"] == before
            app.tick()
            assert app.scene.sim_time > sim_time

            action("set")
            action("apply_ready_positions", team=1, code=409)
            action("finish")
            action("switch_half")
            ready = action("ready")
            assert ready["ready_positions"]["kickoff_team"] == 2
            assert ready["ready_positions"]["presets"]["2"][2] == pytest.approx(
                dict(team=2, player=1, x=0.55, y=-0.18, yaw=50),
            )
            assert abs(app.scene.robot_pose("red_1").y) > app.field_width * 0.5
    finally:
        app.stop()
