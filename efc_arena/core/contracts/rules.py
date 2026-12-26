"""Layer 4 contracts: match phase, rule gating and arena administration.

The rule gate is the last checkpoint before a command reaches a skill pack, so
neither a human spamming keys nor a hallucinating agent can bypass "SET means
stand still" or a referee penalty.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Mapping, Protocol

if TYPE_CHECKING:  # pragma: no cover - import cycle only for typing
    from .observation import RobotObservation
    from .skills import SkillCommand


class MatchPhase(Enum):
    INITIAL = "initial"
    READY = "ready"
    SET = "set"
    PLAY = "play"
    FINISHED = "finished"

    @property
    def motion_allowed(self) -> bool:
        return self is MatchPhase.PLAY


class SessionMode(Enum):
    """Privilege profile of a whole run; gates debug-only administration."""

    OFFICIAL_MATCH = "official_match"
    INTERACTIVE = "interactive"
    TRAINING_DEBUG = "training_debug"


@dataclass(frozen=True, slots=True)
class GateDecision:
    """Outcome of the final rule check."""

    allowed: bool
    override: "SkillCommand | None" = None
    reason: str = ""

    @classmethod
    def allow(cls) -> "GateDecision":
        return cls(allowed=True)

    @classmethod
    def replace(cls, command: "SkillCommand", reason: str) -> "GateDecision":
        return cls(allowed=False, override=command, reason=reason)

    @classmethod
    def deny(cls, reason: str) -> "GateDecision":
        return cls(allowed=False, override=None, reason=reason)


class CommandRuleGate(Protocol):
    """Final execution-boundary policy.

    ``evaluate`` sees the robot-local observation, never global truth.  A gate
    may allow the request, replace it (for example with ``hold`` in SET), or
    deny it outright.
    """

    def evaluate(
        self,
        observation: "RobotObservation",
        requested: "SkillCommand | None",
    ) -> GateDecision: ...


@dataclass(frozen=True, slots=True)
class WorldSnapshot:
    """Read-only global truth: referee, recorder and spectator only."""

    sim_time: float
    phase: MatchPhase
    score: tuple[int, int]
    ball_world: tuple[float, float, float]
    robots_world: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    generation: int = 0


class AdminVerb(Enum):
    """Privileged operations available through the arena admin surface."""

    REFEREE = "referee"
    RESET_EPISODE = "reset_episode"
    PLACE_ROBOT = "place_robot"
    PLACE_BALL = "place_ball"
    SET_PHYSICS = "set_physics"
    PAUSE = "pause"
    STEP = "step"


@dataclass(frozen=True, slots=True)
class AdminCommand:
    verb: AdminVerb
    params: Mapping[str, Any] = field(default_factory=dict)
    issuer: str = ""


class ArenaAdminSource(Protocol):
    """Anything allowed to referee, place bodies or tune the world.

    GameController adapters, the physics auto-referee, the human debug console
    and an LLM referee are all just implementations of this protocol; which
    verbs they may use is decided by :class:`SessionMode`.
    """

    @property
    def source_id(self) -> str: ...

    def poll_admin_command(self) -> AdminCommand | None: ...
