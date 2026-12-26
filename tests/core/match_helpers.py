"""Readiness fixtures for match host tests that exercise physics without TCP."""

import math

from efc_arena.core.contracts import WorldPose


def bind_ready_hardware(match):
    for robot_id in match.config.external_robots:
        match.external_motion[robot_id] = lambda: None
        match.external_sensors[robot_id] = lambda: None
        match.external_status[robot_id] = lambda: "ready"


def touch_ball(wb, robot_id, *, direction=1):
    position = wb.scene.ball_position()
    assert position is not None
    x, y, _ = position
    yaw = 0 if direction > 0 else math.pi
    home = wb.scene.robot_pose(robot_id)
    plant = wb.scene.plant(robot_id)
    touch_count = wb._touch.touch_count
    plant.referee_reset(WorldPose(x - direction * 0.06, y, yaw))
    try:
        wb.tick()
        assert wb._touch.touch_count > touch_count
        assert wb._touch.last is not None and wb._touch.last[0] == robot_id
    finally:
        plant.referee_reset(home)


def take_restart(wb, robot_id="blue_1", *, direction=1):
    # Produce a genuine MuJoCo contact at the restart point, then prescribe
    # the rolling speed so the fixture does not depend on a learned kick.
    touch_ball(wb, robot_id, direction=direction)
    wb.scene.place_ball(wb.scene.ball_position(), velocity=(3.0 * direction, 0.0, 0.0))
    for _ in range(4):
        wb.tick()
        if wb.engine.set_play == "none":
            break
    assert wb.engine.set_play == "none"
