"""Executor precedence tests: recovery > rules > pilot > safety hold.

These use the real ``hold``/``walk``/``raw_joint`` packs (their ``can_enter`` does
not load weights) and a scripted recovery pack, so no torch or MuJoCo is needed.
"""

from __future__ import annotations

import numpy as np
import pytest

from robocup_core.contracts import (
    BackendKind,
    JointTarget,
    MatchPhase,
    ProprioState,
    PublicMatchState,
    SeatObservation,
    SkillCommand,
    SkillKind,
    SkillPhase,
    SkillSpec,
)
from robocup_core.robot.context import SkillContext
from robocup_core.robot.executor import SkillExecutor
from robocup_core.robot.gates import AllowAllGate, MatchPhaseGate
from robocup_core.robot.recovery_guard import RecoveryConfig, RecoveryGuard, RecoveryState
from robocup_core.robot.skills import HoldSkillPack, RawJointSkillPack
from robocup_core.robot.skills.base import ReceiptTracker
from robocup_core.testing import FakePlant


class FakeRecoveryPack:
    """Stand-in for the T2 get-up pack: finishes after N steps."""

    spec = SkillSpec(
        name="get_up",
        kind=SkillKind.TASK,
        rate_hz=50.0,
        priority=100,
        required_sensors=("proprio", "imu"),
    )

    def __init__(self, dof: int, steps_to_finish: int = 2) -> None:
        self.dof = dof
        self.steps_to_finish = steps_to_finish
        self.steps = 0
        self.enters = 0
        self.terminal_phase = SkillPhase.SUCCEEDED
        self._tracker = ReceiptTracker(self.spec.name)

    def reset(self) -> None:
        self.steps = 0
        self._tracker.reset()

    def can_enter(self, observation, command) -> tuple[bool, str]:
        return True, ""

    def on_enter(self, observation, command) -> None:
        self.steps = 0
        self.enters += 1
        self._tracker.emit(command.seq, SkillPhase.RUNNING, reason="recovering", sim_time=observation.sim_time)

    def step(self, observation, command) -> JointTarget:
        self.steps += 1
        phase = self.terminal_phase if self.steps >= self.steps_to_finish else SkillPhase.RUNNING
        reason = "still_not_upright" if phase is SkillPhase.FAILED else "upright_verified"
        self._tracker.emit(command.seq, phase, reason=reason, sim_time=observation.sim_time)
        return JointTarget(q_des=np.zeros(self.dof), effort_clip="default")

    def status(self):
        return self._tracker.status()

    def on_exit(self, reason: str) -> None:
        current = self._tracker.status()
        if not current.phase.terminal:
            self._tracker.emit(current.seq, SkillPhase.PREEMPTED, reason=reason, sim_time=current.sim_time)


@pytest.fixture
def plant(t2_asset) -> FakePlant:
    return FakePlant(t2_asset.profile)


@pytest.fixture
def packs(t2_asset) -> dict:
    context = SkillContext(asset=t2_asset, backend=BackendKind.MUJOCO)
    return {
        "hold": HoldSkillPack(context),
        "walk": t2_asset.skill_factories["walk"](context),
        "shoot": t2_asset.skill_factories["shoot"](context),
        "raw_joint": RawJointSkillPack(context),
        "get_up": FakeRecoveryPack(t2_asset.dof_count),
    }


def observation(
    plant: FakePlant,
    *,
    phase: MatchPhase = MatchPhase.PLAY,
    can_act: bool = True,
    ball: bool = True,
    generation: int = 0,
    paused: bool = False,
) -> SeatObservation:
    from robocup_core.contracts import BallObservation, BallSource

    ball_obs = (
        BallObservation(visible=True, position_robot=(0.8, 0.0), confidence=1.0, source=BallSource.CAMERA)
        if ball
        else BallObservation()
    )
    return SeatObservation(
        seat=plant.robot_id,
        sim_time=plant.sim_time,
        proprio=plant.read_proprio(),
        ball=ball_obs,
        match=PublicMatchState(phase=phase, can_act=can_act, generation=generation, paused=paused),
    )


def make_executor(capabilities, packs, gate=None, guard=None) -> SkillExecutor:
    return SkillExecutor(
        capabilities=capabilities,
        packs=packs,
        gate=gate or AllowAllGate(),
        guard=guard or RecoveryGuard(),
    )


def test_no_pilot_falls_back_to_hold(plant, packs, capability_factory):
    executor = make_executor(capability_factory(), packs)
    command = executor.step(observation(plant), None)
    assert isinstance(command, JointTarget)
    assert executor.active_skill == "hold"
    assert executor.latest_receipt is not None
    assert executor.latest_receipt.skill == "hold"


def test_rule_gate_blocks_motion_outside_play(plant, packs, capability_factory):
    executor = make_executor(capability_factory(), packs, gate=MatchPhaseGate())
    request = SkillCommand("walk", 1, {"vx": 0.5})
    executor.step(observation(plant, phase=MatchPhase.SET, can_act=False), request)
    receipt = executor.latest_receipt
    assert receipt is not None
    assert receipt.skill == "walk"
    assert receipt.phase is SkillPhase.REJECTED
    assert receipt.reason == "motion_blocked:set"
    assert executor.active_skill == "hold"
    assert executor.last_step_receipt.skill == "hold"


def test_rule_gate_stops_an_already_running_walk(plant, packs, capability_factory):
    executor = make_executor(capability_factory(), packs, gate=MatchPhaseGate())
    executor.step(observation(plant), SkillCommand("walk", 31, {"vx": 0.4}))
    executor.step(observation(plant, phase=MatchPhase.SET, can_act=False), None)
    assert executor.active_skill == "hold"
    assert executor.latest_receipt.seq == 31
    assert executor.latest_receipt.reason == "motion_blocked:set"


def test_generation_change_stops_continued_motion(plant, packs, capability_factory):
    executor = make_executor(capability_factory(), packs, gate=MatchPhaseGate())
    executor.step(observation(plant), SkillCommand("walk", 31, {"vx": 0.4}))
    executor.step(observation(plant, generation=1), None)
    assert executor.active_skill == "hold"
    assert executor.latest_receipt.reason == "match_restarted"


def test_manual_recovery_keeps_its_receipt_and_survives_handoff(plant, packs, capability_factory):
    executor = make_executor(capability_factory(), packs)
    executor.step(observation(plant), SkillCommand("get_up", 73, {"trigger_manual": True}))
    executor.stand_down("control_taken")
    executor.step(observation(plant), None)
    assert executor.latest_receipt.seq == 73
    assert executor.latest_receipt.phase is SkillPhase.SUCCEEDED
    assert packs["get_up"].enters == 1


def test_walk_parameter_envelope_is_enforced(plant, packs, capability_factory):
    executor = make_executor(capability_factory(), packs)
    receipt = None
    executor.step(observation(plant), SkillCommand("walk", 1, {"vx": 10.0}))
    receipt = executor.latest_receipt
    assert receipt is not None
    assert receipt.phase is SkillPhase.REJECTED
    assert "invalid_params" in receipt.reason
    assert executor.active_skill == "hold"


def test_unknown_skill_is_rejected_not_ignored(plant, packs, capability_factory):
    executor = make_executor(capability_factory(), packs)
    executor.step(observation(plant), SkillCommand("teleport", 1, {}))
    assert executor.latest_receipt is not None
    assert executor.latest_receipt.reason == "unknown_skill"


def test_raw_joint_requires_an_explicit_timeout(plant, packs, capability_factory):
    executor = make_executor(capability_factory(), packs)
    request = SkillCommand("raw_joint", 1, {"q_des": [0.0] * t2_dof(packs)})
    executor.step(observation(plant), request)
    assert executor.latest_receipt is not None
    assert executor.latest_receipt.reason == "raw_joint_requires_timeout"


def test_raw_joint_streams_then_times_out(plant, packs, capability_factory):
    executor = make_executor(capability_factory(), packs)
    dof = t2_dof(packs)
    request = SkillCommand("raw_joint", 2, {"q_des": [0.1] * dof}, timeout_s=0.2)
    command = executor.step(observation(plant), request)
    assert isinstance(command, JointTarget)
    assert executor.active_skill == "raw_joint"
    assert executor.latest_receipt.phase is SkillPhase.RUNNING

    plant.advance(0.3)
    executor.step(observation(plant), None)
    assert executor.latest_receipt is not None
    assert executor.latest_receipt.phase is SkillPhase.EXPIRED
    assert executor.active_skill == "hold"


def test_fall_preempts_the_pilot_and_reports_recovery_outcome(plant, packs, capability_factory):
    guard = RecoveryGuard(RecoveryConfig(falling_latch_s=0.0, request_cooldown_s=0.0))
    executor = make_executor(capability_factory(), packs, guard=guard)
    walking = SkillCommand("walk", 1, {"vx": 0.5})

    executor.step(observation(plant), walking)
    assert executor.active_skill == "walk"

    plant.set_fallen()
    plant.advance(0.02)
    executor.step(observation(plant), walking)
    plant.advance(0.02)
    executor.step(observation(plant), walking)
    assert executor.active_skill == "get_up"
    assert executor.latest_receipt is not None
    assert executor.latest_receipt.skill == "get_up"

    plant.advance(0.02)
    executor.step(observation(plant), walking)
    plant.advance(0.02)
    executor.step(observation(plant), walking)
    assert executor.latest_receipt is not None
    assert executor.latest_receipt.phase is SkillPhase.SUCCEEDED
    assert executor.last_step_receipt.skill == "walk"
    assert guard.state is RecoveryState.READY


def test_rule_gate_waits_to_start_recovery_and_can_interrupt_it(plant, packs, capability_factory):
    guard = RecoveryGuard(RecoveryConfig(falling_latch_s=0, request_cooldown_s=0))
    executor = make_executor(
        capability_factory(), packs, guard=guard,
        gate=MatchPhaseGate(exempt_skills=("hold",), recover_in_set=True),
    )
    plant.set_fallen()
    for _ in range(3):
        plant.advance(0.02)
        executor.step(observation(plant, phase=MatchPhase.READY, can_act=False), None)
    assert guard.state is RecoveryState.FALLEN
    assert guard.attempts == 0
    assert executor.active_skill == "hold"

    executor.step(observation(plant, phase=MatchPhase.SET, can_act=False), None)
    assert guard.state is RecoveryState.RECOVERING
    assert executor.active_skill == "get_up"
    executor.step(observation(plant, phase=MatchPhase.SET, can_act=False, paused=True), None)
    assert guard.state is RecoveryState.FALLEN
    assert executor.active_skill == "hold"
    executor.step(observation(plant, phase=MatchPhase.PLAY), None)
    assert guard.state is RecoveryState.RECOVERING
    assert executor.active_skill == "get_up"


@pytest.mark.parametrize("retry", [False, True])
def test_failed_get_up_survives_handoff_and_brief_upright_pose(plant, packs, capability_factory, retry):
    guard = RecoveryGuard(RecoveryConfig(
        falling_latch_s=0, fallen_latch_s=.15, max_attempts=1, retry_after_cooldown=retry,
    ))
    executor = make_executor(capability_factory(), packs, guard=guard)
    pack = packs["get_up"]
    pack.terminal_phase = SkillPhase.FAILED

    def step(t):
        plant.sim_time = t
        executor.step(observation(plant), None)
        return executor.active_skill

    plant.set_fallen()
    assert [step(t) for t in (0, .02, .16)] == ["hold"] * 3
    assert step(.18) == "get_up"
    assert step(4.0) == "get_up"
    executor.stand_down("control_taken")
    assert guard.state is RecoveryState.FAILED
    assert guard.retry_at == (6.0 if retry else None)
    assert step(4.02) == step(4.04) == "hold"
    plant.upright_cos = 1
    assert step(4.06) == "hold"
    assert guard.attempts == 1 and guard.fallen_for_s == 0
    plant.set_fallen()
    assert step(4.08) == step(4.1) == step(5.99) == "hold"
    assert step(6.0) == ("get_up" if retry else "hold")
    if not retry:
        assert step(30.0) == "hold"
    assert pack.enters == 1 + int(retry)


def test_recovery_pack_missing_from_catalogue_is_safe(plant, packs, capability_factory):
    reduced = {name: pack for name, pack in packs.items() if name != "get_up"}
    executor = make_executor(capability_factory(), reduced)
    plant.set_fallen()
    executor.step(observation(plant), None)
    assert executor.latest_receipt is not None
    assert executor.latest_receipt.skill == "hold"


def t2_dof(packs: dict) -> int:
    return packs["hold"].profile.dof_count


def test_stand_down_stops_streaming_immediately(plant, packs, capability_factory):
    """Releasing control must not wait for the streaming watchdog."""

    executor = make_executor(capability_factory(), packs)
    executor.step(observation(plant), SkillCommand("walk", 1, {"vx": 0.5}))
    assert executor.active_skill == "walk"

    executor.stand_down("control_released")
    executor.step(observation(plant), None)
    assert executor.active_skill == "hold"


def test_affordances_carry_parameters(plant, packs, capability_factory):
    executor = make_executor(capability_factory(), packs)
    observation_ = observation(plant)
    affordances = {item.skill: item for item in executor.affordances(observation_)}

    assert affordances["walk"].allowed is True
    assert affordances["walk"].params["limits"]["vx"] == [-1.5, 3.0]
    assert affordances["shoot"].params["ball_visible"] is True
    assert affordances["get_up"].params["fallen"] is False

    hidden = observation(plant, ball=False)
    affordances = {item.skill: item for item in executor.affordances(hidden)}
    assert affordances["shoot"].params["ball_visible"] is False
    payload = affordances["walk"].to_payload()
    assert payload["params"]["limits"]["vtheta"] == [-2.0, 2.0]


def test_raw_joint_is_blocked_outside_play(plant, packs, capability_factory):
    executor = make_executor(capability_factory(), packs, gate=MatchPhaseGate())
    request = SkillCommand(
        "raw_joint",
        1,
        {"q_des": [0.0] * t2_dof(packs)},
        timeout_s=0.2,
    )
    executor.step(observation(plant, phase=MatchPhase.SET, can_act=False), request)
    receipt = executor.latest_receipt
    assert receipt is not None
    assert receipt.phase is SkillPhase.REJECTED
    assert receipt.reason == "motion_blocked:set"
    assert executor.active_skill == "hold"


def test_command_timeout_overrides_the_spec_watchdog(plant, packs, capability_factory):
    """A per-command timeout must win over the pack's default watchdog."""

    executor = make_executor(capability_factory(), packs)
    executor.step(observation(plant), SkillCommand("walk", 1, {"vx": 0.4}, timeout_s=0.1))
    assert executor.active_skill == "walk"

    plant.advance(0.2)  # past the command timeout, far below walk's 1.0 s default
    executor.step(observation(plant), None)
    receipt = executor.latest_receipt
    assert receipt is not None
    assert receipt.phase is SkillPhase.EXPIRED
    assert executor.active_skill == "hold"


def test_a_new_command_restarts_the_same_task(plant, packs, capability_factory):
    executor = make_executor(capability_factory(), packs)
    recovery = packs["get_up"]
    executor.step(observation(plant), SkillCommand("get_up", 1, {"trigger_manual": True}))
    assert recovery.spec.kind is SkillKind.TASK
    assert recovery.enters == 1

    executor.step(observation(plant), SkillCommand("get_up", 2, {"trigger_manual": True}))
    assert recovery.enters == 2  # restarted, not silently ignored
    assert recovery.steps == 1  # its internal timer restarted too
