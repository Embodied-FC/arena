from contextlib import closing
from dataclasses import replace
import json

import mujoco
import pytest

from efc_arena.core.contracts import WorldPose
from efc_arena.core.contracts.rules import MatchPhase
from efc_arena.server.automatic_calls import AutomaticCallConfig, AutomaticCalls, LocalRecoveryRemoval, PlayerEvidence


INSIDE = PlayerEvidence(
    robot_id="blue_1", reset_count=1, position=(0., 0., 0.9),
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


def test_local_recovery_counts_each_failed_command_once_and_rearms_after_stable_upright():
    detector = AutomaticCalls()
    local = {"local_recovery": True}
    first = replace(FALLEN, get_up=True, failed_get_up=("guard", 1, .25))
    assert not sample(detector, FALLEN, 0., **local)
    assert not sample(detector, first, .25, .5, .75, **local)
    second = replace(first, failed_get_up=("guard", 2, 1.))
    assert not sample(detector, second, 1., **local)
    assert not sample(detector, INSIDE, 1.25, 1.5, 1.75, **local)
    for number, at in ((3, 2.), (4, 2.25)):
        failed = replace(first, failed_get_up=("guard", number, at))
        assert not sample(detector, failed, at, **local)
    third = replace(first, failed_get_up=("guard", 5, 2.5))
    event, = sample(detector, third, 2.5, 2.75, **local)
    assert event.evidence["failed_attempts"] == 3
    assert event.evidence["trigger"] == "failed_get_up"
    assert not event.review_only


def test_local_down_fallback_survives_brief_lift_during_unverified_attempt():
    detector = AutomaticCalls()
    external = replace(FALLEN, recovery_known=False)
    assert not sample(detector, external, *(i / 4 for i in range(80)), local_recovery=True)
    # The timer has expired, but the referee waits for a confirmed down frame.
    lifted = replace(external, on_ground=False)
    # A ball-only restart changes match generation but leaves the fallen body in place.
    assert not sample(detector, lifted, 20., 20.25, local_recovery=True, generation=2)
    event, = sample(detector, external, 20.5, 20.75, local_recovery=True, generation=2)
    assert event.evidence["trigger"] == "unverified_down"
    assert event.evidence["failed_attempts"] == 0
    assert not event.review_only


def test_local_known_active_recovery_does_not_trigger_no_attempt_and_disturbance_allows_four_attempts():
    detector = AutomaticCalls(AutomaticCallConfig(get_up_start_s=.5))
    local = {"local_recovery": True}
    assert not sample(detector, replace(FALLEN, robot_contact=True), 0., **local)
    assert not sample(detector, replace(FALLEN, get_up=True), .25, .5, **local)
    for number in range(1, 4):
        failed = replace(FALLEN, get_up=True, failed_get_up=("guard", number, .5 + number / 4))
        assert not sample(detector, failed, .5 + number / 4, **local)
    fourth = replace(failed, failed_get_up=("guard", 4, 1.5))
    event, = sample(detector, fourth, 1.5, **local)
    assert event.evidence["trigger"] == "failed_get_up"
    assert event.evidence["threshold_attempts"] == 4


def test_local_referee_rejection_leaves_the_unresolved_incident_eligible():
    detector = AutomaticCalls(AutomaticCallConfig(get_up_start_s=.25))
    assert not sample(detector, FALLEN, 0., local_recovery=True)
    event, = sample(detector, FALLEN, .25, local_recovery=True)
    assert event.evidence["trigger"] == "no_get_up_attempt"
    detector.retry_fall_call(event.robot_id)
    retry, = sample(detector, FALLEN, .5, .75, local_recovery=True)
    assert retry.robot_id == event.robot_id


@pytest.mark.parametrize(("trigger", "half_ends"), [
    ("unverified_down", False), ("player_request", False), ("player_request", True),
])
def test_external_match_benches_rejoins_and_records_without_clearing_manual_penalty(
    fixture_robot_asset, tmp_path, monkeypatch, trigger, half_ends,
):
    import numpy as np

    from efc_arena.core.contracts import JointTarget
    from efc_arena.server import MatchHost, MatchConfig
    from efc_arena.core.hardware.virtual import VirtualHardware, configure_virtual_hardware

    # Native controller robots use the same published referee state and pose
    # resets in Docker; this fixture deliberately provides no skill receipts.
    robots = frozenset({"blue_1", "red_1"})
    wb = MatchHost(fixture_robot_asset, MatchConfig(
        pitch="compact", field_length=8., field_width=6.,
        hardware_only=True, external_robots=robots, record=tmp_path,
    ), configure_robot_spec=configure_virtual_hardware)
    try:
        recovery = LocalRecoveryRemoval(AutomaticCallConfig(
            get_up_start_s=.1 if trigger == "unverified_down" else 20.,
        ))
        wb._local_recovery = recovery
        for robot_id in robots:
            wb.external_motion[robot_id] = lambda: None
            wb.external_sensors[robot_id] = lambda: None
            wb.external_status[robot_id] = lambda: "ready"
        wb.start_hardware_match()
        assert wb._referee_action("penalize", "red_1").accepted
        assert not wb.request_removal("red_1")
        assert not wb.request_removal("blue_1")

        plant = wb.scene.plant("blue_1")
        root = plant.binding.root_qpos_address
        wb.scene.data.qpos[root + 2:root + 7] = (0.20, .707, 0., .707, 0.)
        mujoco.mj_forward(wb.scene.model, wb.scene.data)
        initial_reset = plant.reset_count
        with monkeypatch.context() as blocked:
            blocked.setattr(recovery, "_bench_pose", lambda *_: None)
            # Inject a collision only on the first physics substep, before the
            # controller samples the separated bodies at the end of the tick.
            contacts = recovery._detector.note_robot_contacts
            def transient_contact(scene):
                contacts(scene)
                detector = recovery._detector
                detector._substep_contacts.add(detector._contact_robot_ids.index("blue_1"))
                blocked.setattr(recovery._detector, "note_robot_contacts", contacts)
            blocked.setattr(recovery._detector, "note_robot_contacts", transient_contact)
            for _ in range(50):
                report = wb.tick()
                if "blue_1" in wb.engine.penalties:
                    break
                if trigger == "player_request" and wb.request_removal("blue_1"):
                    assert not wb.request_removal("blue_1")  # an application is already pending
            assert wb.engine.penalties == {"blue_1": "incapable_robot", "red_1": "manual"}
            assert not report.can_act["blue_1"]
            assert not wb.request_removal("blue_1")
            penalty, = wb.recovery_events
            assert penalty["kind"] == "automatic_penalty"
            assert penalty["evidence"]["trigger"] == trigger
            assert penalty["evidence"]["externally_disturbed"]
            assert plant.reset_count == initial_reset
            assert wb._referee_action("unpenalize", "blue_1").reason == "removal_placement_pending"
            assert wb.engine.penalty_seconds("blue_1") is None
            assert wb._local_recovery.snapshot(wb)["blue_1"] == {"state": "waiting_for_placement"}

        wb.tick()
        assert plant.reset_count == initial_reset + 1
        assert plant.read_proprio().upright_cos == pytest.approx(1.)
        pose = wb.scene.robot_pose("blue_1")
        assert pose.x == pytest.approx(-(wb.field_length * .5 - wb.view_dimensions.penalty_dist))
        assert pose.y > wb.field_width * .5 and pose.yaw == pytest.approx(-1.57079632679)
        placed, = wb.recovery_events
        assert placed["kind"] == "automatic_removal_placed"
        penalty_duration = wb.engine.penalty_duration_seconds("blue_1")
        assert wb.engine.penalty_seconds("blue_1") == penalty_duration == 45.
        assert placed["evidence"]["penalty_s"] == penalty_duration
        assert wb._referee_action("unpenalize", "blue_1").reason == "removal_timer_running"
        assert wb._local_recovery.snapshot(wb)["blue_1"] == {"state": "serving", "remaining_s": 45}
        wb._reset_formation()
        assert plant.reset_count == initial_reset + 1
        assert wb.scene.robot_pose("blue_1") == pose

        # An impulse or balancing command must not accumulate any drift in a
        # serving robot, including between ticks when we send hardware sensors.
        bench_qpos = wb.scene.data.qpos[plant._tree_qpos].copy()
        red = wb.scene.plant("red_1")
        red_qpos = wb.scene.data.qpos[red._tree_qpos].copy()
        red_reset = red.reset_count
        command = JointTarget(
            q_des=np.asarray(plant.profile.default_joint_positions) + .1,
            tau_ff=np.full(plant.dof_count, 10.),
        )
        wb.external_motion["blue_1"] = lambda: plant.apply_command(command)
        samples = []

        def assert_held():
            np.testing.assert_array_equal(wb.scene.data.qpos[plant._tree_qpos], bench_qpos)
            assert not wb.scene.data.qvel[plant._tree_dofs].any()
            assert not wb.scene.data.ctrl[plant._actuator_ids].any()
            samples.append(wb.scene.sim_time)

        wb.scene.data.qpos[root + 2:root + 7] = (0.20, .707, 0., .707, 0.)
        wb.scene.data.qvel[plant._tree_dofs] = 4.
        wb.scene.data.xfrc_applied[plant.binding.root_body_id, 3] = 200.
        gravity = wb.scene.model.opt.gravity.copy()
        wb.scene.model.opt.gravity[:] = (.5, 1.2, -9.81)
        with closing(VirtualHardware(
            plant, camera_hz=0, sensor_data=wb.scene.forwarded_sensor_data,
        )) as hardware:
            def assert_stationary_packet():
                assert_held()
                live_qacc = wb.scene.data.qacc.copy()
                data = wb.scene.forwarded_sensor_data()
                message = hardware._state_message(data, 0)
                assert not any(message["dq"])
                assert not any(message["ddq"])
                assert not any(message["gyro"])
                # The bench yaw is -pi/2, so local gravity is rotated in x/y.
                assert message["acc"] == pytest.approx([1.2, -.5, 9.81])
                np.testing.assert_array_equal(wb.scene.data.qacc, live_qacc)
                if len(samples) == 1:
                    unconstrained = mujoco.MjData(wb.scene.model)
                    mujoco.mj_copyData(unconstrained, wb.scene.model, wb.scene.data)
                    mujoco.mj_forward(wb.scene.model, unconstrained)
                    np.testing.assert_array_equal(
                        data.qacc[red._tree_dofs], unconstrained.qacc[red._tree_dofs],
                    )

            wb.external_sensors["blue_1"] = assert_stationary_packet
            held_ticks = wb.run_for(.10, realtime=False)
        assert len(samples) == held_ticks * wb.decimation
        wb.external_sensors["blue_1"] = assert_held
        wb.scene.model.opt.gravity[:] = gravity
        assert plant.reset_count == initial_reset + 1
        assert not np.array_equal(wb.scene.data.qpos[red._tree_qpos], red_qpos)
        assert red.reset_count == red_reset
        wb.scene.data.xfrc_applied[plant.binding.root_body_id, 3] = 0.
        if half_ends:
            wb.engine.tick(wb.engine.config.half_duration_s - wb.engine.clock_s - wb.dt_s / 2)
        else:
            # Advance the official player's penalty timer close to release.
            wb.engine.tick(wb.engine.penalty_seconds("blue_1") - .03)
            assert wb.engine.penalty_seconds("blue_1") == pytest.approx(.03)
            assert wb._referee_action("restart", None).accepted
            wb.run_for(.10, realtime=False)
            assert wb.engine.penalty_seconds("blue_1") == pytest.approx(.03)
            assert wb.engine.penalties["blue_1"] == "incapable_robot"
            assert wb._referee_action("resume", None).accepted
            wb.tick()
            assert not wb.engine.can_act("blue_1")
        report = wb.tick()
        assert report.can_act["blue_1"] is not half_ends
        assert wb.engine.penalties == {"red_1": "manual"}
        assert plant.reset_count == initial_reset + 1
        assert plant.body_position()[1] > wb.field_width * .5
        assert plant.read_proprio().upright_cos == pytest.approx(1.)
        np.testing.assert_array_equal(wb.scene.data.qpos[plant._tree_qpos], bench_qpos)
        returned, = wb.recovery_events
        assert returned["kind"] == ("automatic_removal_expired" if half_ends else "automatic_reentry")
        if not half_ends:
            assert returned["evidence"]["bench_s"] == penalty_duration
            wb._reset_formation()
            assert plant.reset_count == initial_reset + 1
            wb.external_sensors["blue_1"] = lambda: None
            wb.tick()
            assert not np.array_equal(wb.scene.data.qpos[plant._tree_qpos], bench_qpos)
            assert wb.scene.data.ctrl[plant._actuator_ids].any()
            assert plant.reset_count == initial_reset + 1
    finally:
        wb.stop()
    events = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert [event["kind"] for event in events if event["kind"].startswith("automatic_")] == [
        "automatic_penalty", "automatic_removal_placed",
        "automatic_removal_expired" if half_ends else "automatic_reentry",
    ]


@pytest.mark.parametrize("in_set, reason, boundary", [
    (True, "illegal_positioning", "field_of_play"),
    (False, "leaving_the_field", "carpet"),
])
def test_simulated_boundary_penalty_is_confirmed_by_official_controller(fixture_robot_asset, in_set, reason, boundary):
    from efc_arena.server import MatchHost, MatchConfig
    from efc_arena.integrations.official_gc import DEFAULT_GC_BINARY

    if not DEFAULT_GC_BINARY.is_file():
        pytest.skip("build the official GameController to exercise real penalties")
    from tests.core.match_helpers import bind_ready_hardware

    match = MatchHost(fixture_robot_asset, MatchConfig(
        official_gc=True, pitch="compact", hardware_only=True, external_robots=frozenset({"blue_1", "red_1"}),
    ))
    try:
        bind_ready_hardware(match)
        match.start_hardware_match()
        bridge = match.official_gc
        assert bridge is not None
        bridge._apply("ready")
        bridge._apply("set")
        scene = match.scene
        plant = scene.plant("blue_1")
        initial_y = match.field_width * 0.5
        if in_set:
            initial_y += .8
        else:
            bridge._apply("play")
            initial_y -= .75
        plant.reset(WorldPose(0., initial_y, 0.))
        mujoco.mj_forward(match.scene.model, match.scene.data)
        # Accelerate the root across the carpet in PLAY so this path sees
        # both a real inside frame and separate world steps through the edge.
        for index in range(150):
            if not in_set and 0 < index < 70:
                scene.data.qvel[plant.binding.root_qvel_address + 1] = 2.
            report = match.tick()
            if "blue_1" in match.engine.penalties:
                break
        assert report.phase is (MatchPhase.SET if in_set else MatchPhase.PLAY)
        snapshot = bridge.status()
        player = next(
            player for team in snapshot["state"]["teams"] for player in team["players"]
            if player["robot_id"] == "blue_1"
        )
        assert player["penalty"] == reason
        assert not player["can_act"]
        assert match.engine.penalties["blue_1"] == reason
        call, = [event for event in snapshot["events"] if event["kind"] == "automatic_penalty"]
        assert call["robot_id"] == "blue_1"
        assert call["evidence"]["boundary"] == boundary
        assert call["evidence"]["duration_s"] >= .75
    finally:
        match.stop()
