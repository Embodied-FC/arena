"""Bridge between the arena state machine and a robot's observation.

The sensor provider owns perception; the arena owns the board.  This wrapper only
overrides the public match fields so a pilot sees the arena's authoritative
phase, score and penalty state instead of a stale copy.
"""

from __future__ import annotations

from dataclasses import replace

from ..contracts.embodiment import ProprioState
from ..contracts.observation import RobotObservation
from ..contracts.sensors import SensorProvider
from .engine import MatchEngine


class ArenaRobotProvider:
    """Decorates any ``SensorProvider`` with the robot's arena state."""

    def __init__(self, engine: MatchEngine, inner: SensorProvider) -> None:
        self._engine = engine
        self._inner = inner

    def observe(self, robot_id: str, proprio: ProprioState) -> RobotObservation:
        observation = self._inner.observe(robot_id, proprio)
        if observation.robot_id != robot_id:
            raise ValueError(f"sensor returned an observation for {observation.robot_id!r}, expected {robot_id!r}")
        return replace(observation, match=self._engine.public_state(robot_id))
