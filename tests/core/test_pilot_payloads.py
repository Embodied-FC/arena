"""Validation and JSON encoding of Arena's Pilot wire payloads."""

import json

import pytest

from efc_arena.core.contracts import SkillParamError, SkillPhase, SkillReceipt
from efc_arena.integrations.observation_payloads import receipt_payload
from efc_arena.integrations.pilot_payloads import command_from_payload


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
    receipt = SkillReceipt(skill="walk", seq=3, phase=SkillPhase.RUNNING, sim_time=0.4)
    payload = receipt_payload(receipt)
    assert payload is not None
    json.dumps(payload, allow_nan=False)
    assert payload["phase"] == "running"
