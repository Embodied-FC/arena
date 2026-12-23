"""Match-thread mailbox and last complete snapshot for the spectator surfaces."""

from concurrent.futures import Future, TimeoutError
from queue import Empty, SimpleQueue
from secrets import compare_digest, token_urlsafe
from typing import TYPE_CHECKING

from .analysis import MatchAnalysis

if TYPE_CHECKING:
    from .trials import TrialStart


class MatchView:
    actions = frozenset({"pause", "resume", "start", "restart", "new_match", "penalize", "unpenalize"})
    seat_actions = frozenset({"penalize", "unpenalize"})

    def __init__(self, *, analysis: MatchAnalysis | None = None):
        self.token = token_urlsafe(32)
        self.analysis = analysis
        self.snapshot = ({}, {})
        self._commands = SimpleQueue()

    @property
    def state(self):
        return self.snapshot[0]

    def authorized(self, header: str) -> bool:
        return compare_digest(header.encode("utf-8"), f"Bearer {self.token}".encode("ascii"))

    def submit(self, action: "str | TrialStart", seat: str | None, generation: int | None = None, *,
               authorize=None):
        result = Future()
        self._commands.put((action, seat, generation, authorize, result))
        try:
            return result.result(timeout=3.0)
        except TimeoutError:
            # A timed-out request that hasn't started must not execute later.
            if result.cancel():
                return None
            return result.result() if result.done() else None

    def take(self):
        while True:
            try:
                action, seat, generation, authorize, result = self._commands.get_nowait()
            except Empty:
                return None
            if result.set_running_or_notify_cancel():
                return action, seat, generation, authorize, result
