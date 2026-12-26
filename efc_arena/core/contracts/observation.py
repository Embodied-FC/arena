"""Robot-local observation: everything one pilot is allowed to know.

This is the anti-cheat boundary.  Global truth lives in
:class:`efc_arena.core.contracts.rules.WorldSnapshot` and never appears here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping

import numpy as np

from .embodiment import ProprioState
from .pose import Pose2D
from .rules import MatchPhase


class BallSource(Enum):
    NONE = "none"
    SIM_TRUTH = "sim_truth"
    CAMERA = "camera"
    TEAM_RADIO = "team_radio"


@dataclass(frozen=True, slots=True)
class BallObservation:
    """Ball as this robot sees it, in metres.

    ``position_camera_flu`` is an optional camera measurement at exposure
    time (forward, left, up), not a reconstruction from robot-frame XY.
    """

    visible: bool = False
    position_robot: tuple[float, float] | None = None
    velocity_robot: tuple[float, float] | None = None
    confidence: float = 0.0
    age_s: float = 0.0
    source: BallSource = BallSource.NONE
    position_camera_flu: tuple[float, float, float] | None = None

    def __post_init__(self) -> None:
        if not 0.0 <= float(self.confidence) <= 1.0:
            raise ValueError("BallObservation.confidence must be within [0, 1]")
        if self.visible and self.position_robot is None:
            raise ValueError("BallObservation.position_robot is required while visible")
        if self.position_robot is not None:
            values = np.asarray(self.position_robot, dtype=np.float64)
            if values.shape != (2,) or not np.isfinite(values).all():
                raise ValueError("BallObservation.position_robot must be two finite values")
            object.__setattr__(self, "position_robot", (float(values[0]), float(values[1])))
        if self.position_camera_flu is not None:
            values = np.asarray(self.position_camera_flu, dtype=np.float64)
            if values.shape != (3,) or not np.isfinite(values).all():
                raise ValueError("BallObservation.position_camera_flu must be three finite values")
            object.__setattr__(self, "position_camera_flu", tuple(map(float, values)))

    @property
    def position_array(self) -> np.ndarray:
        if self.position_robot is None:
            return np.zeros(2, dtype=np.float64)
        return np.asarray(self.position_robot, dtype=np.float64)


@dataclass(frozen=True, slots=True)
class VisibleRobot:
    """A teammate or opponent this robot currently perceives."""

    robot_id: str
    team_id: int
    position: tuple[float, float]
    yaw: float = 0.0
    visible: bool = True
    age_s: float = 0.0
    pose_2d: Pose2D | None = None


@dataclass(frozen=True, slots=True)
class RefereeNotice:
    """Public referee decision without world positions or touch history."""

    seq: int
    generation: int
    kind: str
    team: int | None = None
    robot_id: str | None = None
    detail: str = ""


@dataclass(frozen=True, slots=True)
class PublicMatchState:
    """Board information every participant is entitled to."""

    phase: MatchPhase = MatchPhase.INITIAL
    score: tuple[int, int] = (0, 0)
    clock_s: float = 0.0
    can_act: bool = False
    generation: int = 0
    set_play: str = "none"
    set_play_team: int | None = None
    paused: bool = False
    penalty: str | None = None
    referee_notices: tuple[RefereeNotice, ...] = ()

    def status_key(self) -> tuple[object, ...]:
        """Discrete status, excluding the continuously updated clock."""
        return (
            self.phase, self.score, self.can_act, self.generation,
            self.set_play, self.set_play_team, self.paused, self.penalty,
            self.referee_notices,
        )


@dataclass(frozen=True, slots=True)
class RobotObservation:
    """One robot's perception frame plus the public board."""

    robot_id: str
    sim_time: float
    proprio: ProprioState
    ball: BallObservation = field(default_factory=BallObservation)
    match: PublicMatchState = field(default_factory=PublicMatchState)
    players: tuple[VisibleRobot, ...] = ()
    team_radio: tuple[Mapping[str, Any], ...] = ()
    head_target: tuple[float, float] | None = None
    goal_robot: tuple[float, float] | None = None
    api_version: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.robot_id, str) or not self.robot_id.strip():
            raise ValueError("RobotObservation.robot_id must not be empty")

    @property
    def can_act(self) -> bool:
        return bool(self.match.can_act and self.match.phase is MatchPhase.PLAY)

    def require_ball(self, max_age_s: float | None = None) -> BallObservation:
        """Return the ball or raise if the robot cannot see it."""

        if not self.ball.visible:
            raise ValueError("ball_not_visible")
        if max_age_s is not None and self.ball.age_s > max_age_s:
            raise ValueError("ball_observation_stale")
        return self.ball

    def teammate(self, robot_id: str) -> VisibleRobot | None:
        return next((robot for robot in self.players if robot.robot_id == robot_id), None)
