"""Match-local kickoff formations for the official referee console."""

from __future__ import annotations

import math
from itertools import combinations
from typing import TYPE_CHECKING, Any

from robocup_core.contracts import WorldPose

if TYPE_CHECKING:
    from .app import Workbench

# Conservative standing footprint for the Arena T2. This is a simulation
# clearance, separate from the HSL half and centre-circle rules.
_ROBOT_CLEARANCE_M = 0.30


class ReadyPositionsRejected(ValueError):
    """Invalid placement or action for the current official state."""


class ReadyPositions:
    def __init__(self, workbench: Workbench) -> None:
        self._wb = workbench
        self._field = workbench.view_dimensions
        self._ball_clearance = _ROBOT_CLEARANCE_M + workbench._referee.field.ball_radius
        self._seats = {
            (seat.team_id, workbench.player_numbers[seat.seat]): seat.seat
            for seat in workbench.seats
        }
        # Stored in the first-half coordinate convention (blue defends -X).
        self._presets: dict[int, dict[str, WorldPose]] = {}

    @staticmethod
    def _can_apply(state: dict[str, Any]) -> bool:
        return (
            state["state"] == "ready" and state["set_play"] == "kickoff"
            and state["kicking_team"] in (1, 2) and not state["stopped"]
        )

    @classmethod
    def _can_edit(cls, state: dict[str, Any]) -> bool:
        return state["state"] == "initial" or cls._can_apply(state)

    def actions(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        actions = (
            [{"op": "set_ready_positions", "team": team} for team in (1, 2)]
            if self._can_edit(state) else []
        )
        if self._can_apply(state):
            actions.append({"op": "apply_ready_positions", "team": state["kicking_team"]})
        return actions

    def status(self, state: dict[str, Any]) -> dict[str, Any]:
        return {
            "kickoff_team": (
                state["kicking_team"]
                if state["state"] == "initial" or state["set_play"] == "kickoff"
                else None
            ),
            "editable": self._can_edit(state),
            "field": {
                "length": self._field.length,
                "width": self._field.width,
                "circle_radius": self._field.circle_radius,
            },
            "presets": {
                team: self._to_wire(self._poses(state, team)) for team in (1, 2)
            },
        }

    def default_poses(self, state: dict[str, Any], owner: int | None = None) -> dict[str, WorldPose]:
        """Existing Arena kickoff formation in the current half's coordinates."""
        wb = self._wb
        poses = {}
        for seat in wb.seats:
            pose = seat.pose
            if wb.full_match and owner is not None:
                from .app import kickoff_pose

                pose = kickoff_pose(
                    wb.player_numbers[seat.seat], seat.team_id, owner, five=wb.beijing,
                )
            poses[seat.seat] = pose
        return self._mirror_poses(state, poses)

    def _mirror_poses(
        self, state: dict[str, Any], poses: dict[str, WorldPose],
    ) -> dict[str, WorldPose]:
        sides = {team["id"]: team["defends"] for team in state["teams"]}
        return {
            seat: (
                pose if (sides[team] == "left") == (team == 1)
                else WorldPose(-pose.x, -pose.y, math.remainder(pose.yaw + math.pi, math.tau))
            )
            for (team, _), seat in self._seats.items()
            if (pose := poses.get(seat)) is not None
        }

    def _poses(self, state: dict[str, Any], owner: int) -> dict[str, WorldPose]:
        stored = self._presets.get(owner)
        return (
            self.default_poses(state, owner) if stored is None
            else self._mirror_poses(state, stored)
        )

    def _to_wire(self, poses: dict[str, WorldPose]) -> list[dict[str, float | int]]:
        return [
            {"team": team, "player": player, "x": poses[seat].x, "y": poses[seat].y,
             "yaw": math.degrees(math.remainder(poses[seat].yaw, math.tau))}
            for (team, player), seat in self._seats.items()
        ]

    def _parse(self, positions: Any) -> dict[str, WorldPose]:
        if not isinstance(positions, list) or len(positions) != len(self._seats):
            raise ReadyPositionsRejected("supply one position for each rostered player")
        poses = {}
        for row in positions:
            if not isinstance(row, dict) or set(row) != {"team", "player", "x", "y", "yaw"}:
                raise ReadyPositionsRejected("each position needs team, player, x, y and yaw")
            team, player = row["team"], row["player"]
            if type(team) is not int or type(player) is not int:
                raise ReadyPositionsRejected("team and player must be integer IDs")
            seat = self._seats.get((team, player))
            if seat is None or seat in poses:
                raise ReadyPositionsRejected(f"unknown or repeated player: team {team}, player {player}")
            try:
                coordinates = (row["x"], row["y"], row["yaw"])
                if not all(type(value) in (int, float) for value in coordinates):
                    raise ValueError
                x, y, yaw = map(float, coordinates)
                if not all(map(math.isfinite, (x, y, yaw))):
                    raise ValueError
            except (ValueError, OverflowError) as exc:
                raise ReadyPositionsRejected(f"{seat}: x, y and yaw must be finite numbers") from exc
            poses[seat] = WorldPose(x, y, math.radians(math.remainder(yaw, 360.0)))
        return poses

    def _validate(
        self, state: dict[str, Any], owner: int, poses: dict[str, WorldPose],
    ) -> None:
        field = self._field
        sides = {team["id"]: -1 if team["defends"] == "left" else 1 for team in state["teams"]}
        post_y = field.goal_width * 0.5 + field.goal_post_radius
        kicker = None
        for (team, _), seat in self._seats.items():
            pose = poses[seat]
            if abs(pose.x) > field.half_length or abs(pose.y) > field.half_width:
                raise ReadyPositionsRejected(f"{seat}: outside the field of play")
            post_distance = math.hypot(field.half_length - abs(pose.x), post_y - abs(pose.y))
            if post_distance < _ROBOT_CLEARANCE_M + field.goal_post_radius:
                raise ReadyPositionsRejected(f"{seat}: too close to a goalpost")
            radius = math.hypot(pose.x, pose.y)
            own_half = pose.x * sides[team] >= 0
            inside_circle = radius < field.circle_radius
            if team != owner and (not own_half or inside_circle):
                raise ReadyPositionsRejected(f"{seat}: defend from your own half outside the centre circle")
            if team == owner and not own_half:
                if not inside_circle:
                    raise ReadyPositionsRejected(f"{seat}: crossing halfway requires staying in the centre circle")
                if kicker is not None:
                    raise ReadyPositionsRejected(f"only one kicker may cross halfway ({kicker}, {seat})")
                kicker = seat
            if radius < self._ball_clearance:
                raise ReadyPositionsRejected(f"{seat}: too close to the ball on the centre mark")
        for (a, pa), (b, pb) in combinations(poses.items(), 2):
            if math.hypot(pa.x - pb.x, pa.y - pb.y) < 2 * _ROBOT_CLEARANCE_M:
                raise ReadyPositionsRejected(f"{a} and {b}: positions overlap")

    def execute(
        self, command: str, state: dict[str, Any], *, team: int, positions: Any = None,
    ) -> None:
        """Mutate presets or robot poses only on the Arena match thread."""
        if type(team) is not int or team not in (1, 2):
            raise ReadyPositionsRejected("unknown kickoff team")
        if command == "set_ready_positions":
            if not self._can_edit(state):
                raise ReadyPositionsRejected("formations can only be saved before kickoff")
            poses = self._parse(positions)
            self._validate(state, team, poses)
            self._presets[team] = self._mirror_poses(state, poses)
            return
        if command != "apply_ready_positions":
            raise ReadyPositionsRejected("unknown kickoff formation action")
        if not self._can_apply(state) or state["kicking_team"] != team:
            raise ReadyPositionsRejected("only the current kickoff formation can be applied in READY")

        poses = self._poses(state, team)
        self._validate(state, team, poses)
        active = [
            row["seat"] for side in state["teams"] for row in side["players"]
            if row["penalty"] is None
        ]
        wb = self._wb
        ball = wb.scene.ball_position()
        if ball is not None:
            for seat in active:
                pose = poses[seat]
                if math.hypot(pose.x - ball[0], pose.y - ball[1]) < self._ball_clearance:
                    raise ReadyPositionsRejected(f"{seat}: too close to the current ball position")
        for seat in active:
            wb.scene.plant(seat).referee_reset(poses[seat])
            wb.gateways[seat].reset_motion()
