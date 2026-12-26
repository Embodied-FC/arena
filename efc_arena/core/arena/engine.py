"""GameController projection and the two privilege planes.

Two things must never mix:

* what a **pilot** may do (semantic skill commands, robot-local observation);
* what an **administrator** may do (referee calls, placing bodies, tuning physics).

So the arena exposes ``public_state(robot_id)`` to pilots and ``apply_admin(...)`` to
administrators, and the session mode decides which admin verbs are legal.  The
official GameController, a physics auto-referee, a human referee console and an
LLM referee all speak the same :class:`AdminCommand` language; only their
permissions differ.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from ..contracts.rules import (
    AdminCommand,
    AdminVerb,
    MatchPhase,
    SessionMode,
    WorldSnapshot,
)
from ..contracts.observation import PublicMatchState, RefereeNotice
from .automatic_gc import AutomaticGC, PENALTY_CALLS, PENALTY_LABELS, RESTART_KINDS
from .gc_client import GameControllerRejected, GameControllerUnavailable


_REFEREE_HISTORY_SIZE = 8
_GC_PHASES = {
    "initial": MatchPhase.INITIAL,
    "ready": MatchPhase.READY,
    "set": MatchPhase.SET,
    "playing": MatchPhase.PLAY,
    "finished": MatchPhase.FINISHED,
    "timeout": MatchPhase.SET,
}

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
class RobotSpec:
    """A match robot and its player number within its team (1 blue, 2 red)."""

    robot_id: str
    team_id: int
    player_id: int

    def __post_init__(self) -> None:
        if not isinstance(self.robot_id, str) or not self.robot_id.strip():
            raise ValueError("robot_id must not be empty")
        if type(self.player_id) is not int or not 1 <= self.player_id <= 20:
            raise ValueError("player_id must be an integer from 1 to 20")


@dataclass(frozen=True, slots=True)
class ArenaConfig:
    session_mode: SessionMode = SessionMode.INTERACTIVE
    half_duration_s: float = 600.0
    # Who may issue referee calls.  In an official match this is the vendored
    # GameController plus the simulator-side physics referee; a human debug
    # console is not on the list.
    referee_issuers: frozenset[str] = frozenset({"game_controller", "auto_referee"})
    restrict_set_play: bool = False
    opening_team: int | None = None
    gc_binary: Path | None = None
    gc_team_numbers: tuple[int, int] = (1, 2)
    gc_command: tuple[str, ...] | None = None
    halves: int = 1

    def __post_init__(self) -> None:
        if not 0.0 < self.half_duration_s <= 86400.0:
            raise ValueError("half_duration_s must be positive and at most 86400")
        if type(self.halves) is not int or self.halves not in (1, 2):
            raise ValueError("halves must be 1 or 2")
        if (
            len(self.gc_team_numbers) != 2
            or len(set(self.gc_team_numbers)) != 2
            or any(type(number) is not int or not 1 <= number <= 254 for number in self.gc_team_numbers)
        ):
            raise ValueError("gc_team_numbers must contain two distinct numbers from 1 to 254")


@dataclass(frozen=True, slots=True)
class AdminResult:
    accepted: bool
    reason: str = ""

    def __bool__(self) -> bool:  # pragma: no cover - convenience
        return self.accepted


class MatchEngine:
    """Arena's view of a match whose rules are executed by the official GC."""

    def __init__(
        self,
        robots: tuple[RobotSpec, ...] = (),
        *,
        config: ArenaConfig | None = None,
        _external_gc: bool = False,
    ) -> None:
        self.config = config or ArenaConfig()
        self._robots: dict[str, RobotSpec] = {}
        team_players: set[tuple[int, int]] = set()
        for spec in robots:
            if spec.robot_id in self._robots:
                raise ValueError(f"duplicate robot_id {spec.robot_id!r}")
            key = (spec.team_id, spec.player_id)
            if key in team_players:
                raise ValueError(f"duplicate player_id {spec.player_id} on team {spec.team_id}")
            team_players.add(key)
            self._robots[spec.robot_id] = spec
        team_ids = sorted({spec.team_id for spec in robots})
        if len(team_ids) > 2:
            raise ValueError("a match can contain at most two teams")
        # Arena side IDs keep their slots even when the other side is empty.
        # Other team IDs fill the available slots in ascending order.
        side_team_ids = [team if team in team_ids else None for team in (1, 2)]
        for team in team_ids:
            if team not in (1, 2):
                side_team_ids[side_team_ids.index(None)] = team
        self._side_team_ids = tuple(side_team_ids)
        self._allowed: frozenset[str] = frozenset()
        self._gc_state: dict[str, Any] | None = None
        self._gc_error: str | None = None
        self._gc: AutomaticGC | None = None
        self._closed = False
        self.phase = MatchPhase.INITIAL
        self.blue_defends = "left"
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
        self._gc_players: dict[str, tuple[int, int]] = {}
        self._robot_by_gc_player: dict[tuple[int, int], str] = {}
        self._player_state: dict[str, dict[str, Any]] = {}

        if not _external_gc:
            teams = []
            for index, gc_team in enumerate(self.config.gc_team_numbers):
                team_robots = self.robots_of_index(index)
                for spec in team_robots:
                    self._gc_players[spec.robot_id] = (gc_team, spec.player_id)
                    self._robot_by_gc_player[gc_team, spec.player_id] = spec.robot_id
                teams.append({
                    "id": gc_team,
                    "name": ("Blue", "Red")[index],
                    "players": [spec.player_id for spec in team_robots],
                })
            opening_team = self.config.opening_team
            if opening_team is None:
                opening_index = 0
            elif opening_team in self._side_team_ids:
                opening_index = self._side_team_ids.index(opening_team)
            elif None in self._side_team_ids and opening_team in (1, 2):
                opening_index = opening_team - 1
            else:
                raise ValueError("opening_team must be in this match")
            self._gc = AutomaticGC(
                binary=self.config.gc_binary, teams=teams,
                kickoff_team=self.config.gc_team_numbers[opening_index],
                duration_s=self.config.half_duration_s,
                halves=self.config.halves,
                command=self.config.gc_command,
            )
            try:
                self._project_gc()
            except BaseException:
                self.close()
                raise

    # -- roster ----------------------------------------------------------
    @property
    def robots(self) -> tuple[RobotSpec, ...]:
        return tuple(self._robots.values())

    def robot(self, robot_id: str) -> RobotSpec:
        try:
            return self._robots[robot_id]
        except KeyError as exc:
            raise KeyError(f"unknown robot_id {robot_id!r}") from exc

    def team_robots(self, team_id: int) -> tuple[RobotSpec, ...]:
        return tuple(spec for spec in self._robots.values() if spec.team_id == team_id)

    def team_index(self, robot_id: str) -> int:
        """Score-tuple index (0/1) for a robot."""

        return self._side_team_ids.index(self.robot(robot_id).team_id)

    def robots_of_index(self, team_index: int) -> tuple[RobotSpec, ...]:
        if 0 <= team_index < len(self._side_team_ids):
            team_id = self._side_team_ids[team_index]
            if team_id is not None:
                return self.team_robots(team_id)
        return ()

    # -- pilot-facing state ----------------------------------------------
    def public_state(self, robot_id: str) -> PublicMatchState:
        self.robot(robot_id)  # validate
        return PublicMatchState(
            phase=self.phase,
            score=self.score,
            clock_s=self.clock_s,
            can_act=self.can_act(robot_id),
            generation=self.generation,
            set_play=self.set_play,
            set_play_team=self.set_play_team,
            paused=self.paused,
            penalty=self.penalties.get(robot_id),
            referee_notices=self.referee_notices,
        )

    def can_act(self, robot_id: str) -> bool:
        if self.phase is not MatchPhase.PLAY or self.paused:
            return False
        if robot_id not in self._allowed:
            return False
        return (
            not self.config.restrict_set_play
            or self.set_play_team is None
            or not self.robots_of_index(self.set_play_team)
            or self.team_index(robot_id) == self.set_play_team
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

    # -- GameController projection ----------------------------------------
    @property
    def gc_state(self) -> dict[str, Any] | None:
        """Latest unmodified official JSON snapshot; callers cannot mutate it."""

        return deepcopy(self._gc_state)

    @property
    def gc_robot_packet_hex(self) -> str | None:
        """Read just the immutable official player datagram, without the host snapshot."""

        state = self._gc_state
        packet = state.get("robot_packet_hex") if state is not None else None
        return packet if isinstance(packet, str) else None

    @property
    def gc_error(self) -> str | None:
        return self._gc_error

    @property
    def half(self) -> int:
        # Arena starts with Blue defending left. A mercy finish can mark the
        # GC phase "second_half" without ever switching the actual ends.
        return 2 if self.config.halves == 2 and self.blue_defends == "right" else 1

    @property
    def match_complete(self) -> bool:
        return self.phase is MatchPhase.FINISHED and (
            self.config.halves == 1 or (self._gc_state or {}).get("phase") == "second_half"
        )

    def switch_half(self) -> AdminResult:
        """Ask the official controller to switch sides between two halves."""
        return self._perform(lambda gc: gc.request("switch_half"), "switch_half", generation=True)

    def observe_gc_actions(self, callback: Callable) -> None:
        assert self._gc is not None
        self._gc.on_action = callback

    @property
    def gc_action_state(self) -> dict[str, Any]:
        return self._gc.state if self._gc is not None else self._gc_state or {}

    def _project_gc(self, *, generation: bool = False, detail: str = "") -> None:
        assert self._gc is not None
        state = self._gc.state
        stopped = state["stopped"]
        phase = _GC_PHASES[state["state"]]
        teams = state["teams"]
        play = state["set_play"] or "none"
        kicking_team = state["kicking_team"]
        team_index = None if kicking_team is None or play == "none" else next(
            i for i, team in enumerate(teams) if team["id"] == kicking_team
        )
        if phase is MatchPhase.PLAY and stopped and play not in {"none", "kickoff"}:
            # Simple restarts stay in PLAYING internally with the stop flag
            # set; the Arena-facing SET label tells Pilots to hold the ball.
            phase = MatchPhase.SET
        penalties = {}
        allowed = set()
        player_state = {}
        for team in teams:
            for player in team["players"]:
                robot_id = self._robot_by_gc_player[team["id"], player["number"]]
                player_state[robot_id] = player
                penalty = player["penalty"]
                if penalty is not None:
                    penalties[robot_id] = PENALTY_LABELS.get(penalty, penalty)
                elif player["can_act"]:
                    allowed.add(robot_id)
        clock_s = max(0.0, self._gc.duration_s - state["primary_seconds"])
        public_play = "corner" if play == "corner_kick" else play
        was_play, old_penalties = (self.set_play, self.set_play_team), self.penalties
        if generation:
            self.generation += 1
        self._gc_state = state
        self.phase, self.paused = phase, bool(stopped)
        self.blue_defends = teams[0]["defends"]
        self.score = (teams[0]["score"], teams[1]["score"])
        self.clock_s = clock_s
        self.set_play, self.set_play_team = public_play, team_index
        self.penalties, self._allowed = penalties, frozenset(allowed)
        self._player_state = player_state
        if phase is MatchPhase.INITIAL:
            self.referee_notices = ()
            return
        if public_play not in {"none", "kickoff"} and (
            was_play != (public_play, team_index) or (generation and detail)
        ):
            self._notice(public_play, team=team_index, detail=detail)
        elif generation and detail and public_play == "kickoff" and team_index is None:
            self._notice("drop_ball", team=None, detail=detail)
        for robot_id, code in penalties.items():
            if old_penalties.get(robot_id) != code:
                self._notice("penalize", team=self.team_index(robot_id), robot_id=robot_id, detail=code)
        for robot_id in old_penalties.keys() - penalties.keys():
            self._notice("unpenalize", team=self.team_index(robot_id), robot_id=robot_id)

    def _fail_closed(self, error: Exception) -> None:
        if self._gc_error is None:
            self._gc_error = str(error)
            self.last_event = "official_game_controller_unavailable"
            self.generation += 1
            self.paused = True
            self._allowed = frozenset()
            if self._gc is not None:
                self._gc.close()

    def _perform(
        self, callback: Callable[[AutomaticGC], None], event: str, *,
        generation: bool = False, detail: str = "",
    ) -> AdminResult:
        if self._closed:
            return AdminResult(False, "match_closed")
        if self._gc_error is not None:
            return AdminResult(False, self.last_event)
        if self._gc is None:
            return AdminResult(False, "externally_controlled_match")
        before = self._gc.state
        try:
            callback(self._gc)
            self._project_gc(generation=generation, detail=detail)
        except GameControllerRejected as exc:
            if self._gc.state is not before:
                try:
                    self._project_gc()
                except (KeyError, IndexError, TypeError, ValueError, StopIteration) as bad_state:
                    self._fail_closed(bad_state)
                    return AdminResult(False, self.last_event)
            return AdminResult(False, str(exc))
        except (GameControllerUnavailable, KeyError, IndexError, TypeError, ValueError, StopIteration) as exc:
            self._fail_closed(exc)
            return AdminResult(False, self.last_event)
        if event:
            self.last_event = event
        return AdminResult(True, event)

    def tick(self, dt: float) -> None:
        if not isfinite(dt) or not 0.0 <= dt <= 86400.0:
            raise ValueError("dt must be finite and between 0 and 86400")
        if self._closed or self._gc is None or self._gc_error is not None:
            return
        if self._gc.transport.process.poll() is not None:
            self._fail_closed(GameControllerUnavailable("official GameController stopped"))
        elif dt and not self.paused and self.phase not in (MatchPhase.INITIAL, MatchPhase.FINISHED):
            self._advance_clock(dt)

    def physics_deadline(self, interval_s: float) -> float | None:
        """Time left if the official half clock expires in this interval."""
        state = self._gc_state
        if state is None or not state["primary_running"] or (self._gc is not None and self.paused):
            return None
        remaining = max(0.0, state["primary_seconds"])
        return remaining if remaining <= interval_s + 1e-12 else None

    def finish_physics_interval(self, elapsed_s: float) -> None:
        # The interval has already been played. A whistle at its end can stop
        # the next interval, but cannot cancel the time that was just played.
        if self.phase is not MatchPhase.FINISHED:
            self._advance_clock(max(elapsed_s, 1e-9))

    def _advance_clock(self, dt: float) -> None:
        self._perform(lambda gc: gc.request("tick", seconds=float(dt)), "")
        if self.phase is MatchPhase.FINISHED:
            self.last_event = "half_time"

    def configure_network(
        self, *, targets: Iterable[str], team_interfaces: Mapping[int, str] | None = None,
    ) -> None:
        """Configure the official controller's network endpoints."""

        result = self._perform(
            lambda gc: gc.configure_network(targets=targets, team_interfaces=team_interfaces), "",
        )
        if not result:
            raise GameControllerUnavailable(result.reason)

    def ball_touched(self, robot_id: str) -> AdminResult:
        """Release an awarded set play when the eligible side plays the ball."""

        if robot_id not in self._gc_players:
            return AdminResult(False, "unknown_robot")
        if not self.can_act(robot_id) or self.set_play_team != self.team_index(robot_id):
            return AdminResult(False, "not_awarded_team")
        team, player = self._gc_players[robot_id]
        return self._perform(lambda gc: gc.request("ball_touched", team=team, player=player), "")

    def penalty_seconds(self, robot_id: str) -> float | None:
        """Remaining GC penalty time, absent before the timer starts."""

        return self._player_state.get(robot_id, {}).get("penalty_seconds")

    def penalty_duration_seconds(self, robot_id: str) -> float | None:
        """Duration assigned by the GC when the player was penalized."""

        return self._player_state.get(robot_id, {}).get("penalty_duration_seconds")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.paused = True
        if self._gc is not None:
            self._gc.close()

    # -- administration --------------------------------------------------
    def apply_admin(self, command: AdminCommand, *, issuer_kind: str = "") -> AdminResult:
        mode = self.config.session_mode
        allowed = SESSION_VERBS[mode]
        if command.verb not in allowed:
            return AdminResult(False, f"forbidden_in_{mode.value}")
        if self._closed:
            return AdminResult(False, "match_closed")
        if self._gc_error is not None:
            return AdminResult(False, self.last_event)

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
            paused = bool(command.params.get("paused", True))
            return self._perform(lambda gc: gc.set_paused(paused), "paused" if paused else "resumed")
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
            kind = RESTART_KINDS.get(play, play)
            if play not in RESTART_KINDS and play not in {"none", "kickoff"}:
                return AdminResult(False, "invalid_set_play")
            team = params.get("team")
            if team is not None and team not in (0, 1):
                return AdminResult(False, "invalid_team")
            detail = str(params.get("detail") or "")
            return self._perform(
                lambda gc: gc.award(kind, self._gc_team_number(team)),
                f"set_play:{play}", generation=play not in {"none", "kickoff"}, detail=detail,
            )
        if action == "score":
            team = params.get("team")
            if team not in (0, 1):
                return AdminResult(False, "invalid_team")
            return self._perform(
                lambda gc: gc.request("goal", team=self._gc_team_number(team)),
                f"goal:{team}", generation=True,
            )
        if action == "penalize":
            robot_id = str(params.get("robot_id", ""))
            if robot_id not in self._gc_players:
                return AdminResult(False, "unknown_robot")
            code = str(params.get("code", "penalized"))
            call = PENALTY_CALLS.get(code)
            if call is None:
                return AdminResult(False, "unknown_penalty")
            label = {"request_for_pick_up": "manual"}.get(call, call)
            if self.penalties.get(robot_id) == label:
                return AdminResult(True, f"penalize:{robot_id}")
            team, player = self._gc_players[robot_id]
            return self._perform(
                lambda gc: gc.request("penalize", team=team, player=player, call=call), f"penalize:{robot_id}",
            )
        if action == "unpenalize":
            robot_id = str(params.get("robot_id", ""))
            if robot_id not in self._gc_players:
                return AdminResult(False, "unknown_robot")
            if robot_id not in self.penalties:
                return AdminResult(True, f"unpenalize:{robot_id}")
            team, player = self._gc_players[robot_id]
            force = params.get("force", True)
            if type(force) is not bool:
                return AdminResult(False, "invalid_force")
            return self._perform(
                lambda gc: gc.request("unpenalize", team=team, player=player, force=force),
                f"unpenalize:{robot_id}",
            )
        return AdminResult(False, f"unknown_referee_action:{action}")

    def _gc_team_number(self, index: int | None) -> int | None:
        return None if index is None else self.config.gc_team_numbers[index]

    def _notice(self, kind: str, *, team: int | None, robot_id: str | None = None, detail: str = "") -> None:
        self._referee_seq += 1
        notice = RefereeNotice(self._referee_seq, self.generation, kind, team, robot_id, detail)
        self.referee_notices = (*self.referee_notices, notice)[-_REFEREE_HISTORY_SIZE:]

    def set_phase(
        self, phase: str, *, issuer: str = "", preserve_set_play: bool = False,
    ) -> AdminResult:
        try:
            target = MatchPhase(phase)
        except ValueError:
            return AdminResult(False, f"unknown_phase:{phase}")
        if self.phase is MatchPhase.FINISHED and target is not MatchPhase.INITIAL:
            return AdminResult(False, "match_finished")
        if target is MatchPhase.INITIAL:
            return self._perform(lambda gc: gc.reset(self.config.half_duration_s), "phase:initial", generation=True)
        if target is MatchPhase.READY:
            def ready(gc: AutomaticGC) -> None:
                gc.prepare(self.config.half_duration_s)
                if gc.state["state"] != "ready":
                    gc.request("ready")
            return self._perform(ready, "phase:ready")
        if target is MatchPhase.SET:
            def set_play(gc: AutomaticGC) -> None:
                gc.prepare(self.config.half_duration_s)
                gc.set()
            return self._perform(set_play, "phase:set")
        if target is MatchPhase.PLAY:
            return self._perform(
                lambda gc: gc.play(preserve_set_play=preserve_set_play), "phase:play",
            )
        return self._perform(lambda gc: gc.request("finish"), "phase:finished")

    def kickoff(self, *, issuer: str = "") -> AdminResult:
        """READY -> SET: a new kickoff invalidates in-flight pilot commands."""

        if self.phase not in (MatchPhase.INITIAL, MatchPhase.READY, MatchPhase.SET):
            return AdminResult(False, f"kickoff_not_allowed_in_{self.phase.value}")
        def begin(gc: AutomaticGC) -> None:
            gc.prepare(self.config.half_duration_s)
            gc.set()
        return self._perform(begin, "kickoff", generation=True)

    def restart(self, *, issuer: str = "") -> AdminResult:
        """Whistle -> SET: legal from PLAY, invalidates in-flight commands."""

        if self.phase is MatchPhase.FINISHED:
            return AdminResult(False, "match_finished")
        def restart(gc: AutomaticGC) -> None:
            gc.prepare(self.config.half_duration_s)
            gc.restart()
        return self._perform(restart, "restart", generation=True)

    def _reset_episode(self) -> AdminResult:
        return self._perform(lambda gc: gc.reset(self.config.half_duration_s), "episode_reset", generation=True)

    def _place_robot(self, params: Mapping[str, Any]) -> AdminResult:
        robot_id = str(params.get("robot_id", ""))
        if robot_id not in self._robots:
            return AdminResult(False, "unknown_robot")
        for axis in ("x", "y", "yaw"):
            if axis not in params:
                return AdminResult(False, f"missing_{axis}")
        self.last_event = f"place:{robot_id}"
        return AdminResult(True, self.last_event)
