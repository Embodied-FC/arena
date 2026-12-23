"""Browser player payloads and queue semantics."""

from __future__ import annotations

import json
import os

import numpy as np
import pytest

os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

from robocup_core.contracts import (
    BackendKind,
    MatchPhase,
    PilotIdentity,
    PilotKind,
    PublicMatchState,
    SkillCommand,
    SkillParamError,
    SkillPhase,
)
from robocup_core.robot.authority import SingleSourceAuthority
from robocup_core.robot.executor import SkillExecutor
from robocup_core.robot.gates import AllowAllGate
from robocup_core.robot.gateway import RobotGateway
from robocup_core.robot.sensors.providers import ScriptedSensorProvider
from robocup_core.robot.skill_registry import default_skill_registry
from robocup_core.testing import FakePlant
from workbench._player_payloads import (
    capabilities_payload,
    command_from_payload,
    observation_payload,
    receipt_payload,
    skills_payload,
)
from workbench._player_queue import QueuedPilot


@pytest.fixture(scope="module")
def seat_packs(t2_asset):
    return default_skill_registry().build(t2_asset, backend=BackendKind.MUJOCO, device="cpu")


@pytest.fixture
def seat(t2_asset, capability_factory, seat_packs):
    for pack in seat_packs.values():
        pack.reset()
    capabilities = capability_factory()
    plant = FakePlant(t2_asset.profile)
    provider = ScriptedSensorProvider(
        match=PublicMatchState(phase=MatchPhase.PLAY, can_act=True)
    )
    authority = SingleSourceAuthority(capabilities, lease_timeout_s=30.0)
    executor = SkillExecutor(capabilities=capabilities, packs=seat_packs, gate=AllowAllGate())
    gateway = RobotGateway(
        plant=plant,
        sensors=provider,
        capabilities=capabilities,
        authority=authority,
        executor=executor,
    )
    return gateway, plant


def test_observation_payload_is_json_safe(seat):
    gateway, plant = seat
    plant.advance(0.02)
    gateway.tick()
    proprio = gateway.observation.proprio
    payload = observation_payload(gateway.observation)
    encoded = json.dumps(payload, allow_nan=False)
    decoded = json.loads(encoded)
    assert decoded["seat"] == "blue_1"
    assert decoded["match"]["phase"] == "play"
    assert decoded["ball"]["visible"] is False
    assert decoded["self"]["upright_cos"] == pytest.approx(1.0)
    assert decoded["self"]["head_yaw"] == pytest.approx(proprio.head_yaw)
    assert decoded["self"]["head_pitch"] == pytest.approx(proprio.head_pitch)


def test_capabilities_and_skills_payload(seat, capability_factory):
    capabilities = capability_factory()
    payload = capabilities_payload(capabilities)
    json.dumps(payload, allow_nan=False)
    assert payload["robot_id"] == "blue_1"
    assert set(payload["skills"]) == {"hold", "walk", "shoot", "shoot_stream", "chase", "dribble", "get_up", "raw_joint"}
    skills = skills_payload(capabilities.skills)
    assert skills["walk"]["watchdog_s"] == 1.0
    assert {"head_yaw", "head_pitch"} <= skills["walk"]["params"].keys()
    assert skills["get_up"]["priority"] > skills["walk"]["priority"]


def test_command_payload_requires_valid_fields():
    command = command_from_payload(
        {"skill": "walk", "seq": 4, "params": {"vx": 0.4}, "timeout_s": 0.2}
    )
    assert command.seq == 4
    assert command.params == {"vx": 0.4}
    assert command.timeout_s == 0.2
    for bad in (
        {"params": {}},
        {"skill": "", "seq": 1},
        {"skill": "walk", "seq": -1},
        {"skill": "walk", "seq": True},
        {"skill": "walk", "seq": 1, "params": [1, 2]},
        {"skill": "walk", "seq": 1, "timeout_s": "soon"},
    ):
        with pytest.raises(SkillParamError):
            command_from_payload(bad)


def test_receipt_payload_is_json_safe():
    receipt = gateway_receipt()
    payload = receipt_payload(receipt)
    assert payload is not None
    json.dumps(payload, allow_nan=False)
    assert payload["phase"] == "running"


def gateway_receipt():
    from robocup_core.contracts import SkillReceipt

    return SkillReceipt(skill="walk", seq=3, phase=SkillPhase.RUNNING, sim_time=0.4)


def test_queued_pilot_dedupes_resends():
    pilot = QueuedPilot(PilotIdentity("agent:test", PilotKind.LLM_AGENT))
    assert pilot.push(SkillCommand("walk", 1, {"vx": 0.2})) is True
    assert pilot.push(SkillCommand("walk", 1, {"vx": 0.2})) is False
    assert pilot.pending_count == 1


def test_queued_pilot_latest_wins_for_the_same_skill():
    pilot = QueuedPilot(PilotIdentity("agent:test", PilotKind.LLM_AGENT))
    pilot.push(SkillCommand("walk", 1, {"vx": 0.2}))
    pilot.push(SkillCommand("walk", 2, {"vx": 0.8}))
    assert pilot.pending_count == 1
    polled = pilot.poll_command(_observation(), None)
    assert polled is not None and polled.seq == 2
    assert polled.params["vx"] == 0.8


def test_queued_pilot_queues_a_different_skill_behind():
    pilot = QueuedPilot(PilotIdentity("agent:test", PilotKind.LLM_AGENT))
    pilot.push(SkillCommand("walk", 1, {"vx": 0.2}))
    pilot.push(SkillCommand("shoot", 2, {"heading_world": 0.0}))
    assert pilot.pending_count == 2
    assert pilot.poll_command(_observation(), None).skill == "walk"
    assert pilot.poll_command(_observation(), None).skill == "shoot"


def test_queued_pilot_rejects_a_stale_seq():
    pilot = QueuedPilot(PilotIdentity("agent:test", PilotKind.LLM_AGENT))
    assert pilot.push(SkillCommand("walk", 5, {"vx": 0.2})) is True
    assert pilot.push(SkillCommand("walk", 3, {"vx": 0.9})) is False
    assert pilot.last_accepted_seq == 5


def test_queued_pilot_clears_on_release():
    pilot = QueuedPilot(PilotIdentity("agent:test", PilotKind.LLM_AGENT))
    pilot.push(SkillCommand("walk", 1, {"vx": 0.2}))
    pilot.on_released("preempted")
    assert pilot.pending_count == 0
    assert pilot.release_reason == "preempted"


def _observation():
    from robocup_core.contracts import ProprioState, SeatObservation

    return SeatObservation(
        seat="blue_1",
        sim_time=0.0,
        proprio=ProprioState(
            sim_time=0.0,
            dof_pos=np.zeros(4),
            dof_vel=np.zeros(4),
            base_ang_vel=np.zeros(3),
            projected_gravity=np.asarray((0.0, 0.0, -1.0)),
        ),
    )
