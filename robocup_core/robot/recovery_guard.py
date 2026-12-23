"""Fall detection and recovery state machine.

Recovery is not a pilot request: it is a body-owned safety transition.  The guard
decides *when* recovery is needed; the ``get_up`` skill pack decides *how*; the
executor gives that pack priority over every pilot.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from ..contracts.embodiment import ProprioState


class RecoveryState(Enum):
    READY = "ready"
    FALLING = "falling"
    FALLEN = "fallen"
    RECOVERING = "recovering"
    VERIFYING = "verifying"
    FAILED = "failed"

    @property
    def fallen(self) -> bool:
        return self in (RecoveryState.FALLING, RecoveryState.FALLEN)


@dataclass(frozen=True, slots=True)
class RecoveryConfig:
    ready_upright_cos: float = 0.9
    fall_upright_cos: float = 0.55
    falling_latch_s: float = 0.10
    fallen_latch_s: float = 0.0
    verify_latch_s: float = 0.30
    request_cooldown_s: float = 2.0
    max_attempts: int = 3
    retry_after_cooldown: bool = False

    def __post_init__(self) -> None:
        if not 0.0 < self.fall_upright_cos < self.ready_upright_cos <= 1.0:
            raise ValueError("RecoveryConfig requires 0 < fall_upright_cos < ready_upright_cos <= 1")
        if self.max_attempts <= 0:
            raise ValueError("RecoveryConfig.max_attempts must be positive")


class RecoveryGuard:
    """Tracks uprightness over simulation time and gates recovery attempts."""

    def __init__(self, config: RecoveryConfig | None = None) -> None:
        self.config = config or RecoveryConfig()
        self.reset()

    def reset(self) -> None:
        self.state = RecoveryState.READY
        self.attempts = 0
        self.failing_reason = ""
        self._now = 0.0
        self._falling_since: float | None = None
        self._fallen_since: float | None = None
        self._last_request_at: float | None = None
        self.retry_at: float | None = None

    def update(self, proprio: ProprioState) -> RecoveryState:
        self._now = float(proprio.sim_time)
        upright = float(proprio.upright_cos)

        if self.state.fallen and upright >= self.config.ready_upright_cos:
            # Briefly rolling upright is not a verified recovery. Keep the
            # attempt budget (including any cooldown) across this transition.
            self.state = RecoveryState.READY
            self._falling_since = self._fallen_since = None
        elif self.state is RecoveryState.FALLING:
            if (
                self._falling_since is not None
                and self._now - self._falling_since >= self.config.falling_latch_s
            ):
                self.state = RecoveryState.FALLEN
                self._fallen_since = self._now
        elif self.state in (RecoveryState.READY, RecoveryState.FAILED):
            if upright < self.config.fall_upright_cos:
                self.state = RecoveryState.FALLING
                self._falling_since = self._now
        elif self.state is RecoveryState.VERIFYING and upright >= self.config.ready_upright_cos:
            self.mark_ready()
        if self.retry_at is not None and self._now >= self.retry_at:
            self.retry_at = None
            self.attempts = 0
            self.failing_reason = ""
        return self.state

    @property
    def now(self) -> float:
        return self._now

    def may_request(self) -> bool:
        if self.state is not RecoveryState.FALLEN or self.fallen_for_s < self.config.fallen_latch_s:
            return False
        if self.attempts >= self.config.max_attempts:
            return False
        if self._last_request_at is None:
            return True
        return (self._now - self._last_request_at) >= self.config.request_cooldown_s

    def begin(self, sim_time: float | None = None) -> None:
        self.state = RecoveryState.RECOVERING
        self._falling_since = self._fallen_since = None
        self.attempts += 1
        self._last_request_at = self._now if sim_time is None else float(sim_time)

    def interrupt(self) -> None:
        """A rule stoppage can preempt recovery without a physical failure."""
        if self.state not in (RecoveryState.RECOVERING, RecoveryState.VERIFYING):
            return
        self.state = RecoveryState.FALLEN
        self.attempts -= 1
        self._last_request_at = None
        self._fallen_since = self._now - self.config.fallen_latch_s

    def mark_verifying(self) -> None:
        if self.state is not RecoveryState.RECOVERING:
            return
        self.state = RecoveryState.VERIFYING

    def mark_ready(self) -> None:
        self.state = RecoveryState.READY
        self.attempts = 0
        self.failing_reason = ""
        self._falling_since = self._fallen_since = self.retry_at = None

    def fail(self, reason: str, sim_time: float | None = None) -> None:
        self.state = RecoveryState.FAILED
        self._falling_since = self._fallen_since = None
        self.failing_reason = reason or "recovery_failed"
        if self.config.retry_after_cooldown and self.attempts >= self.config.max_attempts:
            # A get-up lasts longer than the normal request cooldown. Start the
            # break at failure, not when the last attempt began.
            now = self._now if sim_time is None else sim_time
            self.retry_at = now + self.config.request_cooldown_s

    @property
    def fallen_for_s(self) -> float:
        if self._fallen_since is None:
            return 0.0
        return max(0.0, self._now - self._fallen_since)
