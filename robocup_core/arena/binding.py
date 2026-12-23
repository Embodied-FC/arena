"""Bridge between the arena state machine and a seat's observation.

The sensor provider owns perception; the arena owns the board.  This wrapper only
overrides the public match fields so a pilot sees the arena's authoritative
phase, score and penalty state instead of a stale copy.
"""

from __future__ import annotations

from dataclasses import replace

from ..contracts.observation import SeatObservation
from ..contracts.sensors import SensorProvider
from .engine import MatchEngine


class ArenaSeatProvider:
    """Decorates any ``SensorProvider`` with per-seat arena state."""

    def __init__(self, engine: MatchEngine, inner: SensorProvider) -> None:
        self._engine = engine
        self._inner = inner

    def observe(self, robot_id: str, proprio) -> SeatObservation:
        observation = self._inner.observe(robot_id, proprio)
        seat = observation.seat
        if seat not in {spec.seat for spec in self._engine.seats}:
            return observation
        return replace(observation, match=self._engine.public_state(seat))
