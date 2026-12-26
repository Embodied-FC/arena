"""Robot observation for a MuJoCo scene.

Stage 3 keeps the perception honest: proprioception comes from the model's IMU
sensors; the ball is only reported when the scene actually contains the ball body
and the robot can see it. Camera-based detection uses the same sensor interface
without touching skill packs.
"""

from __future__ import annotations

import math
from typing import Mapping

import numpy as np

from ...contracts import (
    BallObservation,
    BallSource,
    ProprioState,
    PublicMatchState,
    RobotObservation,
    VisibleRobot,
)
from .plant import MujocoPlant


def robot_frame_delta(proprio: ProprioState, world_xy: tuple[float, float]) -> tuple[float, float]:
    """Convert a world-frame offset into the robot frame (+x forward, +y left)."""

    if proprio.world_pose is None:
        raise ValueError("proprio.world_pose is required to build a robot observation")
    dx = float(world_xy[0]) - proprio.world_pose.x
    dy = float(world_xy[1]) - proprio.world_pose.y
    cos_yaw = math.cos(proprio.world_pose.yaw)
    sin_yaw = math.sin(proprio.world_pose.yaw)
    return (cos_yaw * dx + sin_yaw * dy, -sin_yaw * dx + cos_yaw * dy)


class MujocoSensorProvider:
    """Single-robot provider backed by one :class:`MujocoPlant`."""

    def __init__(
        self,
        plant: MujocoPlant,
        *,
        robot_id: str | None = None,
        match: PublicMatchState | None = None,
        ball_body_name: str | None = None,
        team_id: int = 0,
    ) -> None:
        self.plant = plant
        self.robot_id = robot_id or plant.robot_id
        self.match = match or PublicMatchState()
        self.team_id = team_id
        self._ball_body_id: int | None = None
        if ball_body_name is not None:
            try:
                self._ball_body_id = int(plant.model.body(ball_body_name).id)
            except KeyError as exc:
                raise ValueError(f"ball body {ball_body_name!r} is missing from the scene") from exc

    def set_match(self, match: PublicMatchState) -> None:
        self.match = match

    def set_ball_body(self, name: str | None) -> None:
        self._ball_body_id = None if name is None else int(self.plant.model.body(name).id)

    def observe(self, robot_id: str, proprio: ProprioState) -> RobotObservation:
        return RobotObservation(
            robot_id=robot_id or self.robot_id,
            sim_time=proprio.sim_time,
            proprio=proprio,
            ball=self._ball(proprio),
            match=self.match,
            players=self._players(proprio),
        )

    def _ball(self, proprio: ProprioState) -> BallObservation:
        if self._ball_body_id is None or proprio.world_pose is None:
            return BallObservation()
        ball_world = np.asarray(self.plant.data.xpos[self._ball_body_id][:2], dtype=np.float64)
        relative = robot_frame_delta(proprio, (float(ball_world[0]), float(ball_world[1])))
        return BallObservation(
            visible=True,
            position_robot=relative,
            confidence=1.0,
            age_s=0.0,
            source=BallSource.SIM_TRUTH,
        )

    def _players(self, proprio: ProprioState) -> tuple[VisibleRobot, ...]:
        # Multi-robot perception arrives with the match scene in stage 4; a
        # single-robot test scene has no other bodies to report.
        return ()


class SceneSensorProvider:
    """Robot observation over a shared :class:`MujocoScene`.

    Stage 3 uses simulator truth (flagged ``SIM_TRUTH``) with a range limit: a
    robot only sees the ball and robots within ``visibility_m``.  Camera
    projection replaces this behind the same interface without touching skills.
    """

    def __init__(
        self,
        scene,
        *,
        teams: Mapping[str, int] | None = None,
        visibility_m: float = 14.0,
        ball_visible_m: float = 16.0,
        match: PublicMatchState | None = None,
        perception=None,
        body_poses: bool = False,
    ) -> None:
        self._scene = scene
        self._perception = perception
        self._body_poses = body_poses
        self._teams = dict(teams or {})
        self._visibility_m = float(visibility_m)
        self._ball_visible_m = float(ball_visible_m)
        self._match = match or PublicMatchState()

    def set_match(self, match: PublicMatchState) -> None:
        self._match = match

    def team_of(self, robot_id: str) -> int:
        if robot_id in self._teams:
            return int(self._teams[robot_id])
        return int(self._scene.team_of(robot_id))

    def observe(self, robot_id: str, proprio: ProprioState) -> RobotObservation:
        return RobotObservation(
            robot_id=robot_id,
            sim_time=proprio.sim_time,
            proprio=proprio,
            ball=self._ball(robot_id, proprio),
            match=self._match,
            players=self._players(robot_id, proprio),
        )

    def _ball(self, robot_id: str, proprio: ProprioState) -> BallObservation:
        if self._perception is not None:
            return self._perception.ball(robot_id, proprio)
        position = self._scene.ball_position()
        if position is None or proprio.world_pose is None:
            return BallObservation()
        distance = math.hypot(
            position[0] - proprio.world_pose.x, position[1] - proprio.world_pose.y
        )
        if distance > self._ball_visible_m:
            return BallObservation()
        return BallObservation(
            visible=True,
            position_robot=robot_frame_delta(proprio, (position[0], position[1])),
            confidence=1.0,
            age_s=0.0,
            source=BallSource.SIM_TRUTH,
        )

    def _players(self, robot_id: str, proprio: ProprioState) -> tuple[VisibleRobot, ...]:
        if proprio.world_pose is None:
            return ()
        allowed = None if self._perception is None else set(self._perception.visible_robot_ids(robot_id))
        players: list[VisibleRobot] = []
        for other in self._scene.robots:
            if other.robot_id == robot_id:
                continue
            if allowed is not None and other.robot_id not in allowed:
                continue
            target = self._scene.plant(other.robot_id)
            pose = target.world_pose()
            distance = math.hypot(
                pose.x - proprio.world_pose.x, pose.y - proprio.world_pose.y
            )
            if distance > self._visibility_m:
                continue
            pose_2d = None
            if (self._body_poses and allowed is not None
                    and self.team_of(robot_id) != self.team_of(other.robot_id)):
                pose_2d = self._perception.pose_2d(robot_id, other.robot_id)
            players.append(
                VisibleRobot(
                    robot_id=other.robot_id,
                    team_id=self.team_of(other.robot_id),
                    position=(pose.x, pose.y),
                    yaw=pose.yaw,
                    visible=True,
                    pose_2d=pose_2d,
                )
            )
        return tuple(players)
