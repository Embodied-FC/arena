"""Physics auto-referee: goals, out-of-bounds and set-play direction.

The referee machine stays authoritative; this module is a *simulator-side*
assistant that watches the ball (and, optionally, who touched it last) and emits
the same ``AdminCommand`` language a GameController adapter or a human referee
would.  Geometry only -- no rendering, no robot logic -- so it is unit testable
without a scene.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from ..contracts.rules import AdminCommand, AdminVerb

SET_PLAYS = frozenset({"throw_in", "corner", "goal_kick", "kickoff"})


@dataclass(frozen=True, slots=True)
class FieldSpec:
    """Playing surface used by the referee (default: RoboCup 5v5 field)."""

    length: float = 22.0
    width: float = 14.0
    goal_width: float = 2.6
    goal_height: float = 1.0
    ball_radius: float = 0.11
    goal_area_length: float | None = None
    goal_area_width: float | None = None

    def __post_init__(self) -> None:
        if self.length <= 0.0 or self.width <= 0.0:
            raise ValueError("FieldSpec length and width must be positive")
        if not 0.0 < self.goal_width <= self.width:
            raise ValueError("FieldSpec goal_width must fit inside the field width")

    @property
    def half_length(self) -> float:
        return self.length * 0.5

    @property
    def half_width(self) -> float:
        return self.width * 0.5

    @property
    def goal_half_width(self) -> float:
        return self.goal_width * 0.5

    @classmethod
    def from_dimensions(cls, dimensions: Any, *, ball_radius: float = 0.11) -> "FieldSpec":
        return cls(
            length=float(dimensions.length),
            width=float(dimensions.width),
            goal_width=float(dimensions.goal_width),
            goal_height=float(dimensions.goal_height),
            ball_radius=ball_radius,
            goal_area_length=getattr(dimensions, "goal_area_length", None),
            goal_area_width=getattr(dimensions, "goal_area_width", None),
        )


@dataclass(frozen=True, slots=True)
class RefereeCall:
    """What the physics referee decided this tick."""

    kind: str  # "goal" | "out"
    sim_time: float
    ball: tuple[float, float, float]
    team: int | None = None
    detail: str = ""
    restart: str | None = None
    restart_team: int | None = None
    restart_position: tuple[float, float, float] | None = None

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "kind": self.kind,
            "team": self.team,
            "detail": self.detail,
            "sim_time_s": float(self.sim_time),
            "ball": [round(float(value), 3) for value in self.ball],
        }
        if self.restart is not None:
            payload["restart"] = self.restart
            payload["restart_team"] = self.restart_team
        if self.restart_position is not None:
            payload["restart_position"] = list(self.restart_position)
        return payload

    def commands(self) -> tuple[AdminCommand, ...]:
        """Admin commands that realise the call on a :class:`MatchEngine`."""

        commands: list[AdminCommand] = []
        if self.kind == "goal" and self.team is not None:
            commands.append(
                AdminCommand(
                    AdminVerb.REFEREE,
                    {"action": "score", "team": int(self.team)},
                    issuer="auto_referee",
                )
            )
        # Advance the generation before publishing the set play notice.
        commands.append(
            AdminCommand(AdminVerb.REFEREE, {"action": "restart"}, issuer="auto_referee")
        )
        if self.restart is not None:
            params: dict[str, Any] = {"action": "set_play", "play": self.restart}
            if self.restart_team is not None:
                params["team"] = int(self.restart_team)
            if self.detail:
                params["detail"] = self.detail
            commands.append(AdminCommand(AdminVerb.REFEREE, params, issuer="auto_referee"))
        return tuple(commands)


class AutoReferee:
    """Goal / out-of-bounds detection with latch and set-play direction.

    ``team_for_positive_x`` is the score index of the team attacking the ``+x``
    goal.  ``team_of`` resolves a robot id to its score index so the referee can
    turn "who touched it last" into throw-in / corner / goal-kick direction.
    """

    def __init__(
        self,
        field: FieldSpec | None = None,
        *,
        team_for_positive_x: int = 0,
        margin_m: float = 0.02,
        goal_mouth_margin_m: float | None = None,
        team_of: Callable[[str], int] | None = None,
    ) -> None:
        self.field = field or FieldSpec()
        self.team_for_positive_x = int(team_for_positive_x)
        self.margin = float(margin_m)
        self.goal_mouth_margin = (
            self.field.ball_radius if goal_mouth_margin_m is None else float(goal_mouth_margin_m)
        )
        self._team_of = team_of
        self._outside = False
        self._last_call: RefereeCall | None = None

    def reset(self) -> None:
        self._outside = False
        self._last_call = None

    @property
    def last_call(self) -> RefereeCall | None:
        return self._last_call

    # -- main entry ------------------------------------------------------
    def update(
        self,
        ball: tuple[float, float, float],
        sim_time: float,
        *,
        last_touch: tuple[str, float] | None = None,
        phase=None,
    ) -> RefereeCall | None:
        x, y, z = (float(value) for value in ball)
        field = self.field
        clearance = field.ball_radius + self.margin
        if phase is not None and getattr(phase, "value", str(phase)) != "play":
            # No judging outside PLAY; keep the latch clear so the first
            # crossing after the whistle is reported.
            self._outside = False
            return None
        inside = (
            abs(x) <= field.half_length + clearance
            and abs(y) <= field.half_width + clearance
        )
        if inside:
            self._outside = False
            return None
        if self._outside:
            return None

        call: RefereeCall | None = None
        if abs(y) > field.half_width + clearance:
            call = self._out_call(
                "touch_line", (x, y, z), sim_time, last_touch, side=1 if y > 0 else -1
            )
        elif abs(x) > field.half_length + clearance:
            if abs(y) + self.goal_mouth_margin <= field.goal_half_width and z + field.ball_radius <= field.goal_height:
                scoring_team = self.team_for_positive_x if x > 0 else 1 - self.team_for_positive_x
                call = RefereeCall(
                    kind="goal",
                    sim_time=float(sim_time),
                    ball=(x, y, z),
                    team=int(scoring_team),
                    detail="goal_line",
                    restart="kickoff",
                    # The conceding team kicks off.
                    restart_team=1 - int(scoring_team),
                    restart_position=self._kickoff_position(),
                )
            else:
                call = self._out_call(
                    "goal_line_wide",
                    (x, y, z),
                    sim_time,
                    last_touch,
                    side=1 if x > 0 else -1,
                    at_goal_line=True,
                )
        if call is not None:
            self._outside = True
            self._last_call = call
        return call

    # -- helpers ---------------------------------------------------------
    def _out_call(
        self,
        detail: str,
        ball: tuple[float, float, float],
        sim_time: float,
        last_touch: tuple[str, float] | None,
        *,
        side: int,
        at_goal_line: bool = False,
    ) -> RefereeCall:
        toucher_team = self._team_of_touch(last_touch)
        restart, restart_team, position = self._set_play_for_out(
            side=side, at_goal_line=at_goal_line, ball=ball, toucher_team=toucher_team
        )
        return RefereeCall(
            kind="out",
            sim_time=float(sim_time),
            ball=ball,
            detail=detail,
            restart=restart,
            restart_team=restart_team,
            restart_position=position,
        )

    def _set_play_for_out(
        self,
        *,
        side: int,
        at_goal_line: bool,
        ball: tuple[float, float, float],
        toucher_team: int | None,
    ) -> tuple[str | None, int | None, tuple[float, float, float] | None]:
        field = self.field
        x, y, _z = ball
        if not at_goal_line:
            # Touchline: the other team throws in.
            team = None if toucher_team is None else 1 - toucher_team
            position = (
                max(-field.half_length, min(field.half_length, x)),
                side * field.half_width,
                field.ball_radius,
            )
            return "throw_in", team, position

        attacking = self.team_for_positive_x if side > 0 else 1 - self.team_for_positive_x
        defending = 1 - attacking
        if toucher_team == defending:
            # Defender put it out over their own goal line -> corner for attackers.
            position = (
                side * field.half_length,
                (1 if y >= 0 else -1) * field.half_width,
                field.ball_radius,
            )
            return "corner", attacking, position
        depth = field.goal_area_length if field.goal_area_length is not None else field.length * 0.12
        width = field.goal_area_width if field.goal_area_width is not None else field.width * 0.45
        position = (
            side * (field.half_length - depth),
            (1 if y >= 0 else -1) * width * 0.5,
            field.ball_radius,
        )
        return "goal_kick", defending, position

    def _team_of_touch(self, last_touch: tuple[str, float] | None) -> int | None:
        if last_touch is None or self._team_of is None:
            return None
        robot_id = last_touch[0]
        try:
            return int(self._team_of(robot_id))
        except (KeyError, ValueError):
            return None

    def _kickoff_position(self) -> tuple[float, float, float]:
        return (0.0, 0.0, self.field.ball_radius)
