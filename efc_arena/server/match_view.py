"""Match-thread mailbox and last complete snapshot for the spectator surfaces."""

from __future__ import annotations

from concurrent.futures import Future, TimeoutError
from queue import Empty, SimpleQueue
from secrets import compare_digest, token_urlsafe
from typing import TYPE_CHECKING

from .analysis import MatchAnalysis

if TYPE_CHECKING:
    from .analysis_assets import AnalysisPlugin
    from .telemetry import DebugTelemetry


class MatchView:
    actions = frozenset({"pause", "resume", "start", "restart", "new_match", "penalize", "unpenalize"})
    robot_actions = frozenset({"penalize", "unpenalize"})

    def __init__(self, *, analysis: MatchAnalysis | None = None, analysis_plugin: AnalysisPlugin | None = None,
                 telemetry: DebugTelemetry | None = None):
        self.token = token_urlsafe(32)
        self.analysis = analysis
        self.analysis_plugin = analysis_plugin
        self.telemetry = telemetry
        # This complete, private snapshot is replaced by the match thread.
        self.hardware_observations: dict | None = None
        self.snapshot = ({}, {})
        self._commands = SimpleQueue()

    @property
    def state(self):
        return self.snapshot[0]

    @property
    def telemetry_available(self) -> bool:
        return self.telemetry is not None or self.hardware_observations is not None

    def referee_telemetry(self, selected: str | None) -> dict:
        sensors = self.hardware_observations
        if self.telemetry is not None:
            live = self.telemetry.live(selected)
        else:
            assert sensors is not None
            live = {**sensors, "players": {}}
        if sensors is not None and sensors["generation"] == live["generation"]:
            players = sensors["players"]
            for robot_id in players if selected is None else (selected,):
                if (fact := players.get(robot_id)) is None:
                    continue
                sample = fact["observation"]
                if sample["sim_time"] <= live["sim_time"] + 1e-9:
                    player = live["players"].setdefault(robot_id, {
                        "generation": sample["generation"], "sim_time": sample["sim_time"],
                    })
                    player.update(fact)
        return live

    def authorized(self, header: str) -> bool:
        return compare_digest(header.encode("utf-8"), f"Bearer {self.token}".encode("ascii"))

    def submit(self, action: str, robot_id: str | None, generation: int | None = None):
        result = Future()
        self._commands.put((action, robot_id, generation, result))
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
                action, robot_id, generation, result = self._commands.get_nowait()
            except Empty:
                return None
            if result.set_running_or_notify_cancel():
                return action, robot_id, generation, result
