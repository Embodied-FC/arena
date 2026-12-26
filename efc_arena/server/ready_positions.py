"""Kickoff placement clearance and match-local referee formations."""

from __future__ import annotations

import math
from collections.abc import Mapping
from itertools import combinations
from typing import TYPE_CHECKING, Any

from efc_arena.core.contracts import WorldPose
from efc_arena.core.field import FieldDimensions

if TYPE_CHECKING:
    from .app import MatchHost


class ReadyPositionsRejected(ValueError):
    """Invalid placement or action for the current official state."""


def _check_ball_clearance(
    robot_id: str, pose: WorldPose, ball_xy: tuple[float, float], min_distance: float, location: str,
) -> None:
    if math.hypot(pose.x - ball_xy[0], pose.y - ball_xy[1]) < min_distance:
        raise ReadyPositionsRejected(f"{robot_id}: too close to {location}")


def validate_formation_clearance(
    poses: Mapping[str, WorldPose], *, field: FieldDimensions,
    robot_radii: Mapping[str, float], ball_radius: float, ball_xy: tuple[float, float] = (0.0, 0.0),
) -> None:
    """Check the physical clearance of a full on-field formation."""
    post_y = field.goal_width * 0.5 + field.goal_post_radius
    ball_location = "the ball on the centre mark" if ball_xy == (0.0, 0.0) else "the configured ball position"
    for robot_id, pose in poses.items():
        body_radius = robot_radii[robot_id]
        if abs(pose.x) > field.half_length or abs(pose.y) > field.half_width:
            raise ReadyPositionsRejected(f"{robot_id}: outside the field of play")
        post_distance = math.hypot(field.half_length - abs(pose.x), post_y - abs(pose.y))
        if post_distance < body_radius + field.goal_post_radius:
            raise ReadyPositionsRejected(f"{robot_id}: too close to a goalpost")
        _check_ball_clearance(robot_id, pose, ball_xy, body_radius + ball_radius, ball_location)
    for (a, pa), (b, pb) in combinations(poses.items(), 2):
        if math.hypot(pa.x - pb.x, pa.y - pb.y) < robot_radii[a] + robot_radii[b]:
            raise ReadyPositionsRejected(f"{a} and {b}: positions overlap")


class ReadyPositions:
    def __init__(self, match: MatchHost) -> None:
        self._wb = match
        self._field = match.view_dimensions
        self._ball_radius = match._referee.field.ball_radius
        self._robots = {
            (robot.team_id, robot.player_id): robot.robot_id
            for robot in match.robots
        }
        self._robot_radii = {
            robot_id: match.scene.plant(robot_id).placement_radius_m
            for robot_id in self._robots.values()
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
        if wb.full_match and owner is not None:
            from .app import roster_kickoff_poses

            poses = roster_kickoff_poses(wb.robots, owner, five=wb.five_a_side)
        else:
            poses = {robot.robot_id: robot.pose for robot in wb.robots}
        return self._mirror_poses(state, poses)

    def _mirror_poses(
        self, state: dict[str, Any], poses: dict[str, WorldPose],
    ) -> dict[str, WorldPose]:
        sides = {team["id"]: team["defends"] for team in state["teams"]}
        return {
            robot_id: (
                pose if (sides[team] == "left") == (team == 1)
                else WorldPose(-pose.x, -pose.y, math.remainder(pose.yaw + math.pi, math.tau))
            )
            for (team, _), robot_id in self._robots.items()
            if (pose := poses.get(robot_id)) is not None
        }

    def _poses(self, state: dict[str, Any], owner: int) -> dict[str, WorldPose]:
        stored = self._presets.get(owner)
        return (
            self.default_poses(state, owner) if stored is None
            else self._mirror_poses(state, stored)
        )

    def _to_wire(self, poses: dict[str, WorldPose]) -> list[dict[str, float | int]]:
        return [
            {"team": team, "player": player, "x": poses[robot_id].x, "y": poses[robot_id].y,
             "yaw": math.degrees(math.remainder(poses[robot_id].yaw, math.tau))}
            for (team, player), robot_id in self._robots.items()
        ]

    def _parse(self, positions: Any) -> dict[str, WorldPose]:
        if not isinstance(positions, list) or len(positions) != len(self._robots):
            raise ReadyPositionsRejected("supply one position for each rostered player")
        poses = {}
        for row in positions:
            if not isinstance(row, dict) or set(row) != {"team", "player", "x", "y", "yaw"}:
                raise ReadyPositionsRejected("each position needs team, player, x, y and yaw")
            team, player = row["team"], row["player"]
            if type(team) is not int or type(player) is not int:
                raise ReadyPositionsRejected("team and player must be integer IDs")
            robot_id = self._robots.get((team, player))
            if robot_id is None or robot_id in poses:
                raise ReadyPositionsRejected(f"unknown or repeated player: team {team}, player {player}")
            try:
                coordinates = (row["x"], row["y"], row["yaw"])
                if not all(type(value) in (int, float) for value in coordinates):
                    raise ValueError
                x, y, yaw = map(float, coordinates)
                if not all(map(math.isfinite, (x, y, yaw))):
                    raise ValueError
            except (ValueError, OverflowError) as exc:
                raise ReadyPositionsRejected(f"{robot_id}: x, y and yaw must be finite numbers") from exc
            poses[robot_id] = WorldPose(x, y, math.radians(math.remainder(yaw, 360.0)))
        return poses

    def _validate(
        self, state: dict[str, Any], owner: int, poses: dict[str, WorldPose],
    ) -> None:
        sides = {team["id"]: -1 if team["defends"] == "left" else 1 for team in state["teams"]}
        kicker = None
        for (team, _), robot_id in self._robots.items():
            pose = poses[robot_id]
            own_half = pose.x * sides[team] >= 0
            inside_circle = math.hypot(pose.x, pose.y) < self._field.circle_radius
            if team != owner and (not own_half or inside_circle):
                raise ReadyPositionsRejected(f"{robot_id}: defend from your own half outside the centre circle")
            if team == owner and not own_half:
                if not inside_circle:
                    raise ReadyPositionsRejected(f"{robot_id}: crossing halfway requires staying in the centre circle")
                if kicker is not None:
                    raise ReadyPositionsRejected(f"only one kicker may cross halfway ({kicker}, {robot_id})")
                kicker = robot_id
        validate_formation_clearance(
            poses, field=self._field, robot_radii=self._robot_radii, ball_radius=self._ball_radius,
        )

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
            row["robot_id"] for side in state["teams"] for row in side["players"]
            if row["penalty"] is None
        ]
        wb = self._wb
        ball = wb.scene.ball_position()
        if ball is not None:
            for robot_id in active:
                _check_ball_clearance(
                    robot_id, poses[robot_id], ball[:2], self._robot_radii[robot_id] + self._ball_radius,
                    "the current ball position",
                )
        for robot_id in active:
            wb.scene.plant(robot_id).referee_reset(poses[robot_id])
            gateway = wb.gateways.get(robot_id)
            if gateway is not None:
                gateway.reset_motion()
