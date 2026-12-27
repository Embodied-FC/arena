"""Step the match host at its own execution boundaries."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from efc_arena.core.arena import AdminResult, RefereeCall, TickReport
from efc_arena.core.contracts import MatchPhase

if TYPE_CHECKING:
    from .app import MatchHost
    from .telemetry import RobotDebugSignal

STEP_UNITS = frozenset({"physics", "control", "decision", "event"})
STEP_HORIZON_S = 2.0
_GC_UNAVAILABLE = "official_game_controller_unavailable"


class DebugClock:
    """Own the debug clock on the match thread; HTTP only sees published copies."""

    def __init__(self, app: MatchHost) -> None:
        self.app = app
        self.mode = "running"
        self.step_unit: str | None = None
        self.stop_reason: str | None = None
        self.physics_steps = self.control_ticks = self.decision_ticks = self.event_seq = 0
        self.last_event: dict | None = None
        self._last_frame_time: float | None = None
        self._remaining = 0
        self._step_deadline = 0
        self._touching: str | None = None
        self._contacts: list[dict] = []
        self._state = self._match_signature()
        self._terminal_receipts: dict[str, tuple] = {}
        self._decisions: dict[str, RobotDebugSignal] = {}
        self._outcomes: dict[str, RobotDebugSignal] = {}
        self._commands: dict[str, tuple] = {}

    def start(self) -> None:
        """Start recognizing events from the established kickoff."""
        self._state = self._match_signature()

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
        self.app.engine.tick(0)
        if self.app.engine.gc_error is not None:
            self._stop_for_gc_failure()
            return AdminResult(False, _GC_UNAVAILABLE)
        if self.app.engine.match_complete:
            self._pause("match_finished")
            return AdminResult(action == "pause", "match_finished")
        if action == "pause":
            self._pause("paused")
            return AdminResult(True, "paused")
        if action == "resume":
            if self.app._hardware_started and self.app._pending_hardware():
                return AdminResult(False, "hardware_not_ready")
            self.mode = "running"
            self.step_unit = self.stop_reason = None
            return AdminResult(True, "resumed")
        if action != "step" or unit not in STEP_UNITS:
            return AdminResult(False, "invalid_clock_action")
        if self.mode != "paused":
            return AdminResult(False, "clock_not_paused")
        if not self.app._hardware_started:
            return AdminResult(False, "hardware_start_pending")
        if self.app._pending_hardware():
            return AdminResult(False, "hardware_not_ready")
        # A packet already queued while paused is current inspection data.
        # The step searches for a signal observed after this boundary.
        self._observe_signals()
        self.mode = "stepping"
        self.step_unit = unit
        self.stop_reason = None
        if unit in ("decision", "event"):
            self._step_deadline = self.physics_steps + math.ceil(
                STEP_HORIZON_S / float(self.app.scene.model.opt.timestep)
            )
        return AdminResult(True, "step_started")

    def _pause(self, reason: str) -> None:
        self.mode = "paused"
        self.step_unit = None
        self.stop_reason = reason

    def _stop_for_gc_failure(self) -> bool:
        changed = self.stop_reason != _GC_UNAVAILABLE
        self._remaining = 0
        self._pause(_GC_UNAVAILABLE)
        return changed

    def advance(self) -> tuple[TickReport, bool]:
        """Process no more physics than one regular MatchHost tick."""
        app = self.app
        runner = app.runner
        app.engine.tick(0)
        if app.engine.gc_error is not None:
            return runner.report(), self._stop_for_gc_failure()
        if app.engine.match_complete:
            changed = self.stop_reason != "match_finished"
            self._pause("match_finished")
            return runner.report(), changed
        changed = self._observe_signals()
        if not app._hardware_started or app.engine.paused:
            return runner.report(), changed
        if self.mode == "running" and not self._remaining:
            # In continuous play use the ordinary referee/physics cadence.
            # Only a user-requested step needs a substep-sized GC increment.
            frame = runner.frame_count
            report = runner.tick()
            if runner.frame_count != frame:
                self._last_frame_time = float(app.scene.sim_time)
            if app.engine.gc_error is not None:
                self._stop_for_gc_failure()
                return report, True
            self._observe_event(report.referee_call)
            self._observe_signals()
            if app.engine.match_complete:
                self._pause("match_finished")
            return report, True
        referee_call = None
        budget = app.decimation
        while self.mode != "paused" and (budget or self.step_unit == "control"):
            interval_call = None
            if self._remaining:
                if not budget:
                    break
                deadline = runner.begin_physics_interval(float(app.scene.model.opt.timestep))
                if app.engine.gc_error is not None:
                    self._stop_for_gc_failure()
                    return runner.report(), True
                self._remaining -= 1
                budget -= 1
                if deadline != 0.0:
                    app._integrate_world(1, final_step_s=deadline)
                if deadline is not None or app.engine.phase is MatchPhase.FINISHED or app._pending_referee_call is not None:
                    self._remaining = 0
                if not self._remaining:
                    interval_call = runner.finish_frame(deadline_s=deadline, judge=deadline != 0.0)
                    referee_call = interval_call or referee_call
                    self._last_frame_time = float(app.scene.sim_time)
                    if app.engine.gc_error is not None:
                        self._stop_for_gc_failure()
                        return runner.report(referee_call), True
                else:
                    runner.advance_partial_frame_clock()
                unit = "physics"
            else:
                self._remaining = app.decimation
                app._begin_world_step()
                unit = "control"
            changed = True
            seen_event = self._observe_event(interval_call)
            if app.engine.phase is MatchPhase.FINISHED:
                self._pause("match_finished" if app.engine.match_complete else "half_time")
            elif seen_event and self.mode == "stepping" and self.step_unit == "event":
                self._pause("event")
            elif self.mode == "stepping" and self.step_unit == unit:
                self._pause("step_completed")
            self._observe_signals()
            if self.step_unit in ("decision", "event") and self.physics_steps >= self._step_deadline:
                self._pause(f"{self.step_unit}_timeout")
            if self.mode == "running" and not self._remaining:
                # Resume first completes the outstanding frame, then the
                # next host tick can use the ordinary control cadence again.
                break
        return runner.report(referee_call), changed

    def observe_control(self) -> None:
        self.control_ticks += 1

    def observe_physics(self, touch: tuple[str, float] | None) -> None:
        self.physics_steps += 1
        touching = touch[0] if touch is not None else None
        if touching is not None and touching != self._touching:
            self._contacts.append({"kind": "ball_contact", "robot_id": touching})
        self._touching = touching

    def decision_signal(self, robot_id: str) -> dict | None:
        sample = self._decisions.get(robot_id)
        if sample is not None and self._current(robot_id, sample):
            return {"seq": sample.decision_seq, "sim_time_s": sample.sim_time, "generation": sample.generation}
        return None

    def outcome(self, robot_id: str) -> dict:
        sample = self._outcomes.get(robot_id)
        return sample.outcome if sample is not None and self._current(robot_id, sample) else {}

    def _current(self, robot_id: str, signal: RobotDebugSignal) -> bool:
        return (signal.generation == self.app.engine.generation
                and signal.binding == self.app._telemetry_binding(robot_id))

    @staticmethod
    def _receipt_event(robot_id: str, receipt) -> dict | None:
        if (isinstance(receipt, dict) and receipt.get("terminal") is True
                and type(receipt.get("seq")) is int
                and all(isinstance(receipt.get(key), str) for key in ("skill", "phase", "reason"))):
            return {"kind": "skill_outcome", "robot_id": robot_id, "skill": receipt["skill"],
                    "phase": receipt["phase"], "reason": receipt["reason"]}
        return None

    def _observe_signals(self) -> bool:
        collector = self.app.debug_telemetry
        if collector is None:
            return False
        decisions, outcomes, events = 0, False, []
        for robot_id, signal in collector.drain_signals():
            if not self._current(robot_id, signal):
                continue
            if signal.decision_seq is not None:
                self._decisions[robot_id] = signal
                decisions += 1
            if signal.outcome is not None:
                self._outcomes[robot_id] = signal
                outcomes = True
                receipt = signal.outcome.get("receipt")
                event = self._receipt_event(robot_id, receipt)
                if event is not None:
                    signature = (signal.generation, signal.binding, receipt["seq"],
                                 receipt["skill"], receipt["phase"], receipt["reason"])
                    if signature != self._terminal_receipts.get(robot_id):
                        self._terminal_receipts[robot_id] = signature
                        events.append(event)
                command = signal.outcome.get("command")
                if (isinstance(command, dict) and command.keys() == {"skill", "seq", "issuer", "accepted"}
                        and type(command["seq"]) is int and type(command["accepted"]) is bool
                        and isinstance(command["skill"], str) and isinstance(command["issuer"], str)):
                    signature = (signal.generation, signal.binding, command["seq"], command["skill"])
                    if signature != self._commands.get(robot_id):
                        self._commands[robot_id] = signature
                        self.app.runner.record_external_command(robot_id, **command)
        self.decision_ticks += decisions
        if events:
            self._publish_events(events)
        if self.mode == "stepping":
            if decisions and self.step_unit == "decision":
                self._pause("step_completed")
            elif events and self.step_unit == "event":
                self._pause("event")
        return bool(decisions or outcomes)

    def _match_signature(self) -> tuple:
        e = self.app.engine
        return e.phase, e.score, e.generation, e.set_play, e.set_play_team, tuple(e.penalties.items())

    def _observe_event(self, referee_call: RefereeCall | None) -> bool:
        app = self.app
        events = []
        state = self._match_signature()
        if referee_call is not None:
            events.append({"kind": "referee", "call": referee_call.to_payload()})
        if state != self._state:
            self._state = state
            events.append({"kind": "match_state", "phase": app.engine.phase.value,
                           "score": list(app.engine.score), "generation": app.engine.generation,
                           "set_play": app.engine.set_play})
        events.extend(self._contacts)
        self._contacts.clear()
        if not events:
            return False
        self._publish_events(events)
        return True

    def _publish_events(self, events: list[dict]) -> None:
        self.event_seq += len(events)
        self.last_event = {
            "seq": self.event_seq,
            "sim_time_s": float(self.app.scene.sim_time),
            "events": events,
        }
