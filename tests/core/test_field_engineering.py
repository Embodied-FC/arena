"""Match physics and geometric sensing share the large pitch dimensions."""


import pytest

pytest.importorskip("mujoco")

from efc_arena.server.app import MatchHost, MatchConfig, robots_for_match
from efc_arena.core.field import geometric_pitch_features, FIFA
from tests.core.match_helpers import bind_ready_hardware, take_restart, touch_ball


def test_full_pitch_goal_restart_uses_the_same_dimensions_as_perception(fixture_robot_asset):
    robots = robots_for_match(11, pitch="fifa")
    robot_ids = {robot.robot_id for robot in robots}
    config = MatchConfig(
        robots=robots, pitch="fifa", hardware_only=True, external_robots=frozenset(robot_ids),
    )
    app = MatchHost(fixture_robot_asset, config)
    try:
        assert len(app.scene.plants) == 22 and not app.gateways
        assert app.match_view.state["field"]["length"] == 105
        assert app._referee.field.half_length == FIFA.half_length == config.field["half_length"]
        assert len(geometric_pitch_features(FIFA)["field_lines"]) > 64
        assert app.scene.plant("blue_9").read_proprio().world_pose.x == pytest.approx(-1.8)
        bind_ready_hardware(app)
        app.start_hardware_match()
        take_restart(app, "blue_9")
        touch_ball(app, "blue_10")
        app.scene.place_ball((FIFA.half_length + .4, 0., .11))
        result = app.tick()
        assert result.score == (1, 0)
        assert result.referee_call.kind == "goal"
        assert app.scene.ball_position()[:2] == pytest.approx((0., 0.))
        assert app.scene.plant("red_9").read_proprio().world_pose.x == pytest.approx(1.8)
        assert app.engine.set_play_team == 1
        assert app.engine.can_act("red_9") and not app.engine.can_act("blue_9")
    finally:
        app.stop()
