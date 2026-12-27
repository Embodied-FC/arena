"""Restart infringements and goal eligibility (HSL Laws 8, 13, 15–17).

The GameController owns the restart signal and score. Its set-play timer can
end before the requirements for scoring are met; this observer keeps the
physical evidence until the ball is placed for a new restart.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from math import hypot, isfinite
from typing import TYPE_CHECKING

from efc_arena.core.arena.referee import TOUCH_GAP_S, RefereeCall

if TYPE_CHECKING:
    from .app import MatchHost


_INDIRECT = frozenset({"indirect_free_kick", "throw_in", "kick_in"})
_KICK_INS = frozenset({"throw_in", "kick_in"})
_DIRECT = frozenset({"direct_free_kick", "goal_kick", "corner_kick"})
_FREE_KICKS = _INDIRECT | _DIRECT
_SECOND_TOUCH_LIMITED = _KICK_INS | frozenset({"goal_kick", "corner_kick"})
# Arena evidence threshold for "clearly moves", not an HSL field dimension.
_CLEAR_MOVEMENT_M = 0.04
# Arena contact hysteresis, not an HSL rule. Scale with the match ball.
_CLEAR_GAP_RADII = 0.1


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
        self._contact_time: float | None = None
        self._contact_parts: frozenset[int] = frozenset()
        self._max_gap: float | None = None
        self._recontact: dict | None = None
        self.infringement: GoalEligibility | None = None
        self._designated_kicker: str | None = None

    @property
    def active(self) -> bool:
        return self.kind is not None

    def set_kickoff_designation(self, robot_id: str | None, *, uncertain: bool = False) -> None:
        """Accept the designation from SET before any live contact."""
        if self.kind == "kickoff" and self._candidate is None and not self._uncertain:
            self._designated_kicker = robot_id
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
        sim_time: float | None = None,
        parts: frozenset[int] = frozenset(),
        measure_gap: Callable[[], float | None] | None = None,
    ) -> str | None:
        """Return the verified restart taker once the ball enters play."""
        if not self.active or self._uncertain or self._left_field or self.infringement:
            return None
        if not _finite_ball(ball):
            self._uncertain = "missing ball position during restart"
            return None
        assert ball is not None and self._origin is not None
        assert self._half_length is not None and self._half_width is not None
        x, y, _ = ball
        radius = self._ball_radius
        # This position reflects movement from previous physics steps. Current
        # contacts cannot explain how the ball reached it.
        started = self.observe_movement(ball)
        if self._uncertain:
            return None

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
            if self._candidate is not None and self.kind in _SECOND_TOUCH_LIMITED:
                self._kicker_separated = True
                if (measure_gap is not None and self._contact_time is not None and sim_time is not None
                        and sim_time - self._contact_time <= TOUCH_GAP_S):
                    gap = measure_gap()
                    if gap is not None and isfinite(gap):
                        self._max_gap = max(self._max_gap or 0.0, gap)
            return started

        robot_id, team = next(iter(contacts.items()))
        if self._taker is None:
            if team != self.team and (self.kind not in _FREE_KICKS or not self._timed_out):
                self._uncertain = "the opposing team touched before the restart was taken"
            elif self._designated_kicker is not None and self._designated_kicker != robot_id:
                self._uncertain = "a different player took the kick-off in place of the designated kicker"
            elif self._candidate is None:
                self._candidate = (robot_id, team, on_field_count)
            elif self._candidate[:2] != (robot_id, team):
                self._uncertain = "more than one player touched before the restart was confirmed"
            self._remember_contact(sim_time, parts)
            return None

        kicker, kicker_team, _ = self._taker
        if robot_id != kicker:
            self._second_player = True
        elif self.kind == "kickoff" and hypot(x, y) - radius > self._circle_radius:
            self._outside_circle = True
        elif self.kind in _SECOND_TOUCH_LIMITED and kicker_team == self.team:
            if self._kicker_separated or parts != self._contact_parts:
                self._check_recontact(sim_time, parts, on_field_count)
            self._remember_contact(sim_time, parts)
        if team != self.team:
            self._defender_touched = True
        return started

    def _remember_contact(self, time: float | None, parts: frozenset[int]) -> None:
        self._contact_time, self._contact_parts = time, parts
        self._kicker_separated = False
        self._max_gap = None

    def _check_recontact(self, time: float | None, parts: frozenset[int], count: int | None) -> None:
        # Compare with the *last* solved contact, not the start of a long kick.
        dt = time - self._contact_time if time is not None and self._contact_time is not None else None
        if parts and self._contact_parts and parts.isdisjoint(self._contact_parts):
            basis = "different_part"
        elif not self._kicker_separated:
            # Overlapping contact sets do not establish two distinct strikes.
            return
        elif dt is not None and dt > TOUCH_GAP_S:
            basis = "elapsed"
        elif self._max_gap is not None and self._max_gap >= _CLEAR_GAP_RADII * self._ball_radius:
            basis = "clear_gap"
        elif (parts and parts == self._contact_parts and dt is not None and dt > 0
              and self._max_gap is not None):
            basis = "continuous"
        else:
            basis = "unknown"
        self._recontact = {
            "basis": basis, "interval_s": dt, "max_sampled_gap_m": self._max_gap,
            "previous_parts": sorted(self._contact_parts), "parts": sorted(parts), "on_field_count": count,
        }
        if basis == "continuous" or (count is not None and count < 3):
            return
        if basis == "unknown" or count is None:
            self._uncertain = "possible second touch by the restart taker"
        else:
            self.infringement = GoalEligibility(False, "restart_second_touch", "indirect_free_kick", 3 - self.team)

    def observe_movement(self, ball: tuple[float, float, float]) -> str | None:
        """Check movement after the last solved contact, including at a crossing."""
        if not self.active or self._uncertain or self._left_field or self._taker is not None:
            return None
        assert self._origin is not None and self._half_width is not None
        x, y, _ = ball
        clear = hypot(x - self._origin[0], y - self._origin[1]) >= _CLEAR_MOVEMENT_M
        entered = self.kind not in _KICK_INS or abs(y) <= self._half_width - self._ball_radius
        if not clear or not entered:
            return None
        if self._candidate is None:
            self._uncertain = "ball moved without an attributed restart touch"
            return None
        self._taker = self._candidate
        return self._taker[0]

    def goal(self, scoring_team: int) -> GoalEligibility:
        """Judge the latest crossing without changing the score or ball."""
        if not self.active:
            return GoalEligibility(True)
        if self._uncertain:
            return GoalEligibility(False, self._uncertain)
        if self._taker is None:
            return GoalEligibility(False, "no verified restart touch")
        _, taker_team, on_field_count = self._taker
        if self.infringement:
            return self.infringement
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
            # Arena uses the same goal-kick / corner convention as a direct
            # crossing from an indirect free kick when Law 8 bars the goal.
            return GoalEligibility(
                False, reason, "goal_kick" if scoring_team == self.team else "corner_kick", 3 - self.team,
            )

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

    def evidence(self) -> dict:
        return {
            "restart": self.kind, "team": self.team, "placement": self._origin,
            "designated_kicker": self._designated_kicker,
            "candidate": self._candidate, "taker": self._taker,
            "second_player": self._second_player, "taker_touched_outside_circle": self._outside_circle,
            "defender_touched": self._defender_touched, "timed_out": self._timed_out,
            "uncertainty": self._uncertain or None,
            "recontact": self._recontact,
        }


class RestartEvidence:
    """Match-local ball evidence for both automatic and manual GC operation."""

    def __init__(self, match: MatchHost) -> None:
        self.match = match
        self.law = RestartLaw()
        self.last_touch: tuple[str, float] | None = None
        self.pending_touch: str | None = None
        self._kickoff_designated = False

    def reset(self, kind: str | None, team: int | None, position: tuple[float, float, float]) -> None:
        wb = self.match
        field = wb.field_spec
        self.law.reset(
            kind, team, origin=position, circle_radius=wb.view_dimensions.circle_radius,
            ball_radius=field.ball_radius, field_half_length=field.half_length, field_half_width=field.half_width,
        )
        self.last_touch = self.pending_touch = None
        self._kickoff_designated = False

    def designate_kicker(self) -> None:
        wb = self.match
        candidates = []
        invalid = False
        blue_attack = 1 if wb.engine.blue_defends == "left" else -1
        for robot in wb.engine.robots:
            if robot.robot_id in wb.engine.penalties:
                continue
            pose = wb.scene.robot_pose(robot.robot_id)
            attack = blue_attack if robot.team_id == 1 else -blue_attack
            if attack * pose.x <= 0.02:
                continue
            if robot.team_id == self.law.team and hypot(pose.x, pose.y) < wb.view_dimensions.circle_radius:
                candidates.append(robot.robot_id)
            else:
                invalid = True
        self.law.set_kickoff_designation(
            candidates[0] if len(candidates) == 1 else None, uncertain=invalid or len(candidates) > 1,
        )
        self._kickoff_designated = True

    def observe_contacts(self, position: tuple[float, float, float], sim_time: float) -> RefereeCall | None:
        wb = self.match
        engine = wb.engine
        if self.law.kind == "kickoff" and not self._kickoff_designated:
            self.designate_kicker()
        touching = wb._touch.sampled_contacts
        eligible = {robot_id: wb.config.teams[robot_id] for robot_id in touching if robot_id not in engine.penalties}
        clear_team = len(eligible) == len(touching) and len(set(eligible.values())) == 1
        if touching:
            self.last_touch = (min(eligible), sim_time) if clear_team else None
        recovering = self.law.kind != "kickoff" and any(
            wb._robot_recovering(robot_id) for robot_id in eligible
        )
        if not self.law.active:
            if engine.set_play_team is not None and clear_team and not recovering:
                robot_id = min(eligible)
                if eligible[robot_id] == engine.set_play_team + 1:
                    self.pending_touch = robot_id
            return None
        count = None
        if eligible and self.law.kind in ("kickoff", "throw_in", "kick_in", "goal_kick", "corner_kick"):
            field = wb.field_spec
            count = sum(
                1
                for robot_id, plant in wb.scene.plants.items()
                if wb.config.teams[robot_id] == self.law.team and robot_id not in engine.penalties
                for x, y in (wb.scene.data.xpos[plant.binding.root_body_id, :2],)
                if abs(x) <= field.half_length and abs(y) <= field.half_width
            )
        started = self.law.observe(
            eligible, position, on_field_count=count, sim_time=sim_time,
            parts=wb._touch.sampled_parts, measure_gap=wb._touch.last_contact_gap,
            uncertain_contact=len(eligible) != len(touching) or recovering,
        )
        self.pending_touch = started or self.pending_touch
        foul = self.law.infringement
        if foul is None:
            return None
        assert foul.restart_team is not None and foul.restart is not None
        team = foul.restart_team - 1
        return RefereeCall(
            kind="foul", sim_time=sim_time, ball=position, contact=self.last_touch, detail=foul.reason,
            restart=foul.restart, restart_team=team,
            restart_position=wb._referee.restart_position(foul.restart, team, position),
        )

    def observe_movement(self, position: tuple[float, float, float]) -> None:
        self.pending_touch = self.law.observe_movement(position) or self.pending_touch

    def decision(self, call: RefereeCall) -> tuple[RefereeCall | None, str]:
        if call.kind == "foul":
            return call, call.detail
        if call.kind == "out":
            return (call, "") if call.restart_team is not None else (None, "last touch unknown")
        assert call.team is not None
        decision = self.law.goal(call.team + 1)
        if decision.allowed:
            return call, ""
        if decision.restart is None or decision.restart_team is None:
            return None, decision.reason
        team = decision.restart_team - 1
        return replace(
            call, kind="out", team=None, detail=decision.reason,
            restart=decision.restart, restart_team=team,
            restart_position=self.match._referee.restart_position(decision.restart, team, call.ball),
        ), decision.reason


def _finite_ball(ball: tuple[float, float, float] | None) -> bool:
    return ball is not None and all(isfinite(value) for value in ball)


def _positive(value: float | None) -> bool:
    return value is not None and isfinite(value) and value > 0.0
