"""Goal eligibility at HSL kick-offs and free kicks (Laws 8, 13, 15–17).

The GameController owns the restart signal and score. Its set-play timer can
end before the requirements for scoring are met; this observer keeps the
physical evidence until the ball is placed for a new restart.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from math import hypot, isfinite


_INDIRECT = frozenset({"indirect_free_kick", "throw_in", "kick_in"})
_KICK_INS = frozenset({"throw_in", "kick_in"})
_DIRECT = frozenset({"direct_free_kick", "goal_kick", "corner_kick"})
_FREE_KICKS = _INDIRECT | _DIRECT
_SECOND_TOUCH_LIMITED = _KICK_INS | frozenset({"goal_kick", "corner_kick"})
# Arena evidence threshold for "clearly moves", not an HSL field dimension.
_CLEAR_MOVEMENT_M = 0.04


@dataclass(frozen=True, slots=True)
class GoalEligibility:
    allowed: bool
    reason: str = ""
    restart: str | None = None
    restart_team: int | None = None


class RestartLaw:
    """Observe solved robot contacts at each playing physics step.

    Teams here use the official GameController IDs (1 and 2). ``ball`` is the
    ball centre at which those contacts were computed. Samples without contact
    distinguish ball movement and consecutive touches.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(
        self,
        kind: str | None = None,
        team: int | None = None,
        *,
        origin: tuple[float, float, float] | None = None,
        circle_radius: float = 0.0,
        ball_radius: float = 0.0,
        field_half_length: float | None = None,
        field_half_width: float | None = None,
    ) -> None:
        self.kind = kind if kind == "kickoff" or kind in _FREE_KICKS else None
        self.team = team
        self._origin = origin
        self._circle_radius = circle_radius
        self._ball_radius = ball_radius
        self._half_length = field_half_length
        self._half_width = field_half_width
        self._uncertain = ""
        if self.active and (
            team not in (1, 2) or not _finite_ball(origin)
            or any(not _positive(m) for m in (ball_radius, field_half_length, field_half_width))
            or (kind == "kickoff" and not _positive(circle_radius))
        ):
            self._uncertain = "restart placement or team is unknown"
        self._candidate: tuple[str, int, int | None] | None = None
        self._taker: tuple[str, int, int | None] | None = None
        self._second_player = False
        self._outside_circle = False
        self._defender_touched = False
        self._timed_out = False
        self._left_field = False
        self._kicker_separated = False
        self._designated_kicker: str | None = None

    @property
    def active(self) -> bool:
        return self.kind is not None

    def set_kickoff_designation(self, seat: str | None, *, uncertain: bool = False) -> None:
        """Accept the designation from SET before any live contact."""
        if self.kind == "kickoff" and self._candidate is None and not self._uncertain:
            self._designated_kicker = seat
            if uncertain:
                self._uncertain = "kick-off player designation could not be resolved in SET"

    def finish_set_play(self, *, timed_out: bool) -> None:
        """Retain restrictions; only a proven timer expiry gives the exception."""
        if not self.active or self._taker is not None or self._uncertain:
            return
        if timed_out:
            self._timed_out = True
        else:
            self._uncertain = "Ball Free was called without a confirmed restart touch"

    def observe(
        self,
        contacts: Mapping[str, int],
        ball: tuple[float, float, float] | None,
        *,
        on_field_count: int | None = None,
        uncertain_contact: bool = False,
    ) -> str | None:
        """Return the verified restart taker once the ball enters play."""
        if not self.active or self._uncertain or self._left_field:
            return None
        if not _finite_ball(ball):
            self._uncertain = "missing ball position during restart"
            return None
        assert ball is not None and self._origin is not None
        assert self._half_length is not None and self._half_width is not None
        x, y, _ = ball
        radius = self._ball_radius
        clear = hypot(x - self._origin[0], y - self._origin[1]) >= _CLEAR_MOVEMENT_M
        entered = self.kind not in _KICK_INS or abs(y) <= self._half_width - radius
        started = None

        # This position reflects movement from previous physics steps. Current
        # contacts cannot explain how the ball reached it.
        if self._taker is None and clear and entered:
            if self._candidate is None:
                self._uncertain = "ball moved without an attributed restart touch"
                return None
            self._taker = self._candidate
            started = self._taker[0]

        if abs(x) > self._half_length + radius or abs(y) > self._half_width + radius:
            self._left_field = True
            return started

        if self._kickoff_complete() or (self.kind in _FREE_KICKS and self._second_player):
            # Additional touches cannot change any remaining scoring condition.
            return started

        if uncertain_contact or len(contacts) > 1 or any(team not in (1, 2) for team in contacts.values()):
            self._uncertain = "restart contact or touch order is ambiguous"
            return None
        if not contacts:
            if self._candidate is not None:
                self._kicker_separated = True
            return started

        seat, team = next(iter(contacts.items()))
        if self._taker is None:
            if team != self.team and (self.kind not in _FREE_KICKS or not self._timed_out):
                self._uncertain = "the opposing team touched before the restart was taken"
            elif self._designated_kicker is not None and self._designated_kicker != seat:
                self._uncertain = "a different player took the kick-off in place of the designated kicker"
            elif self._candidate is None:
                self._candidate = (seat, team, on_field_count)
            elif self._candidate[:2] != (seat, team):
                self._uncertain = "more than one player touched before the restart was confirmed"
            self._kicker_separated = False
            return None

        kicker, kicker_team, _ = self._taker
        if seat != kicker:
            self._second_player = True
        elif self.kind == "kickoff" and hypot(x, y) - radius > self._circle_radius:
            self._outside_circle = True
        elif (
            self.kind in _SECOND_TOUCH_LIMITED and kicker_team == self.team and self._kicker_separated
            and not self._second_player and (on_field_count is None or on_field_count >= 3)
        ):
            self._uncertain = "possible second touch by the restart taker"
            return None
        else:
            self._kicker_separated = False
        if team != self.team:
            self._defender_touched = True
        return started

    def goal(self, scoring_team: int) -> GoalEligibility:
        """Judge the latest crossing without changing the score or ball."""
        if not self.active:
            return GoalEligibility(True)
        if self._uncertain:
            return GoalEligibility(False, self._uncertain)
        if self._taker is None:
            return GoalEligibility(False, "no verified restart touch")
        _, taker_team, on_field_count = self._taker
        if self.kind == "kickoff":
            if scoring_team != self.team and self._defender_touched:
                return GoalEligibility(True)
            if on_field_count is None or on_field_count < 1:
                return GoalEligibility(False, "kick-off team size is unknown")
            if self._kickoff_complete():
                return GoalEligibility(True)
            reason = (
                "kick-off needs a touch by a second robot" if on_field_count >= 3
                else "kick-off taker has not touched the ball outside the centre circle"
            )
            # Law 8 rules out the goal but does not specify a placement for it.
            return GoalEligibility(False, reason)

        if self._second_player or (self._timed_out and taker_team != self.team and scoring_team == taker_team):
            return GoalEligibility(True)
        if taker_team != self.team:
            return GoalEligibility(False, "goal direction after a failed free kick needs review")
        if scoring_team != self.team:
            return GoalEligibility(False, "direct own goal from a free kick", "corner_kick", scoring_team)
        if self.kind in _DIRECT:
            return GoalEligibility(True)
        return GoalEligibility(False, "direct shot from an indirect restart", "goal_kick", 3 - taker_team)

    def _kickoff_complete(self) -> bool:
        if self.kind != "kickoff" or self._taker is None:
            return False
        _, _, count = self._taker
        return (
            count is not None and count >= 1
            and (self._second_player if count >= 3 else self._outside_circle)
        )


def _finite_ball(ball: tuple[float, float, float] | None) -> bool:
    return ball is not None and all(isfinite(value) for value in ball)


def _positive(value: float | None) -> bool:
    return value is not None and isfinite(value) and value > 0.0
