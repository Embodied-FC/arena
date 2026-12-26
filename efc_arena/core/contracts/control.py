"""Layer 3 contracts: who is allowed to drive a robot.

A human with a gamepad, a BehaviorTree.CPP brain, an LLM agent and an RL policy
are all the same thing to the core: a named :class:`ControlSource` holding a
lease on exactly one robot.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Mapping, Protocol

from .embodiment import BackendKind
from .sensors import SensorCapability
from .skills import SkillCommand, SkillReceipt, SkillSpec

if TYPE_CHECKING:  # pragma: no cover
    from .observation import RobotObservation


# A stamped LowCmd expires from the time its source state entered the send queue.
COMMAND_TIMEOUT_S = 0.20


def validate_command_cadence(state_hz: float, *, referee_balance: bool) -> None:
    """Reject schedules that cannot sustain mandatory stamped commands even at 1×."""
    if referee_balance and state_hz * COMMAND_TIMEOUT_S <= 1:
        raise ValueError(
            f"state_hz must exceed {1 / COMMAND_TIMEOUT_S:g} with referee_balance: "
            f"each command needs a new state within {COMMAND_TIMEOUT_S * 1000:g} ms"
        )


class PilotKind(Enum):
    HUMAN = "human"
    BEHAVIOR_TREE = "behavior_tree"
    LLM_AGENT = "llm_agent"
    RL_POLICY = "rl_policy"
    SCRIPTED = "scripted"


@dataclass(frozen=True, slots=True)
class PilotIdentity:
    """Stable identity attached to every claim and every recorded command."""

    pilot_id: str
    kind: PilotKind
    display_name: str = ""
    team_scope: str | None = None

    def __post_init__(self) -> None:
        if not self.pilot_id:
            raise ValueError("PilotIdentity.pilot_id must not be empty")

    def to_payload(self) -> dict[str, str]:
        return {
            "pilot_id": self.pilot_id,
            "kind": self.kind.value,
            "display_name": self.display_name or self.pilot_id,
        }


@dataclass(frozen=True, slots=True)
class RobotCapabilities:
    """What one robot can currently do, and what it can currently sense."""

    robot_id: str
    profile_key: str
    backend: BackendKind
    skills: Mapping[str, SkillSpec] = field(default_factory=dict)
    sensors: tuple[SensorCapability, ...] = ()
    velocity_limits: Mapping[str, tuple[float, float]] = field(default_factory=dict)
    head_limits: tuple[float, float] | None = None
    recovery_available: bool = False

    def requires(self, sensor_names: tuple[str, ...]) -> tuple[str, ...]:
        """Return the required sensors that are missing or unavailable."""

        available = {sensor.name for sensor in self.sensors if sensor.available}
        return tuple(name for name in sensor_names if name not in available)

    def to_payload(self) -> dict[str, object]:
        return {
            "robot_id": self.robot_id,
            "profile_key": self.profile_key,
            "backend": self.backend.value,
            "skills": {name: spec.name for name, spec in self.skills.items()},
            "sensors": [
                {"name": sensor.name, "kind": sensor.kind.value, "available": sensor.available}
                for sensor in self.sensors
            ],
            "velocity_limits": {
                axis: [float(low), float(high)] for axis, (low, high) in self.velocity_limits.items()
            },
            "recovery_available": self.recovery_available,
        }


class ControlSource(Protocol):
    """A pilot.  ``poll_command`` must be non-blocking."""

    @property
    def identity(self) -> PilotIdentity: ...

    def on_claimed(self, capabilities: RobotCapabilities) -> None: ...

    def on_released(self, reason: str) -> None: ...

    def poll_command(
        self,
        observation: "RobotObservation",
        receipt: SkillReceipt | None,
    ) -> SkillCommand | None: ...


class ControlAuthority(Protocol):
    """Single-source arbitration per robot."""

    @property
    def capabilities(self) -> RobotCapabilities: ...

    @property
    def active_source(self) -> ControlSource | None: ...

    @property
    def active_identity(self) -> PilotIdentity | None: ...

    def claim(self, source: ControlSource, *, force: bool = False) -> bool: ...

    def release(self, pilot_id: str, reason: str = "released") -> bool: ...
