"""Sensor capability and provider tests."""

from __future__ import annotations

import numpy as np

from robocup_core.contracts import (
    BallObservation,
    BallSource,
    MatchPhase,
    ProprioState,
    PublicMatchState,
    SensorKind,
)
from robocup_core.robot.sensors.providers import ScriptedSensorProvider
from robocup_core.robot.sensors.registry import (
    SensorRegistry,
    default_sensor_registry,
    proprio_sensor_specs,
)


def make_proprio(sim_time: float = 0.0, dof: int = 4) -> ProprioState:
    return ProprioState(
        sim_time=sim_time,
        dof_pos=np.zeros(dof),
        dof_vel=np.zeros(dof),
        base_ang_vel=np.zeros(3),
        projected_gravity=np.asarray((0.0, 0.0, -1.0)),
    )


def test_simulator_registry_advertises_ground_truth_sensors():
    registry = default_sensor_registry("mujoco")
    capabilities = {sensor.name: sensor for sensor in registry.capabilities()}
    assert capabilities["ball_truth"].available is True
    assert capabilities["rgb"].available is True
    assert registry.spec("ball_truth").ground_truth is True


def test_real_backend_hides_ground_truth_sensors():
    registry = default_sensor_registry("real_lowcmd")
    capabilities = {sensor.name: sensor for sensor in registry.capabilities()}
    assert capabilities["ball_truth"].available is False
    assert "ground-truth" in capabilities["ball_truth"].reason
    assert capabilities["proprio"].available is True
    assert registry.missing(("proprio", "ball_truth")) == ("ball_truth",)


def test_mark_unavailable_blocks_required_sensors():
    registry = SensorRegistry(proprio_sensor_specs())
    assert registry.missing(("ball",)) == ()
    registry.mark_unavailable("ball", "camera offline")
    assert registry.missing(("proprio", "ball")) == ("ball",)
    registry.mark_available("ball")
    assert registry.missing(("ball",)) == ()


def test_unknown_sensor_registration_is_rejected():
    registry = SensorRegistry(proprio_sensor_specs())
    try:
        registry.mark_unavailable("lidar", "not present")
    except KeyError as exc:
        assert "lidar" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected KeyError")


def test_scripted_provider_builds_seat_observation():
    provider = ScriptedSensorProvider(
        seat="blue_2",
        ball=BallObservation(
            visible=True, position_robot=(1.5, -0.2), confidence=0.9, source=BallSource.SIM_TRUTH
        ),
        match=PublicMatchState(phase=MatchPhase.PLAY, can_act=True),
    )
    observation = provider.observe("blue_2", make_proprio(sim_time=3.0))
    assert observation.seat == "blue_2"
    assert observation.sim_time == 3.0
    assert observation.ball.visible is True
    assert observation.ball.position_array.tolist() == [1.5, -0.2]
    assert observation.can_act is True


def test_sensor_kind_filtering():
    registry = default_sensor_registry("mujoco")
    kinds = {spec.kind for spec in registry.by_kind(SensorKind.BALL)}
    assert kinds == {SensorKind.BALL}
