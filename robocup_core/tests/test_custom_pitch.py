"""A room pitch changes the scene and the match rules together."""

import pytest

from workbench.pitch import STADIUM, custom_field_dimensions


@pytest.mark.parametrize("length,width", [
    (7, 12), (106, 12), (18, 4), (18, 69), (18, float("nan")), (18, True), ("18", 12),
])
def test_custom_pitch_rejects_invalid_dimensions(length, width):
    with pytest.raises(ValueError, match="custom field"):
        custom_field_dimensions(length, width)


def test_custom_pitch_uses_same_bounds_in_physics_referee_sensors_and_browser(t2_hardware_asset):
    mujoco = pytest.importorskip("mujoco")
    from workbench.app import Workbench, WorkbenchConfig

    app = Workbench(t2_hardware_asset, WorkbenchConfig(pitch="custom", field_length=18, field_width=5))
    try:
        app.enable_player_3d("three")
        field = app.console.config()["field"]
        assert (field["length"], field["width"]) == (18, 5)
        assert app.game.description["field"] == app.view_dimensions.to_payload()
        assert (field["goal_width"], field["goal_height"]) == (
            app._referee.field.goal_width, app._referee.field.goal_height,
        )

        model = app.scene.model
        assert model.geom("ground").size[:2] == pytest.approx([10, 3.5])
        posts = [
            abs(model.geom_pos[i, 1])
            for i in range(model.ngeom)
            if model.geom_type[i] == mujoco.mjtGeom.mjGEOM_CAPSULE
            and model.geom_contype[i]
            and abs(model.geom_pos[i, 0]) == pytest.approx(9)
            and model.geom_pos[i, 1] != 0
        ]
        assert posts == pytest.approx([field["goal_width"] / 2 + field["goal_post_radius"]] * 4)

        footprint = app.perception.ground_footprint("blue_1", *app.game._half)
        assert (9.0, 2.5) in footprint and (9.0, -2.5) in footprint

        app.scene.place_ball((0, 2.3, .11))
        assert app.tick().referee_call is None
        app.scene.place_ball((0, 2.7, .11))
        call = app.tick().referee_call
        assert call.restart == "throw_in"
        assert call.restart_position == (0.0, 2.5, .11)
        app.scene.place_ball((8.7, 0, .11))
        assert app.tick().referee_call is None
        app.scene.place_ball((9.2, 0, .11))
        assert app.tick().score == (1, 0)
        assert app.scene.ball_position()[:2] == pytest.approx((0, 0))
        assert (STADIUM.length, STADIUM.width) == (22, 14)
    finally:
        app.stop()
