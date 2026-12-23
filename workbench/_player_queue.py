"""Queue browser commands for the simulation thread."""

from __future__ import annotations

import threading
from collections import deque
from typing import Deque

from robocup_core.contracts.control import PilotIdentity, RobotCapabilities
from robocup_core.contracts.observation import SeatObservation
from robocup_core.contracts.skills import SkillCommand, SkillReceipt


class QueuedPilot:
    """Control source fed by the player connection.

    * resending the same ``seq`` does not enqueue the command again,
    * an older ``seq`` is rejected instead of replayed,
    * a newer command for the *same skill* replaces the pending one (streaming
      refresh), while a command for a different skill is queued behind it.
    """

    def __init__(
        self,
        identity: PilotIdentity,
        *,
        capacity: int = 8,
    ) -> None:
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        self._identity = identity
        self._capacity = int(capacity)
        self._lock = threading.Lock()
        self._queue: Deque[SkillCommand] = deque()
        self._last_accepted_seq = -1
        self._generation: int | None = None
        self.release_reason: str | None = None

    # -- ControlSource ---------------------------------------------------
    @property
    def identity(self) -> PilotIdentity:
        return self._identity

    def on_claimed(self, capabilities: RobotCapabilities) -> None:
        with self._lock:
            self.release_reason = None

    def on_released(self, reason: str) -> None:
        with self._lock:
            self._queue.clear()
            self.release_reason = reason

    def poll_command(
        self, observation: SeatObservation, receipt: SkillReceipt | None
    ) -> SkillCommand | None:
        with self._lock:
            if self._generation is not None and observation.match.generation != self._generation:
                self._queue.clear()
            self._generation = observation.match.generation
            if not self._queue:
                return None
            return self._queue.popleft()

    # -- client side -----------------------------------------------------
    def push(self, command: SkillCommand) -> bool:
        with self._lock:
            if command.seq <= self._last_accepted_seq:
                return False
            if self._queue and self._queue[-1].skill == command.skill:
                self._queue[-1] = command
            else:
                self._queue.append(command)
                while len(self._queue) > self._capacity:
                    self._queue.popleft()
            self._last_accepted_seq = command.seq
            return True

    @property
    def pending_count(self) -> int:
        with self._lock:
            return len(self._queue)

    @property
    def last_accepted_seq(self) -> int:
        with self._lock:
            return self._last_accepted_seq
