"""Match runner: one tick of the whole game.

The runner needs an arena engine, one gateway per robot, and a
``step_world(n)`` callback. A world that supports a shortened final step can
also supply ``step_world_until(seconds)``. Recording hooks are optional.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Generic, Mapping, Protocol, TypeVar

from ..contracts.rules import AdminCommand, MatchPhase
from ..contracts.skills import SkillCommand
from .engine import AdminResult, MatchEngine
from .recording import MatchRecorder
from .referee import AutoReferee, RefereeCall

Decision = TypeVar("Decision")


class RobotController(Protocol[Decision]):
    """Robot driving interface; the runner passes sampled decisions through."""

    @property
    def last_command(self) -> SkillCommand | None: ...

    def tick(self) -> object: ...

    def sample_decision(self) -> Decision: ...

    def apply_decision(self, decision: Decision) -> object: ...


@dataclass(frozen=True, slots=True)
class TickReport:
    frame_index: int
    sim_time: float
    phase: MatchPhase
    score: tuple[int, int]
    can_act: Mapping[str, bool]
    referee_call: RefereeCall | None = None


class MatchRunner(Generic[Decision]):
    """Drives the arena clock, every robot and the world, once per control tick."""

    def __init__(
        self,
        *,
        engine: MatchEngine,
        gateways: Mapping[str, RobotController[Decision]],
        step_world: Callable[[int], None],
        step_world_until: Callable[[float], None] | None = None,
        decimation: int = 10,
        dt_s: float = 0.02,
        recorder: MatchRecorder | None = None,
        capture: Callable[[], object] | None = None,
        ball: Callable[[], object] | None = None,
        clock: Callable[[], float] | None = None,
        referee: AutoReferee | None = None,
        on_referee_call: Callable[[RefereeCall], bool | None] | None = None,
        after_referee: Callable[[], None] | None = None,
        last_touch: Callable[[], tuple[str, float] | None] | None = None,
        external_robots: frozenset[str] = frozenset(),
        apply_physics_calls: bool = True,
        advance_external_clock: Callable[[float, bool], None] | None = None,
        adjudicate_sampled_referee: Callable[[], RefereeCall | None] | None = None,
        clock_after_physics: bool = False,
    ) -> None:
        if decimation <= 0:
            raise ValueError("decimation must be positive")
        roster = {robot.robot_id for robot in engine.robots}
        if external_robots - roster or external_robots.intersection(gateways):
            raise ValueError("external robots must be in the roster and have no gateway")
        unknown = sorted(gateways.keys() - roster)
        if unknown:
            raise ValueError(f"gateways are not in the robot roster: {unknown}")
        missing = sorted(roster - gateways.keys() - external_robots)
        if missing:
            raise ValueError(f"engine has robots without a gateway: {missing}")
        if recorder is not None and capture is None:
            raise ValueError("recording requires a capture() callback returning qpos")
        if referee is not None and ball is None:
            raise ValueError("a physics referee needs a ball() callback")
        self._engine = engine
        self._gateways = dict(gateways)
        self._step_world = step_world
        self._step_world_until = step_world_until
        self._decimation = int(decimation)
        self._dt = float(dt_s)
        self._recorder = recorder
        self._capture = capture
        self._ball = ball
        self._uses_match_clock = clock is None
        self._clock = clock or (lambda: self._engine.clock_s)
        self._referee = referee
        self._on_referee_call = on_referee_call
        self._after_referee = after_referee
        self._last_touch = last_touch
        self._apply_physics_calls = apply_physics_calls
        self._advance_external_clock = advance_external_clock
        self._adjudicate_sampled_referee = adjudicate_sampled_referee
        self._clock_after_physics = clock_after_physics
        self._interval_s = self._dt
        self.frame_index = 0
        self._last_command: dict[str, tuple[str, int]] = {}
        self._last_state: tuple[object, tuple[int, int], int] | None = (
            engine.phase,
            engine.score,
            engine.generation,
        )
        self._last_penalties: dict[str, str] = dict(engine.penalties)

    @property
    def engine(self) -> MatchEngine:
        return self._engine

    @property
    def frame_count(self) -> int:
        return self.frame_index

    @property
    def ends_half(self) -> bool:
        """Whether the current interval reaches the running GC clock's deadline."""
        return self._engine.physics_deadline(self._interval_s) is not None

    # -- administration --------------------------------------------------
    def apply_admin(self, command: AdminCommand, *, issuer_kind: str = "") -> AdminResult:
        return self._engine.apply_admin(command, issuer_kind=issuer_kind)

    # -- main loop -------------------------------------------------------
    def tick(self) -> TickReport:
        deadline = self.begin_physics_interval(self._dt)
        for robot_id, gateway in self._gateways.items():
            gateway.tick()
            self._record_command(robot_id, gateway)
        call = None
        if not self._engine.paused and self._engine.phase is not MatchPhase.FINISHED:
            if deadline is None or deadline >= self._dt - 1e-12:
                self._step_world(self._decimation)
                advanced = True
            elif deadline > 0.0 and self._step_world_until is not None:
                self._step_world_until(deadline)
                advanced = True
            else:
                # A fixed-step world can only supply samples inside the half.
                count = int(deadline / (self._dt / self._decimation) + 1e-10)
                if count:
                    self._step_world(count)
                advanced = count > 0
            call = self.finish_frame(deadline_s=deadline, judge=advanced)
        else:
            self._finish_clock(deadline)
            self.record_state_changes()
        return self.report(call)

    def begin_physics_interval(self, dt_s: float) -> float | None:
        deadline = self._engine.physics_deadline(dt_s)
        self._interval_s = dt_s
        # At the half deadline the final sample must reach the referee before
        # the Finish whistle. MatchHost also resolves normal intervals before
        # any set-play timer expiry, in either referee mode.
        self._engine.tick(dt_s if deadline is None and not self._clock_after_physics else 0.0)
        return deadline

    # Expose sampling and application separately to callers driving their own loop.
    def sample_decisions(self) -> dict[str, Decision]:
        return {robot_id: gateway.sample_decision() for robot_id, gateway in self._gateways.items()}

    def apply_decisions(self, decisions: Mapping[str, Decision]) -> None:
        for robot_id, gateway in self._gateways.items():
            gateway.apply_decision(decisions[robot_id])
            self._record_command(robot_id, gateway)

    def finish_frame(self, *, deadline_s: float | None = None, judge: bool = True) -> RefereeCall | None:
        sim_time = float(self._clock())
        if self._uses_match_clock:
            if deadline_s is not None:
                sim_time += deadline_s
            elif self._clock_after_physics and judge:
                sim_time += self._interval_s
        call = self._run_referee(sim_time) if judge else None
        self._finish_clock(deadline_s, advanced=judge)
        if self._after_referee is not None:
            self._after_referee()
        self._record_frame()
        self.frame_index += 1
        self.record_state_changes()
        return call

    def _finish_clock(self, deadline_s: float | None, *, advanced: bool = False) -> None:
        if self._advance_external_clock is not None:
            self._advance_external_clock(
                self._interval_s if deadline_s is None else max(deadline_s, 1e-9), advanced,
            )
        elif deadline_s is not None:
            self._engine.finish_physics_interval(deadline_s)
        elif self._clock_after_physics and advanced:
            self._engine.finish_physics_interval(self._interval_s)

    def advance_partial_frame_clock(self) -> None:
        """Complete a debug substep that is not the last in its control frame."""
        self._finish_clock(None, advanced=True)

    def report(self, call: RefereeCall | None = None) -> TickReport:
        return TickReport(
            frame_index=self.frame_index,
            sim_time=float(self._clock()),
            phase=self._engine.phase,
            score=self._engine.score,
            can_act={robot.robot_id: self._engine.can_act(robot.robot_id) for robot in self._engine.robots},
            referee_call=call,
        )

    def run(self, ticks: int) -> list[TickReport]:
        return [self.tick() for _ in range(max(0, int(ticks)))]

    def close(self) -> None:
        if self._recorder is not None:
            self._recorder.close()
            self._recorder = None

    # -- physics referee -------------------------------------------------
    def _run_referee(self, sim_time: float) -> RefereeCall | None:
        if self._adjudicate_sampled_referee is not None:
            call = self._adjudicate_sampled_referee()
            if call is not None:
                self._record_referee(call, accepted=True)
            return call
        if (
            self._referee is None or self._ball is None
            or self._engine.phase is not MatchPhase.PLAY or self._engine.paused
        ):
            return None
        ball = self._ball()
        if ball is None:
            return None
        touch = None if self._last_touch is None else self._last_touch()
        call = self._referee.update(
            tuple(float(value) for value in ball),
            sim_time,
            last_touch=touch,
            phase=self._engine.phase,
        )
        if call is None:
            return None
        if self._apply_physics_calls and call.kind == "out" and call.restart_team is None:
            call = call.neutral_restart(self._referee.field.ball_radius, "last touch unknown")
        accepted = not self._apply_physics_calls or all(
            self._engine.apply_admin(command, issuer_kind="auto_referee").accepted
            for command in call.commands()
        )
        if accepted and self._on_referee_call is not None:
            accepted = self._on_referee_call(call) is not False
        self._record_referee(call, accepted)
        return call if accepted else None

    def _record_referee(self, call: RefereeCall, accepted: bool) -> None:
        if self._recorder is not None:
            self._recorder.event(
                "referee" if accepted else "referee_observation",
                # The event locates the frame with the applied restart. Its
                # payload retains the (possibly earlier) substep crossing time.
                sim_time=float(self._clock()) if self._adjudicate_sampled_referee else call.sim_time,
                data=call.to_payload(),
            )

    def record_event(self, event: Mapping[str, object]) -> None:
        if self._recorder is not None:
            self._recorder.event(str(event["kind"]), sim_time=float(event.get("sim_time_s", self._clock())), data=event)

    # -- recording hooks -------------------------------------------------
    def record_external_command(
        self, robot_id: str, *, skill: str, seq: int, issuer: str, accepted: bool,
    ) -> None:
        """Record an externally evaluated skill request independently of its joint targets."""
        if self._recorder is not None:
            self._recorder.command(
                robot_id=robot_id, skill=skill, seq=seq, issuer=issuer, accepted=accepted,
                sim_time=float(self._clock()),
            )

    def _record_command(self, robot_id: str, gateway: RobotController[Decision]) -> None:
        if self._recorder is None:
            return
        command = gateway.last_command
        if command is None or command.issuer == "executor":
            # The executor's own default hold is not a pilot decision.
            return
        signature = (command.skill, command.seq)
        if self._last_command.get(robot_id) == signature:
            return
        self._last_command[robot_id] = signature
        self._recorder.command(
            robot_id=robot_id,
            skill=command.skill,
            seq=command.seq,
            sim_time=float(self._clock()),
            issuer=command.issuer,
        )

    def _record_frame(self) -> None:
        if self._recorder is None or self._capture is None:
            return
        qpos = self._capture()
        if qpos is None:
            return
        ball = None if self._ball is None else self._ball()
        self._recorder.frame(qpos, float(self._clock()), ball=ball)

    def record_state_changes(self) -> None:
        """Record GC transitions even when no physics frame was advanced."""
        if self._recorder is None:
            return
        state = (self._engine.phase, self._engine.score, self._engine.generation)
        now = float(self._clock())
        if self._last_state is not None:
            previous_phase, previous_score, previous_generation = self._last_state
            if state[0] is not previous_phase:
                self._recorder.event(
                    "phase", sim_time=now, data={"phase": self._engine.phase.value}
                )
            if state[1] != previous_score:
                self._recorder.event("score", sim_time=now, data={"score": list(state[1])})
            if state[2] != previous_generation:
                self._recorder.event(
                    "generation", sim_time=now, data={"generation": state[2]}
                )
        if self._engine.penalties != self._last_penalties:
            self._recorder.event(
                "penalties",
                sim_time=now,
                data={robot_id: code for robot_id, code in self._engine.penalties.items()},
            )
            self._last_penalties = dict(self._engine.penalties)
        self._last_state = state
