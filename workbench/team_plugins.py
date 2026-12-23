"""Opt-in, in-process team policies for software seats."""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass, replace
from functools import lru_cache
from importlib import import_module
from typing import Any, Callable, Mapping

from robocup_core.contracts import ControlSource, SeatObservation

TeamBroadcast = Callable[[Mapping[str, Any] | None], None]
Point = tuple[float, float]


@dataclass(frozen=True, slots=True)
class SeatPilotContext:
    """Static seat metadata. Live data arrives only through ControlSource."""

    seat: str
    team_id: int
    roster: Mapping[str, int]
    pitch: str
    half_length: float
    half_width: float
    goal_width: float
    robot_family: str
    transmit: TeamBroadcast | None = None


SeatPilotFactory = Callable[[SeatPilotContext], ControlSource]


def load_pilot_factory(spec: str) -> SeatPilotFactory:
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


@dataclass(frozen=True, slots=True)
class DecisionTrace:
    """Optional private replay annotation returned by a pilot's decision_trace method."""

    generation: int
    sim_time: float
    intent: str
    seq: int | None = None
    receiver: str | None = None
    target: Point | None = None
    ball_source: str = "unknown"
    ball_observed_at: float | None = None
    memory: Point | None = None
    estimate: Point | None = None
    forecast: Point | None = None
    candidates: tuple[Mapping[str, Any], ...] = ()


@lru_cache(maxsize=128)
def _warn_bad_trace(policy_type: type, error_type: type) -> None:
    logging.getLogger(__name__).warning(
        "Ignoring invalid decision annotations from %s.%s (%s)",
        policy_type.__module__, policy_type.__qualname__, error_type.__name__, exc_info=True,
    )


def read_decision_trace(source: ControlSource | None, obs: SeatObservation, *,
                        include_candidates: bool = True) -> DecisionTrace | None:
    if not obs.can_act:
        return None
    try:
        trace_fn = getattr(source, "decision_trace", None)
        if not callable(trace_fn) or (trace := trace_fn(obs)) is None:
            return None
        if not isinstance(trace, DecisionTrace):
            raise TypeError("decision_trace must return DecisionTrace or None")
        if trace.generation != obs.match.generation:
            return None
        if not math.isfinite(trace.sim_time) or (
            trace.ball_observed_at is not None and not math.isfinite(trace.ball_observed_at)
        ):
            raise ValueError("decision trace timestamps must be finite")
        if not isinstance(trace.intent, str) or not isinstance(trace.ball_source, str) or (
            trace.receiver is not None and not isinstance(trace.receiver, str)
        ) or (trace.seq is not None and type(trace.seq) is not int):
            raise TypeError("invalid decision trace labels or sequence")
        points = {}
        for key in ("target", "memory", "estimate", "forecast"):
            point = getattr(trace, key)
            if point is not None:
                x, y = point
                if not (math.isfinite(x) and math.isfinite(y)):
                    raise ValueError("decision trace points must have two finite coordinates")
                points[key] = (float(x), float(y))
        candidates = (
            tuple(json.loads(json.dumps([dict(candidate) for candidate in trace.candidates], allow_nan=False)))
            if include_candidates and trace.candidates else ()
        )
        return replace(
            trace, sim_time=float(trace.sim_time), candidates=candidates,
            ball_observed_at=None if trace.ball_observed_at is None else float(trace.ball_observed_at),
            **points,
        )
    except Exception as exc:
        # Optional observability failures do not interrupt physical play.
        _warn_bad_trace(type(source), type(exc))
        return None
