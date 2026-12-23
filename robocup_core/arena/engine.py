"""Match state machine and the two privilege planes.

Two things must never mix:

* what a **pilot** may do (semantic skill commands, seat-local observation);
* what an **administrator** may do (referee calls, placing bodies, tuning physics).

So the arena exposes ``public_state(seat)`` to pilots and ``apply_admin(...)`` to
administrators, and the session mode decides which admin verbs are legal.  The
official GameController, a physics auto-referee, a human referee console and an
LLM referee all speak the same :class:`AdminCommand` language; only their
permissions differ.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from ..contracts.control import PilotIdentity
from ..contracts.rules import (
    AdminCommand,
    AdminVerb,
    MatchPhase,
    SessionMode,
    WorldSnapshot,
)
from ..contracts.observation import PublicMatchState, RefereeNotice


PHASE_ORDER: tuple[MatchPhase, ...] = (
    MatchPhase.INITIAL,
    MatchPhase.READY,
    MatchPhase.SET,
    MatchPhase.PLAY,
    MatchPhase.FINISHED,
)
_REFEREE_HISTORY_SIZE = 8

# Verbs an administrator may use, per session mode.  Referee authority is a
# separate question (see ``ArenaConfig.referee_issuers``): "may I referee" vs
# "may I touch the world".
SESSION_VERBS: Mapping[SessionMode, frozenset[AdminVerb]] = {
    SessionMode.OFFICIAL_MATCH: frozenset({AdminVerb.REFEREE}),
    SessionMode.INTERACTIVE: frozenset(
        {
            AdminVerb.REFEREE,
            AdminVerb.RESET_EPISODE,
            AdminVerb.PLACE_ROBOT,
            AdminVerb.PLACE_BALL,
            AdminVerb.PAUSE,
        }
    ),
    SessionMode.TRAINING_DEBUG: frozenset(AdminVerb),
}


@dataclass(frozen=True, slots=True)
class SeatSpec:
    """One occupied seat on the field."""

    seat: str
    team_id: int
    robot_id: str

    def __post_init__(self) -> None:
        if not self.seat or not self.robot_id:
            raise ValueError("SeatSpec requires both seat and robot_id")


@dataclass(frozen=True, slots=True)
class ArenaConfig:
    session_mode: SessionMode = SessionMode.INTERACTIVE
    half_duration_s: float = 600.0
    # Who may issue referee calls.  In an official match this is the vendored
    # GameController plus the simulator-side physics referee; a human debug
    # console is not on the list.
    referee_issuers: frozenset[str] = frozenset({"game_controller", "auto_referee"})
    restrict_set_play: bool = False

    def __post_init__(self) -> None:
        if self.half_duration_s <= 0.0:
            raise ValueError("half_duration_s must be positive")


@dataclass(frozen=True, slots=True)
class AdminResult:
    accepted: bool
    reason: str = ""

    def __bool__(self) -> bool:  # pragma: no cover - convenience
        return self.accepted


class MatchEngine:
    """Phase machine, score, clock and per-seat action rights."""

    def __init__(
        self,
        seats: tuple[SeatSpec, ...] = (),
        *,
        config: ArenaConfig | None = None,
    ) -> None:
        self.config = config or ArenaConfig()
        self._seats: dict[str, SeatSpec] = {}
        for spec in seats:
            if spec.seat in self._seats:
                raise ValueError(f"duplicate seat {spec.seat!r}")
            self._seats[spec.seat] = spec
        self.phase = MatchPhase.INITIAL
        self.score: tuple[int, int] = (0, 0)
        self.clock_s = 0.0
        self.generation = 0
        self.paused = False
        self.penalties: dict[str, str] = {}
        self.set_play: str = "none"
        self.set_play_team: int | None = None
        self.last_event: str = ""
        self.referee_notices: tuple[RefereeNotice, ...] = ()
        self._referee_seq = 0

    # -- roster ----------------------------------------------------------
    @property
    def seats(self) -> tuple[SeatSpec, ...]:
        return tuple(self._seats.values())

    def seat(self, seat: str) -> SeatSpec:
        try:
            return self._seats[seat]
        except KeyError as exc:
            raise KeyError(f"unknown seat {seat!r}") from exc

    def team_seats(self, team_id: int) -> tuple[SeatSpec, ...]:
        return tuple(spec for spec in self._seats.values() if spec.team_id == team_id)

    def team_index(self, seat: str) -> int:
        """Score-tuple index (0/1) for a seat."""

        team_ids = sorted({spec.team_id for spec in self._seats.values()})
        return team_ids.index(self.seat(seat).team_id)

    def seats_of_index(self, team_index: int) -> tuple[SeatSpec, ...]:
        return tuple(
            spec for spec in self._seats.values() if self.team_index(spec.seat) == team_index
        )

    # -- pilot-facing state ----------------------------------------------
    def public_state(self, seat: str) -> PublicMatchState:
        self.seat(seat)  # validate
        return PublicMatchState(
            phase=self.phase,
            score=self.score,
            clock_s=self.clock_s,
            can_act=self.can_act(seat),
            generation=self.generation,
            set_play=self.set_play,
            set_play_team=self.set_play_team,
            paused=self.paused,
            penalty=self.penalties.get(seat),
            referee_notices=self.referee_notices,
        )

    def can_act(self, seat: str) -> bool:
        if self.phase is not MatchPhase.PLAY or self.paused:
            return False
        if seat in self.penalties:
            return False
        return (
            not self.config.restrict_set_play
            or self.set_play_team is None
            or not self.seats_of_index(self.set_play_team)
            or self.team_index(seat) == self.set_play_team
        )

    def snapshot(self) -> WorldSnapshot:
        return WorldSnapshot(
            sim_time=self.clock_s,
            phase=self.phase,
            score=self.score,
            ball_world=(0.0, 0.0, 0.0),
            robots_world={},
            generation=self.generation,
        )

    # -- clock -----------------------------------------------------------
    def tick(self, dt: float) -> None:
        if dt < 0.0:
            raise ValueError("dt must not be negative")
        if self.phase is MatchPhase.PLAY and not self.paused:
            self.clock_s += float(dt)
            if self.clock_s >= self.config.half_duration_s:
                self.phase = MatchPhase.FINISHED
                self.last_event = "half_time"

    # -- administration --------------------------------------------------
    def apply_admin(self, command: AdminCommand, *, issuer_kind: str = "") -> AdminResult:
        mode = self.config.session_mode
        allowed = SESSION_VERBS[mode]
        if command.verb not in allowed:
            return AdminResult(False, f"forbidden_in_{mode.value}")

        if command.verb is AdminVerb.REFEREE:
            issuer = issuer_kind or command.issuer
            if mode is SessionMode.OFFICIAL_MATCH and issuer not in self.config.referee_issuers:
                return AdminResult(False, f"referee_issuer_not_authorised:{issuer}")
            return self._referee(command.params, command.issuer)

        if command.verb is AdminVerb.RESET_EPISODE:
            return self._reset_episode()
        if command.verb is AdminVerb.PLACE_ROBOT:
            return self._place_robot(command.params)
        if command.verb is AdminVerb.PLACE_BALL:
            return AdminResult(True, "ball_placed") if "x" in command.params else AdminResult(False, "missing_x")
        if command.verb is AdminVerb.PAUSE:
            self.paused = bool(command.params.get("paused", True))
            self.last_event = "paused" if self.paused else "resumed"
            return AdminResult(True, self.last_event)
        if command.verb is AdminVerb.SET_PHYSICS:
            if self.phase is MatchPhase.PLAY:
                return AdminResult(False, "physics_locked_during_play")
            return AdminResult(True, "physics_updated")
        if command.verb is AdminVerb.STEP:
            steps = int(command.params.get("steps", 1))
            if steps <= 0:
                return AdminResult(False, "invalid_steps")
            return AdminResult(True, f"stepped:{steps}")
        return AdminResult(False, "unhandled_verb")  # pragma: no cover

    def _referee(self, params: Mapping[str, Any], issuer: str) -> AdminResult:
        action = params.get("action")
        if action == "set_phase":
            return self.set_phase(
                str(params.get("phase", "")), issuer=issuer,
                preserve_set_play=params.get("preserve_set_play") is True,
            )
        if action == "kickoff":
            return self.kickoff(issuer=issuer)
        if action == "restart":
            return self.restart(issuer=issuer)
        if action == "set_play":
            play = str(params.get("play", "none"))
            if not play:
                return AdminResult(False, "invalid_set_play")
            team = params.get("team")
            if team is not None and team not in (0, 1):
                return AdminResult(False, "invalid_team")
            changed = (play, team) != (self.set_play, self.set_play_team)
            detail = str(params.get("detail") or "")
            self.set_play = play
            self.set_play_team = None if team is None else int(team)
            # Two successive balls can go out the same way before the first
            # set play clears. Their physics restarts still have distinct generations.
            new_out = detail in {"touch_line", "goal_line_wide"} and not any(
                notice.generation == self.generation and notice.kind == play
                for notice in self.referee_notices
            )
            if play not in {"none", "kickoff"} and (changed or new_out):
                self._notice(play, team=self.set_play_team, detail=detail)
            self.last_event = f"set_play:{play}"
            return AdminResult(True, self.last_event)
        if action == "score":
            team = params.get("team")
            if team not in (0, 1):
                return AdminResult(False, "invalid_team")
            scores = list(self.score)
            scores[int(team)] += 1
            self.score = (scores[0], scores[1])
            self.last_event = f"goal:{team}"
            return AdminResult(True, self.last_event)
        if action == "set_score":
            team = params.get("team")
            value = params.get("value")
            if team not in (0, 1):
                return AdminResult(False, "invalid_team")
            if not isinstance(value, int) or not 0 <= value <= 99:
                return AdminResult(False, "invalid_score")
            scores = list(self.score)
            scores[int(team)] = value
            self.score = (scores[0], scores[1])
            self.last_event = f"score_sync:{team}={value}"
            return AdminResult(True, self.last_event)
        if action == "penalize":
            seat = str(params.get("seat", ""))
            if seat not in self._seats:
                return AdminResult(False, "unknown_seat")
            code = str(params.get("code", "penalized"))
            if self.penalties.get(seat) != code:
                self._notice("penalize", team=self.team_index(seat), seat=seat, detail=code)
            self.penalties[seat] = code
            self.last_event = f"penalize:{seat}"
            return AdminResult(True, self.last_event)
        if action == "unpenalize":
            seat = str(params.get("seat", ""))
            if self.penalties.pop(seat, None) is not None:
                self._notice("unpenalize", team=self.team_index(seat), seat=seat)
            self.last_event = f"unpenalize:{seat}"
            return AdminResult(True, self.last_event)
        return AdminResult(False, f"unknown_referee_action:{action}")

    def _notice(self, kind: str, *, team: int | None, seat: str | None = None, detail: str = "") -> None:
        self._referee_seq += 1
        notice = RefereeNotice(self._referee_seq, self.generation, kind, team, seat, detail)
        self.referee_notices = (*self.referee_notices, notice)[-_REFEREE_HISTORY_SIZE:]

    def set_phase(
        self, phase: str, *, issuer: str = "", preserve_set_play: bool = False,
    ) -> AdminResult:
        try:
            target = MatchPhase(phase)
        except ValueError:
            return AdminResult(False, f"unknown_phase:{phase}")
        if target is MatchPhase.PLAY and self.phase is not MatchPhase.SET:
            return AdminResult(False, "play_requires_set")
        if self.phase is MatchPhase.FINISHED and target is not MatchPhase.INITIAL:
            return AdminResult(False, "match_finished")
        self.phase = target
        self.paused = False
        self.last_event = f"phase:{target.value}"
        if target is MatchPhase.INITIAL:
            self.penalties.clear()
            self.referee_notices = ()
        if target is MatchPhase.PLAY and not preserve_set_play:
            # The ball is in play again; the set play call is consumed.
            self.set_play = "none"
            self.set_play_team = None
        return AdminResult(True, self.last_event)

    def kickoff(self, *, issuer: str = "") -> AdminResult:
        """READY -> SET: a new kickoff invalidates in-flight pilot commands."""

        if self.phase not in (MatchPhase.INITIAL, MatchPhase.READY, MatchPhase.SET):
            return AdminResult(False, f"kickoff_not_allowed_in_{self.phase.value}")
        self.phase = MatchPhase.SET
        self.penalties.clear()
        self.generation += 1
        self.last_event = "kickoff"
        return AdminResult(True, self.last_event)

    def restart(self, *, issuer: str = "") -> AdminResult:
        """Whistle -> SET: legal from PLAY, invalidates in-flight commands."""

        if self.phase is MatchPhase.FINISHED:
            return AdminResult(False, "match_finished")
        self.phase = MatchPhase.SET
        self.generation += 1
        self.last_event = "restart"
        return AdminResult(True, self.last_event)

    def _reset_episode(self) -> AdminResult:
        self.phase = MatchPhase.INITIAL
        self.score = (0, 0)
        self.clock_s = 0.0
        self.paused = False
        self.penalties.clear()
        self.referee_notices = ()
        self.generation += 1
        self.last_event = "episode_reset"
        return AdminResult(True, self.last_event)

    def _place_robot(self, params: Mapping[str, Any]) -> AdminResult:
        seat = str(params.get("seat", ""))
        if seat not in self._seats:
            return AdminResult(False, "unknown_seat")
        for axis in ("x", "y", "yaw"):
            if axis not in params:
                return AdminResult(False, f"missing_{axis}")
        self.last_event = f"place:{seat}"
        return AdminResult(True, self.last_event)

    # -- convenience for the runner --------------------------------------
    def bind_pilot(self, seat: str, identity: PilotIdentity) -> SeatSpec:
        self.seat(seat)
        return self._seats[seat]
