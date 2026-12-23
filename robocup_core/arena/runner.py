"""Match runner: one tick of the whole game.

The runner is transport-free on purpose.  It only needs an arena engine, one
gateway per seat, and a ``step_world(n)`` callback; MuJoCo, a loopback robot or a
test double all fit.  Recording hooks are optional so the same loop can run
headless, recorded, or watched.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Mapping

from ..contracts.rules import AdminCommand, MatchPhase
from .engine import AdminResult, MatchEngine
from .game_controller import GameControllerAdapter
from .recording import MatchRecorder
from .referee import AutoReferee, RefereeCall

if TYPE_CHECKING:
    from ..robot.gateway import PreparedDecision, RobotGateway


@dataclass(frozen=True, slots=True)
class TickReport:
    frame_index: int
    sim_time: float
    phase: MatchPhase
    score: tuple[int, int]
    can_act: Mapping[str, bool]
    referee_call: RefereeCall | None = None


class MatchRunner:
    """Drives the arena clock, every seat and the world, once per control tick."""

    def __init__(
        self,
        *,
        engine: MatchEngine,
        gateways: Mapping[str, RobotGateway],
        step_world: Callable[[int], None],
        decimation: int = 10,
        dt_s: float = 0.02,
        recorder: MatchRecorder | None = None,
        capture: Callable[[], object] | None = None,
        ball: Callable[[], object] | None = None,
        clock: Callable[[], float] | None = None,
        referee: AutoReferee | None = None,
        on_referee_call: Callable[[RefereeCall], bool | None] | None = None,
        last_touch: Callable[[], tuple[str, float] | None] | None = None,
        external_seats: frozenset[str] = frozenset(),
        apply_physics_calls: bool = True,
    ) -> None:
        if decimation <= 0:
            raise ValueError("decimation must be positive")
        roster = {seat.seat for seat in engine.seats}
        if external_seats - roster or external_seats.intersection(gateways):
            raise ValueError("external seats must be in the roster and have no gateway")
        missing = sorted(roster - gateways.keys() - external_seats)
        if missing:
            raise ValueError(f"engine has seats without a gateway: {missing}")
        if recorder is not None and capture is None:
            raise ValueError("recording requires a capture() callback returning qpos")
        if referee is not None and ball is None:
            raise ValueError("a physics referee needs a ball() callback")
        self._engine = engine
        self._gateways = dict(gateways)
        self._step_world = step_world
        self._decimation = int(decimation)
        self._dt = float(dt_s)
        self._recorder = recorder
        self._capture = capture
        self._ball = ball
        self._clock = clock or (lambda: self._engine.clock_s)
        self._referee = referee
        self._on_referee_call = on_referee_call
        self._last_touch = last_touch
        self._apply_physics_calls = apply_physics_calls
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

    # -- administration --------------------------------------------------
    def apply_admin(self, command: AdminCommand, *, issuer_kind: str = "") -> AdminResult:
        return self._engine.apply_admin(command, issuer_kind=issuer_kind)

    def apply_gc(
        self, datagram: bytes, *, seat_by_player: Mapping[tuple[int, int], str]
    ) -> tuple[AdminResult, ...]:
        adapter = GameControllerAdapter(self._engine)
        return adapter.apply(datagram, seat_by_player=seat_by_player)

    # -- main loop -------------------------------------------------------
    def tick(self) -> TickReport:
        self._engine.tick(self._dt)
        for seat, gateway in self._gateways.items():
            gateway.tick()
            self._record_command(seat, gateway)
        call = None
        if not self._engine.paused:
            self._step_world(self._decimation)
            call = self.finish_frame()
        else:
            self._record_state_changes()
        return self.report(call)

    # The Playtest scheduler can stop between these boundaries without
    # repeating a pilot decision or a controller update on the next advance.
    def sample_decisions(self) -> dict[str, PreparedDecision]:
        return {seat: gateway.sample_decision() for seat, gateway in self._gateways.items()}

    def apply_decisions(self, decisions: Mapping[str, PreparedDecision]) -> None:
        for seat, gateway in self._gateways.items():
            gateway.apply_decision(decisions[seat])
            self._record_command(seat, gateway)

    def finish_frame(self) -> RefereeCall | None:
        call = self._run_referee()
        self._record_frame()
        self.frame_index += 1
        self._record_state_changes()
        return call

    def report(self, call: RefereeCall | None = None) -> TickReport:
        return TickReport(
            frame_index=self.frame_index,
            sim_time=float(self._clock()),
            phase=self._engine.phase,
            score=self._engine.score,
            can_act={seat.seat: self._engine.can_act(seat.seat) for seat in self._engine.seats},
            referee_call=call,
        )

    def run(self, ticks: int) -> list[TickReport]:
        return [self.tick() for _ in range(max(0, int(ticks)))]

    def close(self) -> None:
        if self._recorder is not None:
            self._recorder.close()
            self._recorder = None

    # -- physics referee -------------------------------------------------
    def _run_referee(self) -> RefereeCall | None:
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
            float(self._clock()),
            last_touch=touch,
            phase=self._engine.phase,
        )
        if call is None:
            return None
        if self._apply_physics_calls:
            for command in call.commands():
                self._engine.apply_admin(command, issuer_kind="auto_referee")
        accepted = True if self._on_referee_call is None else self._on_referee_call(call) is not False
        if self._recorder is not None:
            self._recorder.event(
                "referee" if accepted else "referee_observation",
                sim_time=float(self._clock()),
                data=call.to_payload(),
            )
        return call

    # -- recording hooks -------------------------------------------------
    def _record_command(self, seat: str, gateway: RobotGateway) -> None:
        if self._recorder is None:
            return
        command = gateway.last_command
        if command is None or command.issuer == "executor":
            # The executor's own default hold is not a pilot decision.
            return
        signature = (command.skill, command.seq)
        if self._last_command.get(seat) == signature:
            return
        self._last_command[seat] = signature
        self._recorder.command(
            seat=seat,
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

    def _record_state_changes(self) -> None:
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
                data={seat: code for seat, code in self._engine.penalties.items()},
            )
            self._last_penalties = dict(self._engine.penalties)
        self._last_state = state
