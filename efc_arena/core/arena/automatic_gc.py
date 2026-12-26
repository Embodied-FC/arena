"""Translate Arena's automatic whistles into official GameController actions."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from .gc_client import ControllerProcess, GameControllerRejected, GameControllerUnavailable

RESTART_KINDS = {
    "throw_in": "throw_in",
    "kick_in": "throw_in",
    "goal_kick": "goal_kick",
    "corner": "corner_kick",
    "corner_kick": "corner_kick",
    "direct_free_kick": "direct_free_kick",
    "free_kick": "direct_free_kick",
    "indirect_free_kick": "indirect_free_kick",
    "penalty_kick": "penalty_kick",
    "drop_ball": "drop_ball",
}

PENALTY_CALLS = {
    "illegal_positioning": "illegal_position",
    "illegal_position": "illegal_position",
    "motion_in_set": "motion_in_set",
    "motion_in_stop": "motion_in_stop",
    "local_game_stuck": "local_game_stuck",
    "incapable_robot": "incapable_robot",
    "manual": "request_for_pick_up",
    "penalized": "request_for_pick_up",
    "picked_up": "request_for_pick_up",
    "request_for_pick_up": "request_for_pick_up",
    "ball_holding": "ball_holding",
    "leaving_the_field": "leaving_the_field",
    "playing_with_arms_hands": "playing_with_arms_hands",
    "pushing": "pushing",
    "caution": "caution",
    "send_off": "send_off",
    "sent_off": "send_off",
}

PENALTY_LABELS = {"illegal_positioning": "illegal_position", "picked_up": "manual"}


class AutomaticGC:
    """Schedule legal actions; keep only the GC's most recent reply."""

    def __init__(
        self, *, binary: Path | None, teams: list[dict], kickoff_team: int, duration_s: float,
        halves: int = 1,
        command: Sequence[str] | None = None,
    ) -> None:
        self.transport = ControllerProcess(binary, command=command)
        self._teams = teams
        self._kickoff_team = kickoff_team
        self._halves = halves
        self.state: dict[str, Any] = {}
        self.on_action: Callable[[str, dict[str, Any], str | None], None] | None = None
        self.duration_s = duration_s
        try:
            self.reset(duration_s)
        except BaseException:
            self.close()
            raise

    def request(self, op: str, **params: Any) -> None:
        before = self.state
        try:
            reply = self.transport.request(op, include_actions=False, **params)
        except (GameControllerRejected, GameControllerUnavailable) as exc:
            if self.on_action is not None:
                self.on_action(op, params, str(exc))
            raise
        self.state = reply["state"]
        if self.on_action is not None and (
            op != "tick" or any(self.state[key] != before[key] for key in ("phase", "state", "set_play", "kicking_team"))
        ):
            self.on_action(op, params, None)

    def configure_network(
        self, *, targets: Iterable[str], team_interfaces: Mapping[int, str] | None = None,
    ) -> None:
        reply = self.transport.configure_network(
            targets=targets, team_interfaces=team_interfaces, include_actions=False,
        )
        self.state = reply["state"]

    def reset(self, duration_s: float) -> None:
        self.request(
            "setup", teams=self._teams, kickoff_team=self._kickoff_team,
            half_seconds=duration_s, auto_finish=True, single_half=self._halves == 1,
        )
        self.duration_s = duration_s

    def prepare(self, duration_s: float) -> None:
        # Drills can choose a new duration between reset and the opening whistle.
        if self.state["state"] == "initial" and duration_s != self.duration_s:
            self.reset(duration_s)

    def set(self) -> None:
        if self.state["state"] in ("initial", "timeout"):
            self.request("ready")
        if self.state["state"] != "set":
            self.request("set")

    def play(self, *, preserve_set_play: bool) -> None:
        if self.state["state"] == "ready" and preserve_set_play:
            # Goal and complex restart; the caller has placed the participants.
            self.set()
        if self.state["state"] == "set":
            self.request("play")
        elif not (
            self.state["state"] == "playing" and self.state["stopped"]
            and self.state["set_play"] not in (None, "kickoff")
        ):
            raise GameControllerRejected("play_requires_set")
        if self.state["stopped"]:
            self.request("resume")
        if not preserve_set_play:
            self.clear_set_play()

    def restart(self) -> None:
        if self.state["state"] == "playing":
            if self.state["set_play"] == "kickoff" and self.state["kicking_team"] is not None:
                # Restart the existing award. A referee timeout preserves
                # the kicking side during a kickoff; GlobalGameStuck drops it.
                self.request("referee_timeout")
            else:
                self.request("drop_ball")
        self.set()

    def award(self, kind: str, team: int | None) -> None:
        if kind == "kickoff":
            if self.state["set_play"] != "kickoff" or (
                team is not None and self.state["kicking_team"] != team
            ):
                raise GameControllerRejected("kickoff_must_be_awarded_by_game_controller")
            return
        if kind == "none":
            self.clear_set_play()
            return
        if kind == "drop_ball" or (kind == "throw_in" and team is None):
            # Without a last touch there is no justified team award.
            self.request("drop_ball")
            self.set()
            return
        if team is None:
            raise GameControllerRejected("missing_restart_team")
        if self.state["set_play"] is not None and self.state["kicking_team"] == team:
            # A new out can occur during a restart for the same team. The GC
            # requires the previous restart to be finished before awarding it.
            self.clear_set_play()
        self.request("restart", team=team, kind=kind)

    def clear_set_play(self) -> None:
        if self.state["set_play"] is not None:
            self.request("finish_set_play")

    def set_paused(self, paused: bool) -> None:
        if self.state["stopped"] != paused:
            self.request("pause" if paused else "resume")

    def close(self) -> None:
        self.transport.close()
