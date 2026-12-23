"""Official rule authority and the match-thread adapter for Arena simulation."""

from __future__ import annotations

import json
import logging
import math
import os
import select
import subprocess
import time
from collections import deque
from concurrent.futures import Future, TimeoutError
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from queue import Empty, Full, Queue
from typing import TYPE_CHECKING, Any

from robocup_core.arena import ArenaConfig, MatchEngine, SeatSpec
from robocup_core.contracts import MatchPhase, SessionMode, WorldPose

from .ready_positions import ReadyPositions, ReadyPositionsRejected
from .restart_law import RestartLaw

if TYPE_CHECKING:
    from robocup_core.arena.referee import RefereeCall

    from .app import Workbench

DEFAULT_GC_BINARY = Path(__file__).resolve().parents[1] / "gc" / "target" / "release" / "arena-gc"
_PHASES = {
    "initial": MatchPhase.INITIAL,
    "ready": MatchPhase.READY,
    "set": MatchPhase.SET,
    "playing": MatchPhase.PLAY,
    "finished": MatchPhase.FINISHED,
    "timeout": MatchPhase.SET,
}
_RESTARTS = {"out", "free_kick", "restart"}
_READY_POSITION_COMMANDS = {"set_ready_positions", "apply_ready_positions"}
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
    "goal": (("team",), ()),
    "penalize": (("team", "player"), ("call", "kind")),
    "unpenalize": (("team", "player"), ("force",)),
    **{op: (("team", "kind"), ()) for op in _RESTARTS},
    "set_automatic_calls": (("enabled",), ()),
    "set_ready_positions": (("team", "positions"), ()),
    "apply_ready_positions": (("team",), ()),
}


class OfficialGCUnavailable(RuntimeError):
    """The official controller cannot continue; gameplay must stop."""


class OfficialGCRejected(ValueError):
    """The requested transition is invalid; the controller is still available."""


class _ControllerProcess:
    """One request at a time, with deadlines and no state writes on the HTTP thread."""

    def __init__(self, binary: Path) -> None:
        try:
            self.process = subprocess.Popen(
                [str(binary.expanduser().resolve())],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                bufsize=0,
            )
        except OSError as exc:
            raise OfficialGCUnavailable(
                f"cannot start official GameController at {binary}: {exc}; "
                "build with cargo build --release --locked --manifest-path gc/Cargo.toml"
            ) from exc
        self._id = 0

    def request(self, op: str, **params: Any) -> dict[str, Any]:
        self._id += 1
        assert self.process.stdin is not None and self.process.stdout is not None
        raw = json.dumps({"id": self._id, "op": op, **params}, allow_nan=False).encode() + b"\n"
        deadline = time.monotonic() + 2.0
        reply = bytearray()
        try:
            self.process.stdin.write(raw)
            while not reply.endswith(b"\n"):
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([self.process.stdout], [], [], remaining)[0]:
                    raise OfficialGCUnavailable(f"official GameController timed out during {op}")
                chunk = os.read(self.process.stdout.fileno(), 65_536)
                if not chunk or len(reply) + len(chunk) > 1_048_576:
                    raise OfficialGCUnavailable(f"official GameController response interrupted during {op}")
                reply.extend(chunk)
            result = json.loads(reply)
        except (OSError, ValueError) as exc:
            raise OfficialGCUnavailable(f"official GameController transport failed during {op}: {exc}") from exc
        if (
            not isinstance(result, dict) or result.get("id") != self._id
            or type(result.get("ok")) is not bool
            or not isinstance(result.get("state"), dict)
            or not isinstance(result.get("actions"), list)
        ):
            raise OfficialGCUnavailable(f"invalid official GameController response during {op}")
        if not result["ok"]:
            raise OfficialGCRejected(str(result.get("error", f"{op} rejected by GameController")))
        return result

    def close(self) -> None:
        if self.process.stdin is not None:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        finally:
            if self.process.stdout is not None:
                self.process.stdout.close()


class OfficialMatchMirror(MatchEngine):
    """Expose one official snapshot to Pilot gates, recording and spectator APIs."""

    def __init__(self, seats: tuple[SeatSpec, ...], half_duration_s: float) -> None:
        super().__init__(seats, config=ArenaConfig(
            session_mode=SessionMode.OFFICIAL_MATCH,
            half_duration_s=half_duration_s,
            referee_issuers=frozenset(),
        ))
        self._allowed: set[str] = set()
        self._epoch: tuple | None = None
        self.half = 1
        self.blue_defends = "left"

    def tick(self, dt: float) -> None:
        # The runner's local clock must never advance a second rule machine.
        pass

    def can_act(self, seat: str) -> bool:
        return not self.paused and seat in self._allowed

    def project(
        self,
        state: dict[str, Any],
        *,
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
        if state["phase"].startswith(("first_", "second_")):
            self.half = 2 if state["phase"].startswith("second_") else 1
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
        self.penalties = {p["seat"]: p["penalty"] for p in players if p["penalty"] is not None}
        self._allowed = {p["seat"] for p in players if p["can_act"] and p["penalty"] is None}
        if self.phase is MatchPhase.INITIAL:
            self.referee_notices = ()
        else:
            if self.set_play not in ("none", "kickoff") and old_set_play != (self.set_play, self.set_play_team):
                self._notice(self.set_play, team=self.set_play_team, detail=restart_detail)
            for seat, code in self.penalties.items():
                if old_penalties.get(seat) != code:
                    self._notice("penalize", team=self.team_index(seat), seat=seat, detail=code)
            for seat in old_penalties.keys() - self.penalties.keys():
                self._notice("unpenalize", team=self.team_index(seat), seat=seat)

    def fail_closed(self) -> None:
        self.paused = True
        self.generation += 1
        self.last_event = "official_game_controller_unavailable"


class OfficialGameControllerBridge:
    """Translate physics geometry into GC calls and apply confirmed physical restarts."""

    def __init__(
        self,
        workbench: Workbench,
        engine: OfficialMatchMirror,
        binary: Path = DEFAULT_GC_BINARY,
    ) -> None:
        from .automatic_calls import AutomaticCalls

        self.workbench = workbench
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
        self._ready_positions = ReadyPositions(workbench)
        self._restart_law = RestartLaw()
        self._restart_touch: str | None = None
        self._last_ball_touch: tuple[str, float] | None = None
        self._pending_out: RefereeCall | None = None
        self._seats = {
            (seat.team_id, workbench.player_numbers[seat.seat]): seat.seat for seat in workbench.seats
        }
        self._teams_by_seat = dict(workbench.config.teams)
        self._transport = _ControllerProcess(binary)
        try:
            self._apply("setup", teams=[
                {"id": team, "name": name, "players": [n for t, n in self._seats if t == team]}
                for team, name in ((1, "Blue"), (2, "Red"))
            ], kickoff_team=workbench.config.opening_team, half_seconds=workbench.config.duration_s,
                auto_finish=True)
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
        if player is not None and (team, player) not in self._seats:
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
                try:
                    if self._error is not None:
                        raise OfficialGCUnavailable(self._error)
                    if command == "resume" and self._pending_out is not None:
                        raise OfficialGCRejected("award a restart before resuming")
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
                    completion.set_result(self.status())
                except (OfficialGCUnavailable, OfficialGCRejected) as exc:
                    completion.set_exception(exc)
                except Exception:
                    logging.exception("official referee action failed while updating Arena")
                    reason = "failed to apply an official referee decision in Arena"
                    self._fail(reason)
                    completion.set_exception(OfficialGCUnavailable(reason))

    def tick(self, dt_s: float) -> None:
        """Advance official clocks after the just-completed physics interval."""
        if self._error is None:
            try:
                self._apply("tick", seconds=dt_s)
            except OfficialGCRejected as exc:
                self._fail(f"official GameController rejected its simulation clock: {exc}")
            except OfficialGCUnavailable:
                pass

    def observe_ball(self) -> None:
        """Record solved contacts and in-play evidence from this MuJoCo substep."""
        if self.engine.phase is not MatchPhase.PLAY or self.engine.paused:
            return
        wb = self.workbench
        touching = wb._touch.touching()
        eligible = {
            seat: self._teams_by_seat[seat] for seat in touching
            if seat not in self.engine.penalties
        }
        attributed_team_count = len(set(eligible.values()))
        if touching:
            # Ball-out direction cannot use arbitrary contact ordering
            # when opposing robots or an ineligible robot touched together.
            self._last_ball_touch = (
                (next(iter(eligible)), wb.scene.sim_time)
                if len(eligible) == len(touching) and attributed_team_count == 1 else None
            )
        if self._restart_law.active:
            count = None
            if eligible and self._restart_law.kind in ("kickoff", "throw_in", "kick_in"):
                half_x, half_y = wb.field_length / 2, wb.field_width / 2
                count = sum(
                    abs(x) <= half_x and abs(y) <= half_y
                    for seat, plant in wb.scene.plants.items()
                    if self._teams_by_seat[seat] == self._restart_law.team and seat not in self.engine.penalties
                    for x, y in (wb.scene.data.xpos[plant.binding.root_body_id, :2],)
                )
            released = self._restart_law.observe(
                eligible, wb.scene.ball_position(), on_field_count=count,
                uncertain_contact=(
                    len(eligible) != len(touching) or (
                        self._restart_law.kind != "kickoff"
                        and any(wb.gateways[seat].active_skill == "get_up" for seat in eligible)
                    )
                ),
            )
            if released is not None:
                self._restart_touch = released
        elif self._state is not None and self._state["set_play"] is not None and (
            len(eligible) == len(touching) and attributed_team_count == 1
        ):
            seat = next(iter(eligible))
            if eligible[seat] == self._state["kicking_team"]:
                self._restart_touch = seat

    def last_touch(self) -> tuple[str, float] | None:
        """Report a confirmed restart touch to the official controller once per frame."""
        seat, self._restart_touch = self._restart_touch, None
        if (
            self._error is not None or self._state is None or self.engine.paused
            or self._state["set_play"] is None or self._state["kicking_team"] is None
            or seat is None
        ):
            return self._last_ball_touch
        try:
            self._apply("ball_touched", team=self._teams_by_seat[seat],
                        player=self.workbench.player_numbers[seat])
        except (OfficialGCRejected, OfficialGCUnavailable):
            # The official state guards the contact; a rejected contact has no local effect.
            pass
        return self._last_ball_touch

    def observe_call(self, call: RefereeCall) -> bool:
        if self._error is not None:
            return False
        if call.kind == "out" and self._last_ball_touch is None:
            call = replace(call, restart_team=None)
        if call.kind == "goal" and call.team is not None:
            decision = self._restart_law.goal(call.team + 1)
            if decision.allowed:
                try:
                    self._apply("goal", team=call.team + 1, physics_call=call)
                    self._record_physics(call)
                    return True
                except (OfficialGCRejected, OfficialGCUnavailable):
                    self._hold_for_review(call, "goal not awarded by official GameController")
                return False
            if decision.restart is None or decision.restart_team is None:
                self._hold_for_review(call, decision.reason)
                return False
            call = replace(
                call, kind="out", team=None, detail=decision.reason,
                restart=decision.restart, restart_team=decision.restart_team - 1, restart_position=None,
            )
        if call.kind == "out" and call.restart_team is not None:
            try:
                self._apply("out", team=call.restart_team + 1, kind={
                    "corner": "corner_kick",
                }.get(call.restart, call.restart), physics_call=call)
                self._record_physics(call)
                return True
            except (OfficialGCRejected, OfficialGCUnavailable):
                pass
        self._hold_for_review(
            call, "last touch unknown" if call.restart_team is None else "restart requires referee confirmation",
        )
        return False

    def observe_robot_contacts(self) -> None:
        if (
            self._automatic_enabled and self._error is None and not self.engine.paused
            and self.engine.phase in (MatchPhase.PLAY, MatchPhase.SET)
        ):
            self._automatic_calls.note_robot_contacts(self.workbench.scene)

    def observe_automatic_calls(self) -> None:
        if self._error is not None:
            return
        for call in self._automatic_calls.observe(self.workbench, enabled=self._automatic_enabled):
            event = call.to_event()
            if not call.review_only:
                try:
                    self._apply("penalize", team=self._teams_by_seat[call.seat],
                                player=self.workbench.player_numbers[call.seat], call=call.reason)
                except OfficialGCRejected as exc:
                    event = {**event, "kind": "automatic_review", "status": str(exc)}
                except OfficialGCUnavailable:
                    return
            self._record(event)

    def _record_physics(self, call: RefereeCall) -> None:
        self.workbench.referee_calls.append(call)
        self._record({**call.to_payload(), "source": "official_gc"})

    def _record(self, event: dict[str, Any]) -> None:
        self._event_id += 1
        event["id"] = self._event_id
        event.setdefault("sim_time_s", self.workbench.scene.sim_time)
        self._events.append(event)
        self.workbench.match_events.append(event)
        self._publish()

    def _hold_for_review(self, call: RefereeCall, reason: str) -> None:
        if self._error is not None or self._state is None:
            return
        self._pending_out = call
        self.engine.project(self._state, pending_out=True)
        self._record({
            **call.to_payload(), "kind": "physics_review", "source": "auto_referee", "reason": reason,
        })
        if not self._state["stopped"]:
            try:
                self._apply("pause")
            except (OfficialGCRejected, OfficialGCUnavailable):
                pass

    def _apply(self, op: str, *, physics_call: RefereeCall | None = None, **params: Any) -> None:
        previous = self._state
        previous_penalties = self.engine.penalties
        try:
            reply = self._transport.request(op, **params)
            state = reply["state"]
            self._validate_state(state)
        except OfficialGCUnavailable as exc:
            self._fail(str(exc))
            raise
        if op in _RESTARTS or op == "goal" or state["state"] in ("initial", "finished"):
            self._pending_out = None
        self._state = state
        if previous is not None and previous["set_play"] is not None and state["set_play"] is None:
            self._restart_law.finish_set_play(timed_out=op == "tick")
        self.engine.project(
            state, pending_out=self._pending_out is not None,
            restart_detail=physics_call.detail if physics_call is not None else "",
        )
        if (
            previous is not None and previous["state"] == "set" and state["state"] == "playing"
            and state["set_play"] == "kickoff"
        ):
            self._designate_kicker(state)
        if op == "goal" and physics_call is not None and self.workbench.game:
            self.workbench.game.highlight(self.workbench.scene.data, self.engine, physics_call)
        reset_formation = self._apply_placement(previous, state, op, physics_call)
        if not reset_formation:
            self._apply_penalties(previous_penalties, state)
        self._legal_actions = reply["actions"]
        self._publish()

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
                    player["seat"] = self._seats[jersey]
                    players.add(jersey)
            if players != self._seats.keys():
                raise ValueError("incomplete lineup")
        except (KeyError, TypeError, ValueError) as exc:
            raise OfficialGCUnavailable(f"invalid official match snapshot: {exc}") from exc

    def _designate_kicker(self, state: dict[str, Any]) -> None:
        wb = self.workbench
        circle = wb.view_dimensions.circle_radius
        owner = state["kicking_team"]
        team_faces = {team["id"]: 1 if team["defends"] == "left" else -1 for team in state["teams"]}
        candidates: list[str] = []
        invalid = False
        for seat, team in self._teams_by_seat.items():
            if seat in self.engine.penalties:
                continue
            pose = wb.scene.robot_pose(seat)
            inside = math.hypot(pose.x, pose.y) < circle
            across = team_faces[team] * pose.x > 0.02
            if team == owner and across and inside:
                candidates.append(seat)
            elif across:
                invalid = True
        self._restart_law.set_kickoff_designation(
            candidates[0] if len(candidates) == 1 else None, uncertain=invalid or len(candidates) > 1,
        )

    def _apply_placement(self, previous, state, op: str, call: RefereeCall | None) -> bool:
        wb = self.workbench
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
            for seat in wb.seats:
                if seat.seat in self.engine.penalties:
                    poses[seat.seat] = self._bench_pose(
                        seat.team_id, orientations[seat.team_id], benched[seat.team_id],
                    )
                    benched[seat.team_id] += 1
            wb.scene.reset(poses)
            for gateway in wb.gateways.values():
                gateway.reset_motion()
            position = (0.0, 0.0, wb._referee.field.ball_radius)
        elif op in _RESTARTS and state["set_play"] is not None:
            position = self._restart_position(state, call)
        else:
            return False
        wb.scene.place_ball(position)
        wb._touch.reset()
        wb._referee.reset()
        self._last_ball_touch = None
        self._restart_touch = None
        self._restart_law.reset(
            state["set_play"], state["kicking_team"], origin=position,
            circle_radius=wb.view_dimensions.circle_radius, ball_radius=wb._referee.field.ball_radius,
            field_half_length=wb.field_length / 2, field_half_width=wb.field_width / 2,
        )
        self._automatic_calls.reset()
        return new_half or kickoff

    def _bench_pose(self, team: int, defends: str, index: int) -> WorldPose:
        wb = self.workbench
        side = 1 if team == 1 else -1
        own_x = -1 if defends == "left" else 1
        mark_x = own_x * (wb.field_length * 0.5 - wb.view_dimensions.penalty_dist)
        return WorldPose(mark_x, side * (wb.field_width * 0.5 + 0.9 + index * 0.85),
                         -side * math.pi / 2)

    def _apply_penalties(self, previous: dict[str, str], state: dict[str, Any]) -> None:
        wb = self.workbench
        removed = sorted(self.engine.penalties.keys() - previous.keys())
        if not removed:
            return
        orientations = {team["id"]: team["defends"] for team in state["teams"]}
        for seat in removed:
            team = self._teams_by_seat[seat]
            obstacles = [
                (pose.x, pose.y) for other in wb.scene.plants if other != seat
                for pose in (wb.scene.robot_pose(other),)
            ]
            index = 0
            while True:
                pose = self._bench_pose(team, orientations[team], index)
                if all(math.hypot(pose.x - x, pose.y - y) >= 0.65 for x, y in obstacles):
                    self._move_player(seat, pose)
                    break
                index += 1
        # Unpenalize restores the authority to move. The player returns
        # through the touch line using its own motion, as on the real pitch.

    def _move_player(self, seat: str, pose: WorldPose) -> None:
        self.workbench.scene.plant(seat).referee_reset(pose)
        self.workbench.gateways[seat].reset_motion()

    def _restart_position(self, state: dict[str, Any], call: RefereeCall | None) -> tuple[float, float, float]:
        wb = self.workbench
        field = wb._referee.field
        kind = state["set_play"]
        chosen_kind = {"corner_kick": "corner"}.get(kind, kind)
        if call is not None and call.restart == chosen_kind and call.restart_position is not None:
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
        if kind == "corner_kick":
            return -defends_x * field.half_length, sign_y * field.half_width, field.ball_radius
        if kind == "goal_kick":
            depth = field.goal_area_length or field.length * 0.12
            width = field.goal_area_width or field.width * 0.45
            return defends_x * (field.half_length - depth), sign_y * width * 0.5, field.ball_radius
        if kind == "penalty_kick":
            mark = wb.view_dimensions.penalty_dist
            return -defends_x * (field.half_length - mark), 0.0, field.ball_radius
        return clamped_x, clamped_y, field.ball_radius

    def _publish(self) -> None:
        if self._state is None:
            return
        self._snapshot = {
            "state": self._state,
            "actions": [
                action for action in self._legal_actions
                if action.get("op") in _COMMANDS and (self._pending_out is None or action["op"] != "resume")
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
            self.engine.fail_closed()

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
