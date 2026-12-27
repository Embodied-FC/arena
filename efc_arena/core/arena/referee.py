"""Physics auto-referee: goals, out-of-bounds and set-play direction.

The referee machine stays authoritative; this module is a *simulator-side*
assistant that watches the ball (and, optionally, who touched it last) and emits
the same ``AdminCommand`` language a GameController adapter or a human referee
would.  Geometry only -- no rendering, no robot logic -- so it is unit testable
without a scene.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Callable

from ..contracts.rules import AdminCommand, AdminVerb

SET_PLAYS = frozenset({"throw_in", "corner", "goal_kick", "kickoff"})
# Upper bound for grouping brief gaps within one touch, in simulation time.
TOUCH_GAP_S = 0.12

BallSample = tuple[tuple[float, float, float], float]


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
    penalty_area_length: float | None = None
    penalty_area_width: float | None = None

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
            penalty_area_length=getattr(dimensions, "penalty_area_length", None),
            penalty_area_width=getattr(dimensions, "penalty_area_width", None),
        )


@dataclass(frozen=True, slots=True)
class RefereeCall:
    """What the physics referee decided this tick."""

    kind: str  # "goal" | "out" | "foul"
    sim_time: float
    ball: tuple[float, float, float]
    team: int | None = None
    detail: str = ""
    restart: str | None = None
    restart_team: int | None = None
    restart_position: tuple[float, float, float] | None = None
    contact: tuple[str, float] | None = None
    samples: tuple[BallSample, BallSample] | None = None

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
        if self.contact is not None:
            payload["last_touch"] = {"robot_id": self.contact[0], "sim_time_s": self.contact[1]}
        if self.samples is not None:
            payload["physics_samples"] = [
                {"ball": list(position), "sim_time_s": time_s} for position, time_s in self.samples
            ]
        return payload

    def commands(self) -> tuple[AdminCommand, ...]:
        """Admin commands that realise the call on a :class:`MatchEngine`."""

        if self.kind == "goal" and self.team is not None:
            return (
                AdminCommand(
                    AdminVerb.REFEREE,
                    {"action": "score", "team": int(self.team)},
                    issuer="auto_referee",
                ),
            )
        if self.restart is not None:
            params: dict[str, Any] = {"action": "set_play", "play": self.restart}
            if self.restart_team is not None:
                params["team"] = int(self.restart_team)
            if self.detail:
                params["detail"] = self.detail
            return (AdminCommand(AdminVerb.REFEREE, params, issuer="auto_referee"),)
        return (AdminCommand(AdminVerb.REFEREE, {"action": "restart"}, issuer="auto_referee"),)

    def neutral_restart(self, ball_radius: float, reason: str) -> "RefereeCall":
        return replace(self, kind="out", team=None, detail=reason, restart="drop_ball", restart_team=None,
                       restart_position=(0.0, 0.0, ball_radius))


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
        self._last_ball: tuple[float, float, float] | None = None
        self._last_time: float | None = None

    def reset(self) -> None:
        self._outside = False
        self._last_call = None
        self._last_ball = None
        self._last_time = None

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
        previous: BallSample | None = None,
    ) -> RefereeCall | None:
        x, y, z = (float(value) for value in ball)
        field = self.field
        clearance = field.ball_radius + self.margin
        limits = (field.half_length + clearance, field.half_width + clearance)
        if phase is not None and getattr(phase, "value", str(phase)) != "play":
            # No judging outside PLAY; keep the latch clear so the first
            # crossing after the whistle is reported.
            self._outside = False
            self._last_ball = self._last_time = None
            return None
        old_ball, old_time = previous if previous is not None else (self._last_ball, self._last_time)
        self._last_ball = x, y, z
        self._last_time = sim_time
        inside = abs(x) <= limits[0] and abs(y) <= limits[1]
        if inside:
            self._outside = False
            return None
        if self._outside:
            return None

        # A diagonal can cross both boundaries in one substep. Use the
        # earliest intersection, keeping the touch line as the exact tie rule.
        point = (x, y, z)
        crossed = [i for i in (1, 0) if abs(point[i]) > limits[i]]
        axis = crossed[0]
        if old_ball is not None and old_time is not None and all(
            abs(old_ball[i]) <= limits[i] for i in (0, 1)
        ):
            fractions = {
                i: ((limits[i] if point[i] > 0 else -limits[i]) - old_ball[i]) / (point[i] - old_ball[i])
                for i in crossed
            }
            axis = min(crossed, key=fractions.__getitem__)
            fraction = fractions[axis]
            x, y, z = (a + fraction * (b - a) for a, b in zip(old_ball, point))
            sim_time = old_time + fraction * (sim_time - old_time)
        call: RefereeCall | None = None
        if axis == 1:
            call = self._out_call(
                "touch_line", (x, y, z), sim_time, last_touch, side=1 if y > 0 else -1
            )
        else:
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
                    contact=last_touch,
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
            if old_ball is not None and old_time is not None:
                call = replace(call, samples=((old_ball, old_time), (point, self._last_time)))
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
            contact=last_touch,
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
        return "goal_kick", defending if toucher_team is not None else None, position

    def restart_position(
        self, kind: str, team: int, crossing: tuple[float, float, float],
    ) -> tuple[float, float, float]:
        """Place a restart awarded by the restart eligibility rule."""
        field = self.field
        defending_x = -1 if team == self.team_for_positive_x else 1
        y_sign = 1 if crossing[1] >= 0 else -1
        if kind in ("corner", "corner_kick"):
            return -defending_x * field.half_length, y_sign * field.half_width, field.ball_radius
        if kind == "goal_kick":
            depth = field.goal_area_length if field.goal_area_length is not None else field.length * 0.12
            width = field.goal_area_width if field.goal_area_width is not None else field.width * 0.45
            return defending_x * (field.half_length - depth), y_sign * width * 0.5, field.ball_radius
        if kind == "indirect_free_kick":
            x = max(-field.half_length, min(field.half_length, crossing[0]))
            y = max(-field.half_width, min(field.half_width, crossing[1]))
            if field.penalty_area_length is not None and field.penalty_area_width is not None:
                line = field.half_length - field.penalty_area_length
                if -defending_x * x > line and abs(y) <= field.penalty_area_width / 2:
                    x = -defending_x * line
            return x, y, field.ball_radius
        raise ValueError(f"unexpected restart: {kind}")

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
