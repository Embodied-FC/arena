"""Camera-based perception for the MuJoCo backend.

Stage 4 replaces "simulator truth within a radius" with an actual camera model:
the robot sees the ball only if it projects inside its calibrated image and is
not occluded along the ray.  The camera pose comes from the model's lens site,
the intrinsics from the robot asset's camera contract, and the visibility test
from MuJoCo's own ray caster -- no hand-tuned cone.
"""

from __future__ import annotations

import math
from collections.abc import Collection

import mujoco
import numpy as np

from ...contracts import BallObservation, BallSource, ProprioState
from ...contracts.pose import LANDMARKS, Pose2D
from ...robot.profile import PoseLandmark
from ...robot.sensors.camera_projection import (
    optical_point_to_uv_calibrated, optical_point_to_uv_calibrated_float, point_camera_to_optical,
)
from .plant import MujocoPlant
from .scene import MujocoScene
from .sensors import robot_frame_delta


class CameraPerception:
    """Per-robot camera model over a shared scene."""

    def __init__(
        self,
        scene: MujocoScene,
        *,
        ball_radius_m: float = 0.11,
        max_range_m: float = 16.0,
        occlusion_margin_m: float = 0.02,
        robot_visibility_radius_m: float = 0.18,
    ) -> None:
        self._scene = scene
        self._ball_radius = float(ball_radius_m)
        self._max_range = float(max_range_m)
        self._margin = float(occlusion_margin_m)
        self._robot_radius = float(robot_visibility_radius_m)

        self._pose_projectors: dict[tuple[str, str], _PoseProjector] = {}
        self._poses: dict[tuple[str, str], tuple[int, int, Pose2D]] = {}

    def pose_2d(self, observer: str, target: str) -> Pose2D | None:
        """Project a tracked robot's visible body landmarks at 10 Hz."""
        subject = self._scene.plant(target)
        if not subject.profile.pose_landmarks:
            return None
        key = observer, target
        resets = self._scene.plant(observer).reset_count, subject.reset_count
        cached = self._poses.get(key)
        if cached is not None and cached[:2] == resets:
            pose = cached[2]
            if 0 <= self._scene.data.time - pose.exposure_s < .1 - 1e-8:
                return pose
        if key not in self._pose_projectors:
            self._pose_projectors[key] = _PoseProjector(self._scene, observer, target)
        pose = self._pose_projectors[key].capture()
        if pose is not None:
            self._poses[key] = (*resets, pose)
        return pose

    # -- ball ------------------------------------------------------------
    def ball(self, robot_id: str, proprio: ProprioState) -> BallObservation:
        plant = self._scene.plant(robot_id)
        ball_world = self._scene.ball_position()
        if ball_world is None or proprio.world_pose is None:
            return BallObservation()
        camera_point = self._visible_camera_point(plant, np.asarray(ball_world), self._ball_radius)
        if camera_point is None:
            return BallObservation()
        relative = robot_frame_delta(proprio, (ball_world[0], ball_world[1]))
        return BallObservation(
            visible=True,
            position_robot=relative,
            confidence=1.0,
            age_s=0.0,
            source=BallSource.CAMERA,
            position_camera_flu=tuple(camera_point),
        )

    # -- other robots ----------------------------------------------------
    def visible_robot_ids(self, robot_id: str) -> tuple[str, ...]:
        plant = self._scene.plant(robot_id)
        visible: list[str] = []
        for other in self._scene.robots:
            if other.robot_id == robot_id:
                continue
            position = self._scene.plant(other.robot_id).body_position()
            if self._visible_camera_point(plant, np.asarray(position), self._robot_radius) is not None:
                visible.append(other.robot_id)
        return tuple(visible)

    def ground_footprint(self, robot_id: str, half_length: float, half_width: float) -> list:
        """Camera frustum on the pitch, before occlusion by other objects."""
        plant = self._scene.plant(robot_id)
        site = plant.binding.camera_site_id
        if site < 0:
            return []
        ox, oy, oz = plant.data.site_xpos[site]
        forward, left, up = plant.data.site_xmat[site].reshape(3, 3).T
        camera = plant.profile.camera
        fx, fy, cx, cy = camera.intrinsics
        w, h = camera.image_size
        planes = [
            -left + forward * cx / fx,
            left + forward * (w - 1 - cx) / fx,
            -up + forward * cy / fy,
            up + forward * (h - 1 - cy) / fy,
        ]
        bounds = [(nx, ny, -(nx * ox + ny * oy + nz * oz)) for nx, ny, nz in planes]
        radius = math.sqrt(max(0, self._max_range**2 - oz**2)) * math.cos(math.pi / 24)
        for i in range(24):
            x, y = math.cos(i * math.tau / 24), math.sin(i * math.tau / 24)
            bounds.append((-x, -y, radius + x * ox + y * oy))
        l, b = half_length, half_width
        polygon = [(-l, -b), (l, -b), (l, b), (-l, b)]
        for nx, ny, offset in bounds:
            if not polygon:
                break
            clipped = []
            last_x, last_y = polygon[-1]
            last = nx * last_x + ny * last_y + offset
            for x, y in polygon:
                signed = nx * x + ny * y + offset
                if (signed >= 0) != (last >= 0):
                    t = last / (last - signed)
                    clipped.append((last_x + t*(x - last_x), last_y + t*(y - last_y)))
                if signed >= 0:
                    clipped.append((x, y))
                last_x, last_y, last = x, y, signed
            polygon = clipped
        return [(round(float(x), 3), round(float(y), 3)) for x, y in polygon]

    # -- geometry --------------------------------------------------------
    def _visible_camera_point(
        self, plant: MujocoPlant, target_world: np.ndarray, radius: float
    ) -> np.ndarray | None:
        """Return lens-frame FLU only when ``target_world`` is visible."""

        data = plant.data
        site_id = plant.binding.camera_site_id
        if site_id < 0:
            return None
        site_position = np.asarray(data.site_xpos[site_id], dtype=np.float64)
        site_rotation = np.asarray(data.site_xmat[site_id], dtype=np.float64).reshape(3, 3)
        delta = target_world - site_position
        distance = float(np.linalg.norm(delta))
        if distance > self._max_range or distance <= 1e-6:
            return None

        # MuJoCo site frame is x-forward / y-left / z-up; optics is
        # x-right / y-down / z-forward.
        camera_point = site_rotation.T @ delta
        optical = point_camera_to_optical(camera_point)
        if float(optical[2]) <= 0.05:
            return None

        camera = plant.profile.camera
        fx, fy, cx, cy = camera.intrinsics
        width, height = camera.image_size
        visible, uv = optical_point_to_uv_calibrated(
            optical, width, height, fx, fy, cx, cy, radius=radius
        )
        if not visible or uv is None:
            return None
        if self._occluded(plant, site_position, delta, distance, radius):
            return None
        return camera_point

    def _occluded(
        self,
        plant: MujocoPlant,
        origin: np.ndarray,
        delta: np.ndarray,
        distance: float,
        target_radius: float,
    ) -> bool:
        return camera_ray_occluded(
            plant.model, plant.data, int(plant.binding.root_body_id),
            origin, delta, distance, target_radius + self._margin,
        )


def camera_ray_occluded(
    model: mujoco.MjModel,
    data: mujoco.MjData,
    own_root: int | None,
    origin: np.ndarray,
    delta: np.ndarray,
    distance: float,
    target_margin: float,
    *,
    target_root: int | None = None,
    ignored_geoms: Collection[int] = (),
    geom_groups: np.ndarray | None = None,
    excluded_body: int = -1,
) -> bool:
    """Test the first blocking surface, allowing camera and paint exclusions."""
    limit = distance - target_margin
    if limit <= 0.0:
        return False
    direction = delta / distance
    travelled = 0.0
    geom_id = np.empty(1, dtype=np.int32)
    for _ in range(32):
        ray_origin = origin + direction * travelled
        hit = mujoco.mj_ray(model, data, ray_origin, direction, geom_groups, True, excluded_body, geom_id)
        if hit < 0.0 or travelled + hit >= limit:
            return False
        geom = int(geom_id[0])
        root = int(model.body_rootid[model.geom_bodyid[geom]])
        if root == target_root:
            return False
        if root != own_root and geom not in ignored_geoms:
            return True
        travelled += hit + 1e-3
        if travelled >= limit:
            return False
    return True


# Exclude the collision proxies, not the observing player's arms or the ball.
VISUAL = np.array([1, 1, 1, 0, 1, 1], dtype=np.uint8)


def _bind_landmark(
    model: mujoco.MjModel, prefix: str, landmark: PoseLandmark,
) -> tuple[int, set[int], tuple[float, float, float]]:
    def body_id(name: str) -> int:
        try:
            return int(model.body(prefix + name).id)
        except KeyError as exc:
            raise ValueError(f"pose landmark body {prefix + name!r} is missing") from exc

    body = body_id(landmark.body_name)
    declared = {body_id(name) for name in landmark.occlusion_ancestors}
    if declared:
        ancestors = set()
        parent = int(model.body_parentid[body])
        while parent != 0:
            ancestors.add(parent)
            parent = int(model.body_parentid[parent])
        if declared - ancestors:
            raise ValueError(f"occlusion bodies for {prefix + landmark.body_name!r} must be ancestors")
    return body, declared | {body}, landmark.local_offset


class _PoseProjector:
    """One observer/target pair. Association is supplied by the caller."""

    def __init__(self, scene: MujocoScene, observer: str, target: str):
        self.scene = scene
        self.observer = observer
        eye = scene.plant(observer)
        self.camera = eye.profile.camera
        self.lens = eye.binding.camera_site_id
        self.head = eye.binding.head_body_id
        opponent = scene.plant(target)
        landmarks = opponent.profile.pose_landmarks
        self._names = tuple(name for name in LANDMARKS if name in landmarks)
        self.markers = tuple(
            _bind_landmark(scene.model, opponent.binding.prefix, landmarks[name])
            for name in self._names
        )

    def capture(self) -> Pose2D | None:
        if not self.markers:
            return None
        model, data = self.scene.model, self.scene.plant(self.observer).data
        origin = data.site_xpos[self.lens]
        axes = data.site_xmat[self.lens].reshape(3, 3)
        points = {}
        hit = np.empty(1, dtype=np.int32)
        for name, (body, allowed, offset) in zip(self._names, self.markers):
            delta = data.xpos[body]-origin
            if any(offset):
                delta += data.xmat[body].reshape(3, 3) @ offset
            distance = float(np.linalg.norm(delta))
            if not 1e-6 < distance <= 14.:
                continue
            optical = point_camera_to_optical(axes.T @ delta)
            _, uv = optical_point_to_uv_calibrated_float(
                optical, *self.camera.image_size, *self.camera.intrinsics)
            if uv is None:
                continue
            depth = mujoco.mj_ray(model, data, origin, delta/distance, VISUAL, 1, self.head, hit)
            if (0 < depth <= distance+.01 and distance-depth <= .14
                    and model.geom_bodyid[hit[0]] in allowed):
                points[name] = (*uv, 1.)
        return Pose2D.from_detection(data.time, self.camera.image_size, points)
