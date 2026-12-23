"""Advance a local software match to the next requested execution boundary."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from robocup_core.arena import AdminResult, RefereeCall, TickReport
from robocup_core.contracts import MatchPhase

from .team_plugins import read_decision_trace

if TYPE_CHECKING:
    from .app import Workbench

STEP_UNITS = frozenset({"physics", "control", "decision", "event"})
STEP_HORIZON_S = 2.0


class PlaytestClock:
    """Own the debug clock on the match thread; HTTP only sees published copies."""

    def __init__(self, app: Workbench) -> None:
        self.app = app
        self.mode = "running"
        self.step_unit: str | None = None
        self.stop_reason: str | None = None
        self.physics_steps = self.control_ticks = self.decision_ticks = self.event_seq = 0
        self.last_event: dict | None = None
        self._last_frame_time: float | None = None
        self._decision_times: dict[str, tuple[int, float]] = {}
        self._pending = None
        self._remaining = 0
        self._step_deadline = 0
        self._touching: str | None = None
        self._state = self._match_signature()
        self._terminal_receipts: dict[str, tuple] = {}

    def snapshot(self) -> dict:
        return {
            "mode": self.mode,
            "paused": self.mode == "paused",
            "step_unit": self.step_unit,
            "stop_reason": self.stop_reason,
            "sim_time_s": float(self.app.scene.sim_time),
            "match_time_s": float(self.app.engine.clock_s),
            "physics_steps": self.physics_steps,
            "control_ticks": self.control_ticks,
            "decision_ticks": self.decision_ticks,
            "event_seq": self.event_seq,
            "last_event": self.last_event,
            "recorded": self.recorded,
        }

    @property
    def recorded(self) -> bool:
        return self.app.config.record is not None and self._last_frame_time == self.app.scene.sim_time

    def command(self, action: str, unit: str | None = None) -> AdminResult:
        if self.app.engine.phase is MatchPhase.FINISHED:
            self._pause("match_finished")
            return AdminResult(action == "pause", "match_finished")
        if action == "pause":
            self._pause("paused")
            return AdminResult(True, "paused")
        if action == "resume":
            self.mode = "running"
            self.step_unit = self.stop_reason = None
            return AdminResult(True, "resumed")
        if action != "step" or unit not in STEP_UNITS:
            return AdminResult(False, "invalid_clock_action")
        if self.mode != "paused":
            return AdminResult(False, "clock_not_paused")
        self.mode = "stepping"
        self.step_unit = unit
        self.stop_reason = None
        if unit in ("decision", "event"):
            self._step_deadline = self.physics_steps + math.ceil(
                STEP_HORIZON_S / float(self.app.scene.model.opt.timestep)
            )
        return AdminResult(True, "step_started")

    def invalidate_decisions(self) -> None:
        """A newly loaded strategy must sample before any pending request is applied."""
        self._pending = None
        self._decision_times.clear()

    def _pause(self, reason: str) -> None:
        self.mode = "paused"
        self.step_unit = None
        self.stop_reason = reason

    def advance(self) -> tuple[TickReport, bool]:
        """Process no more physics than one regular Workbench tick."""
        app = self.app
        runner = app.runner
        changed = False
        referee_call = None
        budget = app.decimation
        while self.mode != "paused" and (budget or self.step_unit in ("control", "decision")):
            if self._remaining:
                if not budget:
                    break
                self._remaining -= 1
                budget -= 1
                app._integrate_world(1)
                app.engine.tick(float(app.scene.model.opt.timestep))
                self.physics_steps += 1
                if app.engine.phase is MatchPhase.FINISHED:
                    self._remaining = 0
                if not self._remaining:
                    referee_call = runner.finish_frame()
                    self._last_frame_time = float(app.scene.sim_time)
                unit = "physics"
            elif self._pending is None:
                app._drive_autopilots()
                self._pending = runner.sample_decisions()
                if self._new_decision():
                    self.decision_ticks += 1
                    unit = "decision"
                else:
                    unit = "poll"
            else:
                runner.apply_decisions(self._pending)
                self._pending = None
                self.control_ticks += 1
                self._remaining = app.decimation
                app._begin_world_step()
                unit = "control"
            changed = True
            seen_event = self._observe_event(unit, referee_call)
            if app.engine.phase is MatchPhase.FINISHED:
                self._pause("match_finished")
            elif seen_event and self.step_unit == "event":
                self._pause("event")
            elif self.step_unit == unit:
                self._pause("step_completed")
            elif self.step_unit in ("decision", "event") and self.physics_steps >= self._step_deadline:
                self._pause(f"{self.step_unit}_timeout")
        return runner.report(referee_call), changed

    def _new_decision(self) -> bool:
        app = self.app
        # The selected team may run its graph less often than the controller.
        # Its decision annotations are stamped when it actually evaluates.
        if not app.config.team_policies:
            return True
        found = False
        for setup in app.seats:
            if setup.team_id not in app.config.team_policies:
                continue
            seat = setup.seat
            decision = self._pending[seat]
            if not decision.observation.can_act:
                continue
            pilot = app.pilots[seat]
            if app.gateways[seat].active_pilot != pilot.identity:
                continue
            if not callable(getattr(pilot, "decision_trace", None)):
                found = True
                continue
            trace = read_decision_trace(pilot, decision.observation, include_candidates=False)
            if trace is not None and abs(trace.sim_time - decision.observation.sim_time) <= 1e-8:
                marker = trace.generation, trace.sim_time
                if marker != self._decision_times.get(seat):
                    self._decision_times[seat] = marker
                    found = True
        return found

    def _match_signature(self) -> tuple:
        e = self.app.engine
        return e.phase, e.score, e.generation, e.set_play, e.set_play_team, tuple(e.penalties.items())

    def _observe_event(self, unit: str, referee_call: RefereeCall | None) -> bool:
        app = self.app
        events = []
        state = self._match_signature()
        if referee_call is not None and unit == "physics" and not self._remaining:
            events.append({"kind": "referee", "call": referee_call.to_payload()})
        if state != self._state:
            self._state = state
            events.append({"kind": "match_state", "phase": app.engine.phase.value,
                           "score": list(app.engine.score), "generation": app.engine.generation,
                           "set_play": app.engine.set_play})
        if unit == "physics":
            touch = app._touch.last
            touching = touch[0] if touch is not None and touch[1] == app.scene.sim_time else None
            if touching is not None and touching != self._touching:
                events.append({"kind": "ball_contact", "seat": touching})
            self._touching = touching
        if unit == "control":
            for seat, gateway in app.gateways.items():
                frame = gateway.control_frame
                receipt = None if frame is None else frame.step_receipt
                if receipt is None or not receipt.terminal:
                    continue
                signature = frame.observation.match.generation, receipt.skill, receipt.seq, receipt.phase, receipt.reason
                if signature != self._terminal_receipts.get(seat):
                    self._terminal_receipts[seat] = signature
                    events.append({"kind": "skill_outcome", "seat": seat, "skill": receipt.skill,
                                   "phase": receipt.phase.value, "reason": receipt.reason})
        if not events:
            return False
        self.event_seq += len(events)
        self.last_event = {
            "seq": self.event_seq,
            "sim_time_s": float(app.scene.sim_time),
            "events": events,
        }
        return True
