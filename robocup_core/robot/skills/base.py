"""Shared helpers for skill packs: receipts and parameter parsing."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from ...contracts.skills import SkillCommand, SkillParamError, SkillPhase, SkillReceipt


@dataclass(slots=True)
class ReceiptTracker:
    """Mutable per-pack receipt state.

    A pack reports through :meth:`emit`; the executor reads :meth:`status` after
    every tick, so pilots get one uniform feedback stream regardless of skill.
    """

    skill: str
    _receipt: SkillReceipt | None = None

    def __post_init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._receipt = SkillReceipt(
            skill=self.skill,
            seq=-1,
            phase=SkillPhase.IDLE,
            reason="not_started",
        )

    def emit(
        self,
        seq: int,
        phase: SkillPhase,
        *,
        reason: str = "",
        sim_time: float = 0.0,
        metrics: Mapping[str, float] | None = None,
    ) -> SkillReceipt:
        merged: dict[str, float] = {}
        if self._receipt is not None:
            merged.update(self._receipt.metrics)
        if metrics:
            merged.update({key: float(value) for key, value in metrics.items()})
        self._receipt = SkillReceipt(
            skill=self.skill,
            seq=int(seq),
            phase=phase,
            reason=reason,
            sim_time=float(sim_time),
            metrics=merged,
        )
        return self._receipt

    def status(self) -> SkillReceipt:
        assert self._receipt is not None
        return self._receipt


def _params(command: SkillCommand) -> Mapping[str, Any]:
    return command.params or {}


def float_param(
    command: SkillCommand,
    name: str,
    *,
    default: float | None = None,
    low: float | None = None,
    high: float | None = None,
) -> float:
    raw = _params(command).get(name, default)
    if raw is None:
        raise SkillParamError(f"{command.skill}.{name} is required")
    if isinstance(raw, bool):
        raise SkillParamError(f"{command.skill}.{name} must be a number, not a boolean")
    try:
        value = float(raw)
    except OverflowError as exc:
        raise SkillParamError(f"{command.skill}.{name} must be finite") from exc
    except (TypeError, ValueError) as exc:
        raise SkillParamError(f"{command.skill}.{name} must be a number") from exc
    if value != value or value in (float("inf"), float("-inf")):
        raise SkillParamError(f"{command.skill}.{name} must be finite")
    if low is not None and value < low:
        raise SkillParamError(f"{command.skill}.{name}={value} is below the minimum {low}")
    if high is not None and value > high:
        raise SkillParamError(f"{command.skill}.{name}={value} is above the maximum {high}")
    return value


def int_param(
    command: SkillCommand,
    name: str,
    *,
    default: int | None = None,
    choices: tuple[int, ...] | None = None,
) -> int:
    raw = _params(command).get(name, default)
    if raw is None:
        raise SkillParamError(f"{command.skill}.{name} is required")
    if isinstance(raw, bool):
        raise SkillParamError(f"{command.skill}.{name} must be an integer")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise SkillParamError(f"{command.skill}.{name} must be an integer") from exc
    if choices is not None and value not in choices:
        raise SkillParamError(f"{command.skill}.{name}={value} must be one of {choices}")
    return value


def bool_param(command: SkillCommand, name: str, *, default: bool = False) -> bool:
    raw = _params(command).get(name, default)
    if not isinstance(raw, bool):
        raise SkillParamError(f"{command.skill}.{name} must be a boolean")
    return raw


def optional_float_param(
    command: SkillCommand,
    name: str,
    *,
    low: float | None = None,
    high: float | None = None,
) -> float | None:
    if name not in _params(command):
        return None
    return float_param(command, name, low=low, high=high)


def sequence_param(command: SkillCommand, name: str, size: int) -> list[float]:
    raw = _params(command).get(name)
    if raw is None:
        raise SkillParamError(f"{command.skill}.{name} is required")
    try:
        values = [float(value) for value in raw]
    except (TypeError, ValueError) as exc:
        raise SkillParamError(f"{command.skill}.{name} must be a sequence of numbers") from exc
    if len(values) != size:
        raise SkillParamError(f"{command.skill}.{name} must contain {size} values")
    if any(value != value for value in values):
        raise SkillParamError(f"{command.skill}.{name} must be finite")
    return values
