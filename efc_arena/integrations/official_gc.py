"""Adapt the official manual referee to Arena's software and hardware robots."""

from __future__ import annotations

import logging
import math
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import Future, TimeoutError
from copy import deepcopy
from pathlib import Path
from queue import Empty, Full, Queue
from typing import TYPE_CHECKING, Any

from efc_arena.core.arena import ArenaConfig, MatchEngine, RobotSpec
from efc_arena.core.arena.gc_client import (
    ControllerProcess,
    DEFAULT_GC_BINARY as DEFAULT_GC_BINARY,
    GameControllerRejected as OfficialGCRejected,
    GameControllerUnavailable as OfficialGCUnavailable,
)
from efc_arena.core.contracts import MatchPhase, SessionMode, WorldPose

from efc_arena.server.ready_positions import ReadyPositions, ReadyPositionsRejected

if TYPE_CHECKING:
    from efc_arena.core.arena.referee import RefereeCall

    from efc_arena.server.app import MatchHost

_PHASES = {
    "initial": MatchPhase.INITIAL,
    "ready": MatchPhase.READY,
    "set": MatchPhase.SET,
    "playing": MatchPhase.PLAY,
    "finished": MatchPhase.FINISHED,
    "timeout": MatchPhase.SET,
}
_RESTARTS = {"out", "free_kick", "restart"}
_REVIEW_BLOCKED_COMMANDS = {"resume", "finish", "half_time"}
_READY_POSITION_COMMANDS = {"set_ready_positions", "apply_ready_positions"}
_MOTION_COMMANDS = {"ready", "set", "play", "resume"}
_KINDS = {
    "throw_in", "kick_in", "goal_kick", "corner_kick", "direct_free_kick",
    "indirect_free_kick", "penalty_kick", "free_kick",
}
_COMMANDS = {
    "ready": ((), ()),
    "set": ((), ()),
    "play": ((), ()),
    "finish": ((), ()),
    "half_time": ((), ()),
    "switch_half": ((), ()),
    "pause": ((), ()),
    "resume": ((), ()),
    "finish_set_play": ((), ()),
    "drop_ball": ((), ()),
    "goal": (("team",), ()),
    "penalize": (("team", "player"), ("call", "kind")),
    "unpenalize": (("team", "player"), ("force",)),
    **{op: (("team", "kind"), ()) for op in _RESTARTS},
    "set_automatic_calls": (("enabled",), ()),
    "set_ready_positions": (("team", "positions"), ()),
    "apply_ready_positions": (("team",), ()),
}


class OfficialMatchMirror(MatchEngine):
    """Expose one official snapshot to Pilot gates, recording and spectator APIs."""

    def __init__(self, robots: tuple[RobotSpec, ...], half_duration_s: float, *, halves: int = 2) -> None:
        super().__init__(
            robots,
            config=ArenaConfig(
                session_mode=SessionMode.OFFICIAL_MATCH,
                half_duration_s=half_duration_s,
                halves=halves,
                restrict_set_play=True,
                referee_issuers=frozenset(),
            ),
            _external_gc=True,
        )
        self._epoch: tuple | None = None

    def tick(self, dt: float) -> None:
        # The runner's local clock must never advance a second rule machine.
        pass

    def can_act(self, robot_id: str) -> bool:
        if self.phase is MatchPhase.READY:
            return not self.paused and robot_id in self._allowed
        return super().can_act(robot_id)

    def project(
        self,
        state: dict[str, Any],
        *,
        gc_state: dict[str, Any] | None = None,
        pending_out: bool = False,
        restart_detail: str = "",
    ) -> None:
        teams = sorted(state["teams"], key=lambda team: team["id"])
        phase = _PHASES[state["state"]]
        current_set_play = state["set_play"] or "none"
        target = state["kicking_team"]
        epoch = (state["phase"], phase, state["stopped"], current_set_play, target)
        old_set_play = (self.set_play, self.set_play_team)
        old_penalties = self.penalties
        if self._epoch is not None and self._epoch != epoch:
            self.generation += 1
        self._epoch = epoch
        self.blue_defends = teams[0]["defends"]
        self.phase = phase
        self.paused = bool(
            pending_out or state["stopped"] or state["state"] in ("initial", "finished", "timeout")
        )
        self.score = (teams[0]["score"], teams[1]["score"])
        self.clock_s = max(0.0, self.config.half_duration_s - state["primary_seconds"])
        self.set_play = "corner" if current_set_play == "corner_kick" else current_set_play
        self.set_play_team = (
            None if self.set_play == "none" or target is None
            else next(i for i, team in enumerate(teams) if team["id"] == target)
        )
        players = [player for team in teams for player in team["players"]]
        self._player_state = {p["robot_id"]: p for p in players}
        self.penalties = {p["robot_id"]: p["penalty"] for p in players if p["penalty"] is not None}
        self._allowed = frozenset(p["robot_id"] for p in players if p["can_act"] and p["penalty"] is None)
        if self.phase is MatchPhase.INITIAL:
            self.referee_notices = ()
        else:
            if self.set_play not in ("none", "kickoff") and old_set_play != (self.set_play, self.set_play_team):
                self._notice(self.set_play, team=self.set_play_team, detail=restart_detail)
            for robot_id, code in self.penalties.items():
                if old_penalties.get(robot_id) != code:
                    self._notice("penalize", team=self.team_index(robot_id), robot_id=robot_id, detail=code)
            for robot_id in old_penalties.keys() - self.penalties.keys():
                self._notice("unpenalize", team=self.team_index(robot_id), robot_id=robot_id)
        if gc_state is not None:
            self._gc_state = gc_state


class OfficialGameControllerBridge:
    """Translate physics geometry into GC calls and apply confirmed physical restarts."""

    def __init__(
        self,
        match: MatchHost,
        engine: OfficialMatchMirror,
        binary: Path = DEFAULT_GC_BINARY,
        *,
        gc_command: Sequence[str] | None = None,
    ) -> None:
        from efc_arena.server.automatic_calls import AutomaticCalls

        self.match = match
        self.engine = engine
        self._requests: Queue = Queue(maxsize=16)
        self._state: dict[str, Any] | None = None
        self._snapshot: dict[str, Any] = {}
        self._legal_actions: list[dict[str, Any]] = []
        self._error: str | None = None
        self._transport_closed = False
        self._events: deque = deque(maxlen=40)
        self._event_id = 0
        self._automatic_calls = AutomaticCalls()
        self._automatic_enabled = True
        self._ready_positions = ReadyPositions(match)
        self._pending_out: RefereeCall | None = None
        self._pending_ruling: int | None = None
        self._review_interval_s = 0.0
        self._robot_ids_by_player = {
            (robot.team_id, robot.player_id): robot.robot_id for robot in engine.robots
        }
        self._teams_by_robot = {robot.robot_id: robot.team_id for robot in engine.robots}
        self._gc_teams = dict(enumerate(match.config.gc_team_numbers, start=1))
        self._arena_teams = {number: team for team, number in self._gc_teams.items()}
        self._transport = ControllerProcess(binary, command=gc_command)
        try:
            self._apply("setup", teams=[
                {"id": self._gc_teams[team], "name": name, "players": [n for t, n in self._robot_ids_by_player if t == team]}
                for team, name in ((1, "Blue"), (2, "Red"))
            ], kickoff_team=self._gc_teams[match.config.opening_team],
                half_seconds=match.config.duration_s, auto_finish=True, single_half=match.config.halves == 1)
        except BaseException:
            self.close()
            raise

    def status(self) -> dict[str, Any]:
        if self._error is not None:
            raise OfficialGCUnavailable(self._error)
        return deepcopy(self._snapshot)

    def action(self, command: str, /, **params: Any) -> dict[str, Any]:
        if self._error is not None:
            raise OfficialGCUnavailable(self._error)
        self._validate_action(command, params)
        completion: Future = Future()
        try:
            self._requests.put_nowait((completion, command, params))
        except Full as exc:
            raise OfficialGCUnavailable("official referee command queue is full") from exc
        try:
            return completion.result(timeout=5.0)
        except TimeoutError as exc:
            queued = completion.cancel()
            raise OfficialGCUnavailable(
                "match loop did not accept the referee command"
                if queued else "referee response delayed; check current state before retrying"
            ) from exc

    def _validate_action(self, command: str, params: dict[str, Any]) -> None:
        if command not in _COMMANDS:
            raise OfficialGCRejected(f"unknown official referee command: {command}")
        required, optional = _COMMANDS[command]
        if not set(required).issubset(params) or set(params).difference(required, optional):
            raise OfficialGCRejected(f"invalid parameters for {command}")
        for key, value in params.items():
            if key in ("enabled", "force") and type(value) is not bool:
                raise OfficialGCRejected(f"{key} must be a boolean")
            if key in ("team", "player") and type(value) is not int:
                raise OfficialGCRejected(f"{key} must be an integer")
            if key in ("kind", "call") and (not isinstance(value, str) or not 0 < len(value) <= 64):
                raise OfficialGCRejected("invalid call kind")
        if "kind" in params and "call" in params:
            raise OfficialGCRejected("specify only one penalty call")
        team, player = params.get("team"), params.get("player")
        if team is not None and team not in (1, 2):
            raise OfficialGCRejected("unknown team")
        if player is not None and (team, player) not in self._robot_ids_by_player:
            raise OfficialGCRejected("unknown player")
        if command in _RESTARTS and params["kind"] not in _KINDS:
            raise OfficialGCRejected("unknown restart kind")

    def apply_operator_action(self) -> None:
        """Handle at most one operator action before this control frame."""
        if self._error is None and self._transport.process.poll() is not None:
            self._fail("official GameController stopped unexpectedly")
        try:
            completion, command, params = self._requests.get_nowait()
        except Empty:
            pass
        else:
            if completion.set_running_or_notify_cancel():
                cause = self._pending_ruling
                self.match._gc_source, self.match._gc_ruling = "operator", cause
                try:
                    if self._error is not None:
                        raise OfficialGCUnavailable(self._error)
                    if self._pending_out is not None and command in _REVIEW_BLOCKED_COMMANDS:
                        raise OfficialGCRejected("resolve the pending ball review first")
                    if command in _MOTION_COMMANDS:
                        self._require_hardware_ready()
                    if command == "set_automatic_calls":
                        self._automatic_enabled = params["enabled"]
                        self._automatic_calls.reset()
                        self._publish()
                    elif command in _READY_POSITION_COMMANDS:
                        assert self._state is not None
                        try:
                            self._ready_positions.execute(command, self._state, **params)
                        except ReadyPositionsRejected as exc:
                            raise OfficialGCRejected(str(exc)) from exc
                        if command == "apply_ready_positions":
                            self._automatic_calls.reset()
                            self.engine.generation += 1
                    else:
                        self._apply(command, physics_call=self._pending_out if command in _RESTARTS else None,
                                    **params)
                    event = {"kind": "official_action", "action": command, "source": "operator",
                             "ruling_id": cause, "accepted": True,
                             **{key: value for key, value in params.items() if key != "positions"}}
                    if command == "unpenalize":
                        assert self._state is not None
                        player = next(
                            p for team in self._state["teams"] if team["id"] == params["team"]
                            for p in team["players"] if p["number"] == params["player"]
                        )
                        event["effect"] = (
                            "penalty_cleared" if player["penalty"] is None else
                            "penalty_timer_stopped" if player["penalty_seconds"] is None else
                            "penalty_timer_started"
                        )
                    self._record(event)
                    if self._pending_out is None and self._review_interval_s:
                        elapsed, self._review_interval_s = self._review_interval_s, 0.0
                        self.match._gc_source = "automatic"
                        self._advance_clock(elapsed)
                    if self._error is None:
                        completion.set_result(self.status())
                    else:
                        completion.set_exception(OfficialGCUnavailable(self._error))
                except (OfficialGCUnavailable, OfficialGCRejected) as exc:
                    self._record({"kind": "official_action", "action": command, "source": "operator",
                                  "ruling_id": cause, "accepted": False, "reason": str(exc)})
                    completion.set_exception(exc)
                except Exception:
                    logging.exception("official referee action failed while updating Arena")
                    reason = "failed to apply an official referee decision in Arena"
                    self._fail(reason)
                    completion.set_exception(OfficialGCUnavailable(reason))
                finally:
                    self.match._gc_source, self.match._gc_ruling = "automatic", None

    def _require_hardware_ready(self) -> None:
        wb = self.match
        if wb.config.hardware_only and not wb._hardware_started:
            raise OfficialGCRejected("hardware not ready: waiting for robot connections")
        if wb.config.external_robots:
            callbacks = wb.external_motion.keys() & wb.external_sensors.keys()
            missing = wb.config.external_robots - callbacks
            pending = missing | set(wb._pending_hardware())
            if pending:
                raise OfficialGCRejected(f"hardware not ready: {', '.join(sorted(pending))}")

    def tick(self, dt_s: float, *, advanced: bool) -> None:
        """Advance official clocks after the just-completed physics interval."""
        if self._pending_out is not None:
            # The stop whistle leaves the primary clock running. Charge only
            # the played interval, before READY can suppress the first tick.
            # At the deadline, defer Finish until the operator has ruled.
            if advanced:
                if self.engine.physics_deadline(dt_s) is None:
                    self._advance_clock(dt_s)
                else:
                    self._review_interval_s = dt_s
            return
        self._advance_clock(dt_s)

    def _advance_clock(self, dt_s: float) -> None:
        if self._error is None:
            try:
                self._apply("tick", seconds=dt_s)
            except OfficialGCRejected as exc:
                self._fail(f"official GameController rejected its simulation clock: {exc}")
            except OfficialGCUnavailable:
                pass

    def configure_network(
        self, *, targets: Iterable[str], team_interfaces: Mapping[int, str] | None = None,
    ) -> None:
        """Configure the controller's hardware network before starting the match loop."""
        self._apply("network", targets=list(targets), team_interfaces=dict(team_interfaces or {}))

    def report_restart_touch(self, robot_id: str) -> None:
        """Forward the shared observer's confirmed restart touch to the GC."""
        if self._error is not None:
            return
        try:
            robot = self.engine.robot(robot_id)
            self._apply("ball_touched", team=robot.team_id, player=robot.player_id)
        except (OfficialGCRejected, OfficialGCUnavailable):
            pass

    def observe_call(self, crossing: RefereeCall, call: RefereeCall | None, reason: str) -> str:
        if self._error is not None:
            return "rejected"
        if call is not None:
            try:
                if call.kind == "goal":
                    self._apply("goal", team=call.team + 1, physics_call=call)
                else:
                    self._apply("restart", team=call.restart_team + 1, kind={
                        "corner": "corner_kick",
                    }.get(call.restart, call.restart), physics_call=call)
                self._record_physics(call)
                return "awarded"
            except OfficialGCRejected as exc:
                reason = f"GameController rejected the physical ruling: {exc}"
            except OfficialGCUnavailable:
                return "rejected"
        self._hold_for_review(crossing, reason)
        return "review"

    def observe_robot_contacts(self) -> None:
        if (
            self._automatic_enabled and self._error is None and not self.engine.paused
            and self.engine.phase in (MatchPhase.PLAY, MatchPhase.SET)
        ):
            self._automatic_calls.note_robot_contacts(self.match.scene)

    def observe_automatic_calls(self) -> None:
        if self._error is not None:
            return
        for call in self._automatic_calls.observe(self.match, enabled=self._automatic_enabled):
            event = call.to_event()
            if not call.review_only:
                source, self.match._gc_source = self.match._gc_source, "auto_referee"
                try:
                    robot = self.engine.robot(call.robot_id)
                    self._apply("penalize", team=robot.team_id, player=robot.player_id, call=call.reason)
                except OfficialGCRejected as exc:
                    event = {**event, "kind": "automatic_review", "status": str(exc)}
                except OfficialGCUnavailable:
                    return
                finally:
                    self.match._gc_source = source
            self._record(event)

    def _record_physics(self, call: RefereeCall) -> None:
        self.match.referee_calls.append(call)
        self._record({**call.to_payload(), "source": "official_gc", "ruling_id": self.match._gc_ruling})

    def _record(self, event: dict[str, Any]) -> None:
        self._event_id += 1
        event["id"] = self._event_id
        event.setdefault("sim_time_s", self.match.scene.sim_time)
        self._events.append(event)
        self.match.match_events.append(event)
        self.match.runner.record_event(event)
        self._publish()

    def _hold_for_review(self, call: RefereeCall, reason: str) -> None:
        if self._error is not None or self._state is None:
            return
        self._pending_out = call
        self._pending_ruling = self.match._gc_ruling
        self.engine.project(self._state, pending_out=True)
        self._record({
            **call.to_payload(), "kind": "physics_review", "source": "auto_referee", "reason": reason,
            "ruling_id": self._pending_ruling,
        })
        if not self._state["stopped"]:
            try:
                self._apply("pause")
            except (OfficialGCRejected, OfficialGCUnavailable):
                pass

    def _apply(self, op: str, *, physics_call: RefereeCall | None = None, **params: Any) -> None:
        previous = self._state
        previous_penalties = self.engine.penalties
        # No restart will be played at the whistle. In particular, a late
        # operator ruling must not replace the already recorded physical frame.
        ends_half = bool(self._review_interval_s) or (
            physics_call is not None and self.match.runner.ends_half
        )
        if (op in _RESTARTS and previous is not None and previous["set_play"] is not None
                and previous["kicking_team"] == params["team"]):
            self._apply("finish_set_play")
        try:
            if "team" in params:
                params["team"] = self._gc_teams[params["team"]]
            reply = self._transport.request(op, **params)
            gc_state = reply["state"]
            state = self._arena_state(gc_state)
            self._validate_state(state)
            legal_actions = [
                dict(action, team=self._arena_teams[action["team"]]) if "team" in action else action
                for action in reply["actions"]
            ]
        except OfficialGCRejected as exc:
            self.match._record_gc_action(op, params, str(exc), self.engine.gc_action_state)
            raise
        except OfficialGCUnavailable as exc:
            self.match._record_gc_action(op, params, str(exc), self.engine.gc_action_state)
            self._fail(str(exc))
            raise
        except (KeyError, TypeError) as exc:
            reason = f"invalid official match snapshot: {exc}"
            self._fail(reason)
            raise OfficialGCUnavailable(reason) from exc
        if op != "network" and (op != "tick" or previous is None or any(
            previous[key] != state[key] for key in ("phase", "state", "set_play", "kicking_team")
        )):
            self.match._record_gc_action(op, params, None, gc_state)
        if op in _RESTARTS or op in ("goal", "drop_ball") or state["state"] in ("initial", "finished"):
            self._pending_out = self._pending_ruling = None
        self._state = state
        if previous is not None and previous["set_play"] is not None and state["set_play"] is None:
            self.match._restart.law.finish_set_play(timed_out=op == "tick")
        self.engine.project(
            state, gc_state=gc_state, pending_out=self._pending_out is not None,
            restart_detail=physics_call.detail if physics_call is not None else "",
        )
        if (
            previous is not None and previous["state"] == "set" and state["state"] == "playing"
            and state["set_play"] == "kickoff"
        ):
            self.match._restart.designate_kicker()
        if op == "goal" and physics_call is not None and self.match.game:
            self.match.game.highlight(self.match.scene.data, self.engine, physics_call)
        if op == "goal" and physics_call is not None:
            self.match._ball_touches.end_contact()
        # Record penalties during a final review, but leave the players at
        # their recorded poses. The next half seats any remaining penalties.
        if not ends_half and not self._apply_placement(previous, state, op, physics_call):
            self._apply_penalties(previous_penalties, state)
        self._legal_actions = legal_actions
        self._publish()

    def _arena_state(self, state: dict[str, Any]) -> dict[str, Any]:
        """Keep Arena robot IDs in the console and league team numbers on the wire."""
        owner = state["kicking_team"]
        return dict(
            state,
            kicking_team=self._arena_teams[owner] if owner is not None else None,
            teams=[
                dict(team, id=self._arena_teams[team["id"]], players=[dict(p) for p in team["players"]])
                for team in state["teams"]
            ],
        )

    def _validate_state(self, state: dict[str, Any]) -> None:
        try:
            if (
                state["state"] not in _PHASES or type(state["stopped"]) is not bool
                or not isinstance(state["phase"], str)
                or state["kicking_team"] not in (None, 1, 2)
                or state["set_play"] not in (None, "kickoff", *_KINDS)
                or not math.isfinite(state["primary_seconds"])
                or {team["id"] for team in state["teams"]} != {1, 2}
                or len(state["teams"]) != 2
            ):
                raise ValueError("unsupported game state")
            players = set()
            for team in state["teams"]:
                if team["defends"] not in ("left", "right") or type(team["score"]) is not int:
                    raise ValueError("invalid team")
                for player in team["players"]:
                    jersey = (team["id"], player["number"])
                    if jersey in players or type(player["can_act"]) is not bool:
                        raise ValueError("invalid lineup")
                    if player["penalty"] is not None and not isinstance(player["penalty"], str):
                        raise ValueError("invalid penalty")
                    player["robot_id"] = self._robot_ids_by_player[jersey]
                    players.add(jersey)
            if players != self._robot_ids_by_player.keys():
                raise ValueError("incomplete lineup")
        except (KeyError, TypeError, ValueError) as exc:
            raise OfficialGCUnavailable(f"invalid official match snapshot: {exc}") from exc

    def _apply_placement(self, previous, state, op: str, call: RefereeCall | None) -> bool:
        wb = self.match
        new_half = previous is None or state["phase"] != previous["phase"]
        # A mercy decision ends the match without placing another ball.
        if state["state"] == "finished":
            return False
        kickoff = state["set_play"] == "kickoff" and state["state"] == "ready" and (
            previous is None or previous["state"] != "ready" or op == "goal"
        )
        if new_half or kickoff:
            # Keep the field and direction-of-play view in the same coordinate frame.
            orientations = {team["id"]: team["defends"] for team in state["teams"]}
            wb._referee.team_for_positive_x = 0 if orientations[1] == "left" else 1
            poses = self._ready_positions.default_poses(state, owner=state["kicking_team"])
            benched = {1: 0, 2: 0}
            for robot in self.engine.robots:
                if robot.robot_id in self.engine.penalties:
                    poses[robot.robot_id] = self._bench_pose(
                        robot.team_id, orientations[robot.team_id], benched[robot.team_id],
                    )
                    benched[robot.team_id] += 1
            wb.scene.reset(poses)
            for gateway in wb.gateways.values():
                gateway.reset_motion()
            position = (0.0, 0.0, wb._referee.field.ball_radius)
        elif op in _RESTARTS and state["set_play"] is not None:
            position = self._restart_position(state, call)
        else:
            return False
        wb._place_restart(position)
        self._automatic_calls.reset()
        return new_half or kickoff

    def _bench_pose(self, team: int, defends: str, index: int) -> WorldPose:
        wb = self.match
        side = 1 if team == 1 else -1
        own_x = -1 if defends == "left" else 1
        mark_x = own_x * (wb.field_length * 0.5 - wb.view_dimensions.penalty_dist)
        return WorldPose(mark_x, side * (wb.field_width * 0.5 + 0.9 + index * 0.85),
                         -side * math.pi / 2)

    def _apply_penalties(self, previous: dict[str, str], state: dict[str, Any]) -> None:
        wb = self.match
        penalized = sorted(self.engine.penalties.keys() - previous.keys())
        if not penalized:
            return
        orientations = {team["id"]: team["defends"] for team in state["teams"]}
        for robot_id in penalized:
            team = self._teams_by_robot[robot_id]
            obstacles = [
                (pose.x, pose.y) for other in wb.scene.plants if other != robot_id
                for pose in (wb.scene.robot_pose(other),)
            ]
            index = 0
            while True:
                pose = self._bench_pose(team, orientations[team], index)
                if all(math.hypot(pose.x - x, pose.y - y) >= 0.65 for x, y in obstacles):
                    self._move_robot(robot_id, pose)
                    break
                index += 1
        # Unpenalize restores the authority to move. The player returns
        # through the touch line using its own motion, as on the real pitch.

    def _move_robot(self, robot_id: str, pose: WorldPose) -> None:
        self.match.scene.plant(robot_id).referee_reset(pose)
        gateway = self.match.gateways.get(robot_id)
        if gateway is not None:
            gateway.reset_motion()

    def _restart_position(self, state: dict[str, Any], call: RefereeCall | None) -> tuple[float, float, float]:
        wb = self.match
        field = wb._referee.field
        kind = state["set_play"]
        chosen_kind = {"corner_kick": "corner"}.get(kind, kind)
        if call is not None and call.restart in (chosen_kind, kind) and call.restart_position is not None:
            if kind == "throw_in" or call.restart_team == state["kicking_team"] - 1:
                return call.restart_position
        x, y, _ = call.ball if call is not None else wb.scene.ball_position()
        clamped_x = max(-field.half_length, min(field.half_length, x))
        clamped_y = max(-field.half_width, min(field.half_width, y))
        sign_y = 1 if y >= 0 else -1
        team = next(team for team in state["teams"] if team["id"] == state["kicking_team"])
        defends_x = -1 if team["defends"] == "left" else 1
        if kind == "throw_in":
            return clamped_x, sign_y * field.half_width, field.ball_radius
        if kind in ("corner_kick", "goal_kick", "indirect_free_kick"):
            return wb._referee.restart_position(kind, team["id"] - 1, (x, y, field.ball_radius))
        if kind == "penalty_kick":
            mark = wb.view_dimensions.penalty_dist
            return -defends_x * (field.half_length - mark), 0.0, field.ball_radius
        return clamped_x, clamped_y, field.ball_radius

    def _publish(self) -> None:
        if self._state is None:
            return
        self._snapshot = {
            "state": dict(self._state, teams=[
                dict(team, players=[dict(p, can_act=self.engine.can_act(p["robot_id"])) for p in team["players"]])
                for team in self._state["teams"]
            ]),
            "actions": [
                action for action in self._legal_actions
                if action.get("op") in _COMMANDS
                and (self._pending_out is None or action["op"] not in _REVIEW_BLOCKED_COMMANDS)
            ] + [{"op": "set_automatic_calls", "enabled": not self._automatic_enabled}]
            + self._ready_positions.actions(self._state),
            "events": list(self._events),
            "automatic_calls": self._automatic_enabled,
            "pending_out": None if self._pending_out is None else self._pending_out.to_payload(),
            "ready_positions": self._ready_positions.status(self._state),
        }

    def _fail(self, reason: str) -> None:
        if self._error is None:
            self._error = reason
            self.engine._fail_closed(OfficialGCUnavailable(reason))

    def close(self) -> None:
        self._fail("official GameController stopped")
        while True:
            try:
                completion, _, _ = self._requests.get_nowait()
            except Empty:
                break
            if completion.set_running_or_notify_cancel():
                completion.set_exception(OfficialGCUnavailable(self._error))
        if not self._transport_closed:
            self._transport_closed = True
            self._transport.close()
