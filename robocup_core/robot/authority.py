"""Single-source control authority.

Exactly one pilot drives a seat at a time.  Claiming clears the previous source,
which is what makes "a human grabs the robot mid-match and hands it back to the
brain" a two-line operation instead of a special case.
"""

from __future__ import annotations

import time
from typing import Callable

from ..contracts.control import ControlSource, PilotIdentity, RobotCapabilities
from ..contracts.observation import SeatObservation
from ..contracts.skills import SkillCommand, SkillReceipt


class AuthorityError(RuntimeError):
    """Raised when a claim or release is inconsistent with the current lease."""


class SingleSourceAuthority:
    """Lease-based authority for one seat."""

    def __init__(
        self,
        capabilities: RobotCapabilities,
        *,
        lease_timeout_s: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if lease_timeout_s <= 0.0:
            raise ValueError("lease_timeout_s must be positive")
        self._capabilities = capabilities
        self._lease_timeout_s = float(lease_timeout_s)
        self._clock = clock
        self._source: ControlSource | None = None
        self._lease_until = 0.0
        self._claims = 0
        self._releases = 0

    @property
    def capabilities(self) -> RobotCapabilities:
        return self._capabilities

    @property
    def active_source(self) -> ControlSource | None:
        return self._source

    @property
    def active_identity(self) -> PilotIdentity | None:
        return None if self._source is None else self._source.identity

    @property
    def lease_remaining_s(self) -> float:
        if self._source is None:
            return 0.0
        return max(0.0, self._lease_until - self._clock())

    @property
    def stats(self) -> dict[str, int]:
        return {"claims": self._claims, "releases": self._releases}

    def claim(self, source: ControlSource, *, force: bool = False) -> bool:
        identity = source.identity
        if not identity.pilot_id:
            raise AuthorityError("claim requires a pilot identity")
        if self._source is source:
            self._refresh()
            return True
        if self._source is not None:
            if not force:
                return False
            self._drop("preempted")
        self._source = source
        self._claims += 1
        self._refresh()
        source.on_claimed(self._capabilities)
        return True

    def release(self, pilot_id: str, reason: str = "released") -> bool:
        if self._source is None:
            return False
        if self._source.identity.pilot_id != pilot_id:
            return False
        self._drop(reason)
        return True

    def heartbeat(self) -> bool:
        if self._source is None:
            return False
        self._refresh()
        return True

    def expire_if_stale(self) -> bool:
        if self._source is not None and self._clock() > self._lease_until:
            self._drop("lease_expired")
            return True
        return False

    def poll(
        self,
        observation: SeatObservation,
        receipt: SkillReceipt | None,
    ) -> SkillCommand | None:
        if self.expire_if_stale():
            return None
        if self._source is None:
            return None
        return self._source.poll_command(observation, receipt)

    def _refresh(self) -> None:
        self._lease_until = self._clock() + self._lease_timeout_s

    def _drop(self, reason: str) -> None:
        source = self._source
        self._source = None
        self._lease_until = 0.0
        self._releases += 1
        if source is not None:
            source.on_released(reason)
