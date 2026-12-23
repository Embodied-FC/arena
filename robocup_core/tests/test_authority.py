"""Control authority tests: one pilot per seat, leases, forced takeover."""

from __future__ import annotations

import numpy as np
import pytest

from robocup_core.contracts import (
    BackendKind,
    PilotKind,
    ProprioState,
    RobotCapabilities,
    SeatObservation,
    SkillCommand,
)
from robocup_core.robot.authority import AuthorityError, SingleSourceAuthority
from robocup_core.testing import ScriptedPilot


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def capabilities() -> RobotCapabilities:
    return RobotCapabilities(
        robot_id="blue_1",
        profile_key="t2/v1p2-games-2026",
        backend=BackendKind.MUJOCO,
    )


def observation(sim_time: float = 0.0) -> SeatObservation:
    return SeatObservation(
        seat="blue_1",
        sim_time=sim_time,
        proprio=ProprioState(
            sim_time=sim_time,
            dof_pos=np.zeros(4),
            dof_vel=np.zeros(4),
            base_ang_vel=np.zeros(3),
            projected_gravity=np.asarray((0.0, 0.0, -1.0)),
        ),
    )


def authority(clock: FakeClock | None = None) -> SingleSourceAuthority:
    return SingleSourceAuthority(capabilities(), lease_timeout_s=5.0, clock=clock or FakeClock())


def test_claim_grants_and_notifies_pilot():
    authority_ = authority()
    pilot = ScriptedPilot()
    assert authority_.claim(pilot) is True
    assert authority_.active_identity is not None
    assert authority_.active_identity.pilot_id == "test:scripted"
    assert pilot.claimed_with is not None
    assert pilot.claimed_with.robot_id == "blue_1"


def test_second_pilot_cannot_steal_without_force():
    authority_ = authority()
    first = ScriptedPilot("human:alice", PilotKind.HUMAN)
    second = ScriptedPilot("agent:qwen", PilotKind.LLM_AGENT)
    assert authority_.claim(first) is True
    assert authority_.claim(second) is False
    assert authority_.active_identity.pilot_id == "human:alice"
    assert second.claimed_with is None


def test_forced_claim_preempts_and_notifies_previous_pilot():
    authority_ = authority()
    first = ScriptedPilot("agent:qwen", PilotKind.LLM_AGENT)
    human = ScriptedPilot("human:alice", PilotKind.HUMAN)
    authority_.claim(first)
    assert authority_.claim(human, force=True) is True
    assert first.released_reason == "preempted"
    assert authority_.active_identity.pilot_id == "human:alice"


def test_release_requires_the_owning_pilot_id():
    authority_ = authority()
    pilot = ScriptedPilot("human:alice", PilotKind.HUMAN)
    authority_.claim(pilot)
    assert authority_.release("agent:qwen") is False
    assert authority_.release("human:alice", "left_seat") is True
    assert pilot.released_reason == "left_seat"
    assert authority_.active_source is None


def test_lease_expiry_drops_the_pilot():
    clock = FakeClock()
    authority_ = authority(clock)
    pilot = ScriptedPilot("agent:qwen", PilotKind.LLM_AGENT)
    authority_.claim(pilot)
    clock.advance(4.0)
    assert authority_.expire_if_stale() is False
    assert authority_.heartbeat() is True
    clock.advance(4.0)
    assert authority_.expire_if_stale() is False
    assert authority_.active_source is pilot
    clock.advance(2.0)
    assert authority_.expire_if_stale() is True
    assert pilot.released_reason == "lease_expired"
    assert authority_.active_source is None


def test_poll_forwards_pilot_commands():
    authority_ = authority()
    command = SkillCommand(skill="walk", seq=3, params={"vx": 0.5})
    pilot = ScriptedPilot("bt:blue_1", PilotKind.BEHAVIOR_TREE, (command,))
    authority_.claim(pilot)
    polled = authority_.poll(observation(1.0), None)
    assert polled is command
    assert authority_.poll(observation(1.1), None) is None


def test_claim_requires_identity():
    authority_ = authority()

    class Identityless:
        identity = None
        def on_claimed(self, capabilities):  # pragma: no cover - not reached
            pass
        def on_released(self, reason):  # pragma: no cover - not reached
            pass
        def poll_command(self, observation, receipt):  # pragma: no cover - not reached
            return None

    with pytest.raises((AuthorityError, AttributeError)):
        authority_.claim(Identityless())  # type: ignore[arg-type]
