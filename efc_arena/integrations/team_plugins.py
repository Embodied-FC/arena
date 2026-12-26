"""Opt-in, in-process team policies for software robots."""

from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module
from typing import Any, Callable, Mapping

from efc_arena.core.contracts import ControlSource, RobotObservation

TeamBroadcast = Callable[[Mapping[str, Any] | None], None]
PilotTelemetry = Callable[[RobotObservation, dict], bool]
PilotDecisionSignal = Callable[[RobotObservation], None]


@dataclass(frozen=True, slots=True)
class RobotPilotContext:
    """Static robot metadata. Live data arrives only through ControlSource."""

    robot_id: str
    team_id: int
    roster: Mapping[str, int]
    pitch: str
    half_length: float
    half_width: float
    goal_width: float
    robot_family: str
    transmit: TeamBroadcast | None = None
    telemetry: PilotTelemetry | None = None
    decision_signal: PilotDecisionSignal | None = None


RobotPilotFactory = Callable[[RobotPilotContext], ControlSource]


def load_pilot_factory(spec: str) -> RobotPilotFactory:
    """Resolve an explicitly selected, installed Python factory."""
    module, sep, name = spec.partition(":")
    if not sep or not name.isidentifier() or not all(part.isidentifier() for part in module.split(".")):
        raise ValueError(f"invalid policy {spec!r}; expected module:factory")
    try:
        factory = getattr(import_module(module), name)
    except (ImportError, AttributeError) as exc:
        raise ValueError(f"cannot load policy {spec!r}: {exc}") from exc
    if not callable(factory):
        raise ValueError(f"policy {spec!r} is not callable")
    return factory
