"""Kickoff geometry and the real referee-to-MuJoCo placement path."""

import json
import math
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from types import SimpleNamespace

import pytest

pytest.importorskip("mujoco")
pytest.importorskip("torch")

from robocup_core.contracts import WorldPose
from robocup_core.tests.test_official_gc_console import request
from workbench import Workbench, WorkbenchConfig
from workbench.app import SeatSetup
from workbench.official_gc import DEFAULT_GC_BINARY
from workbench.pitch import demo_field_dimensions
from workbench.ready_positions import ReadyPositions, ReadyPositionsRejected


SEATS = (
    SeatSetup("blue_1", 1, WorldPose(-2.0, 0.0, 0.0)),
    SeatSetup("blue_2", 1, WorldPose(-3.0, -1.0, 0.0)),
    SeatSetup("red_1", 2, WorldPose(2.0, 0.0, math.pi)),
    SeatSetup("red_2", 2, WorldPose(3.0, 1.0, math.pi)),
)


@pytest.fixture
def rules():
    wb = SimpleNamespace(
        seats=SEATS,
        player_numbers={seat.seat: int(seat.seat[-1]) for seat in SEATS},
        view_dimensions=demo_field_dimensions(8.0, 6.0, 1.2),
        _referee=SimpleNamespace(field=SimpleNamespace(ball_radius=0.11)),
        full_match=False,
    )
    state = {
        "state": "initial", "set_play": None, "kicking_team": 1, "stopped": False,
        "teams": [{"id": 1, "defends": "left"}, {"id": 2, "defends": "right"}],
    }
    return ReadyPositions(wb), state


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
def test_official_console_applies_only_current_kickoff_and_leaves_ball_clock_and_bench(t2_asset):
    app = Workbench(t2_asset, WorkbenchConfig(
        official_gc=True, seats=SEATS, field_length=8.0, field_width=6.0,
    ))
    bridge = app.official_gc
    assert bridge is not None

    try:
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
            assert app.scene.robot_pose("blue_1") == SEATS[0].pose
            action("apply_ready_positions", team=2, code=409)
            action("penalize", team=2, player=1, call="send_off")
            benched = app.scene.robot_pose("red_1")
            assert abs(benched.y) > app.field_width * 0.5

            before = bridge.status()["state"]
            sim_time = app.scene.sim_time
            app.scene.place_ball((0.56, 0.2, 0.11))
            rejected = action("apply_ready_positions", team=1, code=409)
            assert "current ball position" in rejected["message"]
            assert app.scene.robot_pose("blue_1") == SEATS[0].pose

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
