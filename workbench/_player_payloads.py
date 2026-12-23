"""Browser player commands, capabilities, and observation payloads."""

from __future__ import annotations

from typing import Any, Mapping

from robocup_core.contracts.control import RobotCapabilities
from robocup_core.contracts.skills import SkillCommand, SkillParamError, SkillSpec

from ._observation_payloads import (
    match_status_payload as match_status_payload,
    observation_payload as observation_payload,
    receipt_payload as receipt_payload,
    referee_notices_payload as referee_notices_payload,
)


def skills_payload(specs: Mapping[str, SkillSpec]) -> dict[str, Any]:
    return {
        name: {
            "kind": spec.kind.value,
            "rate_hz": float(spec.rate_hz),
            "priority": int(spec.priority),
            "backends": [backend.value for backend in spec.backends],
            "required_sensors": list(spec.required_sensors),
            "params": dict(spec.params),
            "watchdog_s": spec.watchdog_s,
        }
        for name, spec in specs.items()
    }


def capabilities_payload(capabilities: RobotCapabilities) -> dict[str, Any]:
    payload = capabilities.to_payload()
    payload["skills"] = skills_payload(capabilities.skills)
    return payload


def command_from_payload(payload: Any) -> SkillCommand:
    """Parse a browser command, including its per-connection sequence number."""

    if not isinstance(payload, Mapping):
        raise SkillParamError("command payload must be an object")
    skill = payload.get("skill")
    if not isinstance(skill, str) or not skill:
        raise SkillParamError("command.skill must be a non-empty string")
    raw_seq = payload.get("seq")
    if isinstance(raw_seq, bool) or not isinstance(raw_seq, int) or raw_seq < 0:
        raise SkillParamError("command.seq must be a non-negative integer")
    params = payload.get("params", {})
    if not isinstance(params, Mapping):
        raise SkillParamError("command.params must be an object")
    timeout = payload.get("timeout_s")
    if timeout is not None and not isinstance(timeout, (int, float)):
        raise SkillParamError("command.timeout_s must be a number or null")
    return SkillCommand(
        skill=skill,
        seq=int(raw_seq),
        params=dict(params),
        timeout_s=None if timeout is None else float(timeout),
    )
