from dataclasses import replace
from types import SimpleNamespace

import mujoco
import pytest

from robocup_core.arena.engine import MatchEngine
from robocup_core.backends.mujoco.scene import MujocoScene
from robocup_core.contracts import WorldPose
from robocup_core.contracts.rules import MatchPhase
from workbench.automatic_calls import AutomaticCallConfig, AutomaticCalls, PlayerEvidence
from workbench._pitch_geometry import FieldDimensions


INSIDE = PlayerEvidence(
    seat="blue_1", reset_count=1, position=(0., 0., 0.9),
    upright_cos=1., height_fraction=1.,
    painted_clearance_m=-3., carpet_clearance_m=-4.,
    inside_painted=True, inside_carpet=True,
    on_ground=True, robot_contact=False, recovery_known=True, get_up=False,
)
BORDER_STRIP = replace(
    INSIDE, position=(0., 3.8, 0.9), painted_clearance_m=0.2, carpet_clearance_m=-0.8,
    inside_painted=False, inside_carpet=True,
)
OUTSIDE = replace(
    BORDER_STRIP, position=(0., 4.8, 0.9), painted_clearance_m=1.2, carpet_clearance_m=0.2,
    inside_carpet=False,
)
FALLEN = replace(INSIDE, position=(0., 0., 0.3), upright_cos=0.1, height_fraction=0.3)


def sample(detector, player, *times, **updates):
    defaults = dict(
        phase=MatchPhase.PLAY, generation=1, clock_s=43., penalties=set(),
        ball=(4., 0., .11), free_kick_radius_m=0.8,
    )
    defaults.update(updates)
    return [
        call for now in times
        for call in detector.update(now=now, players=(player,), **defaults)
    ]


def test_playing_uses_carpet_and_sustained_crossing_once_per_incident():
    detector = AutomaticCalls()
    assert not sample(detector, INSIDE, 0.)
    assert not sample(detector, BORDER_STRIP, .25, .5, .75, 1.)
    assert not sample(detector, OUTSIDE, 1.25, 1.5, 1.75)
    event, = sample(detector, OUTSIDE, 2., 2.25, 2.5)
    assert event.reason == "leaving_the_field"
    assert event.sim_time_s == 2.
    assert event.evidence["duration_s"] == 0.75
    assert event.evidence["match_clock_s"] == 43.
    assert event.to_event()["kind"] == "automatic_penalty"
    assert not sample(detector, INSIDE, 2.75)
    next_event, = sample(detector, OUTSIDE, 3., 3.25, 3.5, 3.75)
    assert next_event.reason == event.reason


def test_set_uses_painted_limit_and_clears_timers_on_phase_change():
    detector = AutomaticCalls()
    assert not sample(detector, BORDER_STRIP, 0., .25, .5, phase=MatchPhase.READY)
    assert not sample(detector, BORDER_STRIP, .75, 1., 1.25, phase=MatchPhase.SET)
    event, = sample(detector, BORDER_STRIP, 1.5, phase=MatchPhase.SET)
    assert event.reason == "illegal_positioning"
    assert event.evidence["boundary"] == "field_of_play"
    assert not event.review_only


@pytest.mark.parametrize("context, expected", [
    ({"ball": (0., 4.8, .11)}, "near_ball_restart_required"),
    ({"ball": None}, "ball_position_unknown"),
    ({}, "robot_contact"),
])
def test_ambiguous_departure_never_requests_a_penalty(context, expected):
    detector = AutomaticCalls()
    initial = INSIDE if context else replace(INSIDE, robot_contact=True)
    assert not sample(detector, initial, 0.)
    event, = sample(detector, OUTSIDE, .25, .5, .75, 1., 1.25, **context)
    assert event.review_only
    assert event.to_event()["kind"] == "automatic_review"
    assert event.evidence["review_reason"] == expected


def test_penalty_reentry_and_world_placement_do_not_fake_a_departure():
    detector = AutomaticCalls(AutomaticCallConfig(reentry_s=1.))
    assert not sample(detector, INSIDE, 0.)
    assert not sample(detector, OUTSIDE, .25, .5, penalties={"blue_1"})
    assert not sample(detector, OUTSIDE, .75, 1., 1.25, 1.5)
    assert not sample(detector, INSIDE, 1.75)
    event, = sample(detector, replace(OUTSIDE, reset_count=2), 2., 2.25, 2.5, 2.75)
    assert event.review_only
    assert event.evidence["review_reason"] == "outside_at_start"


def test_reentry_grace_does_not_expire_while_set_forbids_locomotion():
    detector = AutomaticCalls(AutomaticCallConfig(get_up_start_s=.5, reentry_s=1.))
    assert not sample(detector, BORDER_STRIP, 0., phase=MatchPhase.SET, penalties={"blue_1"})
    assert not sample(detector, BORDER_STRIP, *(i / 4 for i in range(1, 21)), phase=MatchPhase.SET)
    assert not sample(detector, FALLEN, 5.25, 5.5, 5.75, 6.)
    event, = sample(detector, FALLEN, 6.25, 6.5, 6.75)
    assert event.reason == "incapable_robot"
    assert event.sim_time_s == 6.75


def test_fallen_without_get_up_uses_official_twenty_seconds():
    detector = AutomaticCalls()
    assert not sample(detector, FALLEN, *(i / 4 for i in range(80)))
    event, = sample(detector, FALLEN, 20., 20.25)
    assert event.reason == "incapable_robot"
    assert not event.review_only
    assert event.evidence["duration_s"] == 20.
    assert event.evidence["failed_attempts"] == 0


@pytest.mark.parametrize("disturbed, limit", [(False, 3), (True, 4)])
def test_recovery_telemetry_distinguishes_attempts_and_disturbance(disturbed, limit):
    detector = AutomaticCalls()
    assert not sample(detector, replace(FALLEN, robot_contact=disturbed), 0.)
    for index in range(1, limit):
        failed = replace(FALLEN, get_up=True, failed_get_up=("guard", index, index / 2))
        assert not sample(detector, failed, index / 2 - .25, index / 2)
    last = replace(FALLEN, get_up=True, failed_get_up=("guard", limit, limit / 2))
    event, = sample(detector, last, limit / 2 - .25, limit / 2)
    assert event.reason == "incapable_robot"
    assert event.evidence["failed_attempts"] == limit
    assert event.evidence["externally_disturbed"] is disturbed
    assert not event.review_only


def test_get_up_activity_prevents_idle_call_and_verified_upright_rearms_detector():
    detector = AutomaticCalls(AutomaticCallConfig(get_up_start_s=1.))
    assert not sample(detector, FALLEN, 0., .25)
    assert not sample(detector, replace(FALLEN, get_up=True), .5, .75, 1., 1.25)
    assert not sample(detector, FALLEN, 1.5)
    assert not sample(detector, INSIDE, 1.75, 2., 2.25)
    event, = sample(detector, FALLEN, 2.5, 2.75, 3., 3.25, 3.5)
    assert event.sim_time_s == 3.5
    assert not event.review_only


def test_pause_disable_gaps_and_clock_rewind_do_not_accumulate():
    detector = AutomaticCalls(AutomaticCallConfig(get_up_start_s=1.))
    assert not sample(detector, FALLEN, 0., .25, .5, .75)
    assert not sample(detector, FALLEN, 1., paused=True)
    assert not sample(detector, FALLEN, 1.25, 1.5, 1.75)
    assert not sample(detector, FALLEN, 2., enabled=False)
    assert not sample(detector, FALLEN, 12., 12.25, 12.5, 12.75)
    assert not sample(detector, FALLEN, 0., .25, .5, .75)
    event, = sample(detector, replace(FALLEN, recovery_known=False), 1.)
    assert event.review_only and event.evidence["review_reason"] == "recovery_unverified"


def test_scene_reads_actual_robot_collision_hull_ball_and_carpet(t2_hardware_asset):
    scene = MujocoScene()
    scene.add_robot(t2_hardware_asset, robot_id="blue_1")
    scene.add_ball()
    scene.build()
    dims = FieldDimensions("test", 10., 6., 2., 2., 0.8, 2., 4., 1., 3.)
    session = SimpleNamespace(
        scene=scene,
        engine=MatchEngine(),
        field_length=dims.length,
        field_width=dims.width,
        pitch_dimensions=dims,
        view_dimensions=dims,
        config=SimpleNamespace(external_seats=frozenset()),
        gateways={"blue_1": SimpleNamespace(control_frame=None)},
    )
    detector = AutomaticCalls(AutomaticCallConfig(outside_s=.05))
    session.engine.phase = MatchPhase.SET
    scene.plant("blue_1").reset(WorldPose(0., 3.8, 0.))
    mujoco.mj_forward(scene.model, scene.data)
    evidence, = detector._physics_players(session)
    assert evidence.painted_clearance_m > .05
    assert evidence.carpet_clearance_m < 0.
    assert not detector.observe(session)
    calls = []
    for _ in range(25):
        scene.step(10)
        calls.extend(detector.observe(session))
    call, = calls
    assert call.reason == "illegal_positioning"
    assert not call.review_only
    assert call.evidence["robot_position_m"][1] == pytest.approx(3.8, abs=.2)


@pytest.mark.parametrize("in_set, reason, boundary", [
    (True, "illegal_positioning", "field_of_play"),
    (False, "leaving_the_field", "carpet"),
])
def test_simulated_boundary_penalty_is_confirmed_by_official_controller(t2_asset, in_set, reason, boundary):
    pytest.importorskip("torch")
    from workbench import Workbench, WorkbenchConfig
    from workbench.official_gc import DEFAULT_GC_BINARY

    if not DEFAULT_GC_BINARY.is_file():
        pytest.skip("build the official GameController to exercise real penalties")
    workbench = Workbench(t2_asset, WorkbenchConfig(official_gc=True, pitch="compact"))
    try:
        bridge = workbench.official_gc
        assert bridge is not None
        bridge._apply("ready")
        bridge._apply("set")
        scene = workbench.scene
        plant = scene.plant("blue_1")
        initial_y = workbench.field_width * 0.5
        if in_set:
            initial_y += .8
        else:
            bridge._apply("play")
            initial_y -= .75
        plant.reset(WorldPose(0., initial_y, 0.))
        mujoco.mj_forward(workbench.scene.model, workbench.scene.data)
        # Accelerate the root across the carpet in PLAY so this path sees
        # both a real inside frame and separate world steps through the edge.
        for index in range(150):
            if not in_set and 0 < index < 70:
                scene.data.qvel[plant.binding.root_qvel_address + 1] = 2.
            report = workbench.tick()
            if "blue_1" in workbench.engine.penalties:
                break
        assert report.phase is (MatchPhase.SET if in_set else MatchPhase.PLAY)
        snapshot = bridge.status()
        player = next(
            player for team in snapshot["state"]["teams"] for player in team["players"]
            if player["seat"] == "blue_1"
        )
        assert player["penalty"] == reason
        assert not player["can_act"]
        assert workbench.engine.penalties["blue_1"] == reason
        call, = [event for event in snapshot["events"] if event["kind"] == "automatic_penalty"]
        assert call["seat"] == "blue_1"
        assert call["evidence"]["boundary"] == boundary
        assert call["evidence"]["duration_s"] >= .75
    finally:
        workbench.stop()
