"""Layer 2 contracts: pluggable control packs ("skills").

A skill pack owns the whole loop for one capability: parameter validation,
observation assembly, policy/history state, and the actuator command.  Pilots
(human, behavior tree, agent) never see joints unless they explicitly claim the
``raw_joint`` pack.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Protocol

from .embodiment import ActuatorCommand, BackendKind


class SkillKind(Enum):
    """How a skill ends.

    ``STREAMING`` keeps running until a newer command supersedes it or its
    watchdog expires (walk, head, raw joints).  ``TASK`` runs to a terminal
    phase and reports the outcome (shoot, get_up, chase).
    """

    STREAMING = "streaming"
    TASK = "task"


class SkillPhase(Enum):
    IDLE = "idle"
    ACCEPTED = "accepted"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    REJECTED = "rejected"
    PREEMPTED = "preempted"
    EXPIRED = "expired"

    @property
    def terminal(self) -> bool:
        return self in _TERMINAL_PHASES


_TERMINAL_PHASES = frozenset(
    {
        SkillPhase.SUCCEEDED,
        SkillPhase.FAILED,
        SkillPhase.REJECTED,
        SkillPhase.PREEMPTED,
        SkillPhase.EXPIRED,
    }
)


class SkillParamError(ValueError):
    """Raised by a skill pack when a command parameter is invalid."""


@dataclass(frozen=True, slots=True)
class SkillSpec:
    """Static description advertised to pilots and the GUI."""

    name: str
    kind: SkillKind
    rate_hz: float
    priority: int
    required_sensors: tuple[str, ...] = ()
    backends: tuple[BackendKind, ...] = (
        BackendKind.MUJOCO,
        BackendKind.REAL_LOWCMD,
        BackendKind.REAL_HIGHCMD,
    )
    params: Mapping[str, Any] = field(default_factory=dict)
    exclusive: bool = True
    watchdog_s: float | None = None

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("SkillSpec.name must not be empty")
        if self.rate_hz <= 0.0:
            raise ValueError(f"{self.name}.rate_hz must be positive")
        if self.priority < 0:
            raise ValueError(f"{self.name}.priority must not be negative")
        if not self.backends:
            raise ValueError(f"{self.name}.backends must not be empty")
        if self.kind is SkillKind.STREAMING and self.watchdog_s is None:
            object.__setattr__(self, "watchdog_s", 0.5)

    def supports(self, backend: BackendKind) -> bool:
        return backend in self.backends


@dataclass(frozen=True, slots=True)
class SkillCommand:
    """One pilot request.  ``seq`` is monotonic per pilot and deduplicates resends."""

    skill: str
    seq: int
    params: Mapping[str, Any] = field(default_factory=dict)
    issued_sim_time: float = 0.0
    timeout_s: float | None = None
    issuer: str = ""

    def __post_init__(self) -> None:
        if not self.skill:
            raise ValueError("SkillCommand.skill must not be empty")
        if self.seq < 0:
            raise ValueError("SkillCommand.seq must not be negative")


@dataclass(frozen=True, slots=True)
class SkillReceipt:
    """Executor-level outcome, the single feedback channel for every pilot."""

    skill: str
    seq: int
    phase: SkillPhase
    reason: str = ""
    sim_time: float = 0.0
    metrics: Mapping[str, float] = field(default_factory=dict)

    @property
    def terminal(self) -> bool:
        return self.phase.terminal

    def to_payload(self) -> dict[str, Any]:
        return {
            "skill": self.skill,
            "seq": int(self.seq),
            "phase": self.phase.value,
            "reason": self.reason,
            "sim_time_s": float(self.sim_time),
            "metrics": {key: float(value) for key, value in self.metrics.items()},
        }


@dataclass(frozen=True, slots=True)
class Affordance:
    """Server-side answer to "may this seat use this skill right now?"."""

    skill: str
    allowed: bool
    reason: str = ""
    params: Mapping[str, Any] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"name": self.skill, "allowed": self.allowed}
        if self.reason:
            payload["reason"] = self.reason
        if self.params:
            payload["params"] = dict(self.params)
        return payload


class SkillPack(Protocol):
    """A registered control pack."""

    @property
    def spec(self) -> SkillSpec: ...

    def reset(self) -> None: ...

    def can_enter(self, observation: Any, command: SkillCommand) -> tuple[bool, str]: ...

    def on_enter(self, observation: Any, command: SkillCommand) -> None: ...

    def step(self, observation: Any, command: SkillCommand) -> ActuatorCommand: ...

    def status(self) -> SkillReceipt: ...

    def on_exit(self, reason: str) -> None: ...
