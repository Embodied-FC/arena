"""Fast contract tests: no torch, no MuJoCo."""

from __future__ import annotations

import numpy as np
import pytest

from efc_arena.core.contracts import (
    BallObservation,
    GateDecision,
    JointTarget,
    MatchPhase,
    ProprioState,
    PublicMatchState,
    RobotObservation,
    SkillCommand,
    SkillKind,
    SkillPhase,
    SkillReceipt,
    SkillSpec,
    WorldPose,
)

GRAVITY_DOWN = np.asarray((0.0, 0.0, -1.0), dtype=np.float64)


def make_proprio(**overrides) -> ProprioState:
    payload = {
        "sim_time": 1.0,
        "dof_pos": np.zeros(4),
        "dof_vel": np.zeros(4),
        "base_ang_vel": np.zeros(3),
        "projected_gravity": GRAVITY_DOWN,
    }
    payload.update(overrides)
    return ProprioState(**payload)


def test_proprio_rejects_joint_length_mismatch():
    with pytest.raises(ValueError, match="dof_vel"):
        make_proprio(dof_vel=np.zeros(3))


def test_proprio_rejects_non_finite_state():
    bad = np.zeros(3)
    bad[1] = np.nan
    with pytest.raises(ValueError, match="base_ang_vel"):
        make_proprio(base_ang_vel=bad)


def test_joint_target_rejects_negative_gains():
    with pytest.raises(ValueError, match="kp"):
        JointTarget(q_des=np.zeros(3), kp=np.asarray((-1.0, 0.0, 0.0)))


def test_joint_target_rejects_gain_length_mismatch():
    with pytest.raises(ValueError, match="kd"):
        JointTarget(q_des=np.zeros(3), kd=np.zeros(4))


def test_joint_target_clip_mode_is_checked():
    JointTarget(q_des=np.zeros(2), effort_clip="plugin_specific")
    with pytest.raises(ValueError, match="effort_clip"):
        JointTarget(q_des=np.zeros(2), effort_clip="")


def test_ball_visible_requires_position():
    with pytest.raises(ValueError, match="position_robot"):
        BallObservation(visible=True)


def test_seat_observation_can_act_requires_play_phase():
    proprio = make_proprio()
    blocked = RobotObservation(
        robot_id="blue_1",
        sim_time=1.0,
        proprio=proprio,
        match=PublicMatchState(phase=MatchPhase.SET, can_act=True),
    )
    assert blocked.can_act is False
    playing = RobotObservation(
        robot_id="blue_1",
        sim_time=1.0,
        proprio=proprio,
        match=PublicMatchState(phase=MatchPhase.PLAY, can_act=True),
    )
    assert playing.can_act is True


def test_seat_observation_require_ball_raises_when_hidden():
    observation = RobotObservation(robot_id="blue_1", sim_time=0.0, proprio=make_proprio())
    with pytest.raises(ValueError, match="ball_not_visible"):
        observation.require_ball()


def test_streaming_skill_gets_a_default_watchdog():
    spec = SkillSpec(name="walk", kind=SkillKind.STREAMING, rate_hz=50.0, priority=10)
    assert spec.watchdog_s is not None and spec.watchdog_s > 0.0


def test_task_skill_has_no_default_watchdog():
    spec = SkillSpec(name="shoot", kind=SkillKind.TASK, rate_hz=50.0, priority=10)
    assert spec.watchdog_s is None


def test_skill_spec_rejects_empty_backends():
    with pytest.raises(ValueError, match="backends"):
        SkillSpec(name="walk", kind=SkillKind.STREAMING, rate_hz=50.0, priority=1, backends=())


def test_skill_receipt_payload_roundtrip():
    receipt = SkillReceipt(
        skill="shoot",
        seq=7,
        phase=SkillPhase.SUCCEEDED,
        reason="duration_elapsed",
        sim_time=1.5,
        metrics={"speed": 6.0},
    )
    payload = receipt.to_payload()
    assert payload["phase"] == "succeeded"
    assert payload["metrics"] == {"speed": 6.0}
    assert receipt.terminal is True


def test_gate_decision_helpers():
    allow = GateDecision.allow()
    assert allow.allowed and allow.override is None
    command = SkillCommand(skill="hold", seq=1)
    replace = GateDecision.replace(command, "motion_blocked:set")
    assert replace.allowed is False and replace.override is command
    deny = GateDecision.deny("forbidden")
    assert deny.allowed is False and deny.override is None


def test_world_pose_rejects_non_finite():
    with pytest.raises(ValueError, match="yaw"):
        WorldPose(x=0.0, y=0.0, yaw=float("inf"))
