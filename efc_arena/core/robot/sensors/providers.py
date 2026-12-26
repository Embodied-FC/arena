"""Sensor providers.

A provider turns backend samples into a :class:`RobotObservation`.  The scripted
provider is not a toy: replay, scenario authoring and unit tests all need a
deterministic robot view without booting MuJoCo.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Mapping, Any

from ...contracts import (
    BallObservation,
    ProprioState,
    PublicMatchState,
    RobotObservation,
    VisibleRobot,
)


@dataclass(slots=True)
class ScriptedSensorProvider:
    """Deterministic provider for tests, replay and scenario fixtures."""

    robot_id: str = "blue_1"
    ball: BallObservation = field(default_factory=BallObservation)
    match: PublicMatchState = field(default_factory=PublicMatchState)
    players: tuple[VisibleRobot, ...] = ()
    team_radio: tuple[Mapping[str, Any], ...] = ()
    head_target: tuple[float, float] | None = None
    goal_robot: tuple[float, float] | None = None

    def observe(self, robot_id: str, proprio: ProprioState) -> RobotObservation:
        return RobotObservation(
            robot_id=robot_id or self.robot_id,
            sim_time=proprio.sim_time,
            proprio=proprio,
            ball=self.ball,
            match=self.match,
            players=self.players,
            team_radio=self.team_radio,
            head_target=self.head_target,
            goal_robot=self.goal_robot,
        )

    def set_ball(self, ball: BallObservation) -> None:
        self.ball = ball

    def set_match(self, match: PublicMatchState) -> None:
        self.match = match

    def with_robot(self, robot_id: str) -> "ScriptedSensorProvider":
        return replace(self, robot_id=robot_id)


class CompositeSensorProvider:
    """Pulls named samples from registered feeds and merges them per robot.

    Stage 1 keeps this intentionally small: the MuJoCo backend only needs to
    supply ball/odometry/match samples, everything else already lives on
    :class:`ProprioState`.  Later stages add camera and detection fusion here
    without changing skill packs.
    """

    def __init__(self, *, robot_id: str, clock=None) -> None:
        self.robot_id = robot_id
        self._ball: BallObservation = BallObservation()
        self._match: PublicMatchState = PublicMatchState()
        self._players: tuple[VisibleRobot, ...] = ()
        self._radio: tuple[Mapping[str, Any], ...] = ()

    def update_ball(self, ball: BallObservation) -> None:
        self._ball = ball

    def update_match(self, match: PublicMatchState) -> None:
        self._match = match

    def update_players(self, players: tuple[VisibleRobot, ...]) -> None:
        self._players = players

    def update_radio(self, radio: tuple[Mapping[str, Any], ...]) -> None:
        self._radio = radio

    def observe(self, robot_id: str, proprio: ProprioState) -> RobotObservation:
        return RobotObservation(
            robot_id=robot_id or self.robot_id,
            sim_time=proprio.sim_time,
            proprio=proprio,
            ball=self._ball,
            match=self._match,
            players=self._players,
            team_radio=self._radio,
        )
