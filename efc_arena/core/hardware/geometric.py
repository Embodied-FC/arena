"""Calibrated, occlusion-filtered observations for a virtual hardware endpoint."""

from __future__ import annotations

import math
from collections.abc import Iterable
from typing import Any

import mujoco
import numpy as np

from ..backends.mujoco.perception import camera_ray_occluded
from ..backends.mujoco.scene import MujocoScene
from ..robot.sensors.camera_projection import optical_point_to_uv_calibrated_float

VIRTUAL_CAMERA_NAME = "hardware_camera"
OPTICAL_TO_OPENGL = np.diag([1.0, -1.0, -1.0])
_FLU_TO_OPTICAL = np.array([[0., -1., 0.], [0., 0., -1.], [1., 0., 0.]])
_MIN_DEPTH_M = 0.05
_LINE_SAMPLE_SPACING_M = 0.10
_LINE_OCCLUSION_MARGIN_M = 0.005
_PLANE_EDGE_EPS_M = 1e-9
_IDENTITY_ROTATION = np.eye(3).ravel()
_PITCH_OCCLUDING_PLANES = ("turf_visual", "track", "concourse")


class GeometricObserver:
    """Observe the given forwarded physics frame through one robot's head camera.

    Source geometry is in world coordinates; the returned record contains only
    camera-local and ground-aligned robot-local values. Self localization is
    published separately by the hardware endpoint.
    """

    def __init__(
        self,
        scene: MujocoScene,
        robot_id: str,
        *,
        max_range_m: float = 16.0,
        field_lines: Iterable[tuple[Iterable[float], Iterable[float]]] = (),
        goal_posts: Iterable[tuple[float, float, float, float, float]] = (),
        field_marks: Iterable[tuple[float, float, float]] = (),
        paint_geom_ids: Iterable[int] = (),
    ) -> None:
        plant = scene.plant(robot_id)
        self.plant = plant
        self._model = scene.model
        self._root = plant.binding.root_body_id
        self._camera = mujoco.mj_name2id(
            self._model, mujoco.mjtObj.mjOBJ_CAMERA, plant.binding.prefix + VIRTUAL_CAMERA_NAME,
        )
        self._lens = plant.binding.camera_site_id
        if self._camera >= 0:
            self._lens_body = int(self._model.cam_bodyid[self._camera])
        else:
            self._lens_body = int(self._model.site_bodyid[self._lens])
        if not math.isfinite(max_range_m) or max_range_m <= _MIN_DEPTH_M:
            raise ValueError("camera range must be finite and greater than the near plane")
        self._range = float(max_range_m)
        self._image_size = plant.profile.camera.image_size
        self._intrinsics = plant.profile.camera.intrinsics
        self._ball = scene.ball_body_id
        if self._ball is not None:
            self._ball_radius = float(self._model.geom_size[self._model.body_geomadr[self._ball], 0])
        team = scene.team_of(robot_id)
        self._players = tuple(
            (scene.plant(spec.robot_id).binding.root_body_id,
             "Person" if spec.team_id == team else "Opponent", spec.robot_id)
            for spec in scene.robots if spec.robot_id != robot_id
        )
        lines = [_sample_segment(a, b) for a, b in field_lines]
        self._line_points = np.concatenate(lines) if lines else np.empty((0, 3))
        self._line_ids = np.repeat(np.arange(len(lines)), [len(line) for line in lines])
        self._posts = tuple(
            (_sample_segment((x, y, bottom), (x, y, top)), float(radius))
            for x, y, bottom, top, radius in goal_posts
        )
        self._marks = tuple((np.array([x, y, 0.0]), float(radius)) for x, y, radius in field_marks)
        # White paint is a plane overlay, even when the scene uses raised capsules to draw it.
        paint = frozenset(paint_geom_ids)
        self._ray_groups = mujoco.MjvOption().geomgroup.copy()
        for group in {int(self._model.geom_group[geom]) for geom in paint}:
            members = set(np.flatnonzero(self._model.geom_group == group))
            if members <= paint:
                self._ray_groups[group] = 0
        self._paint = frozenset(geom for geom in paint if self._ray_groups[self._model.geom_group[geom]])
        self._line_planes = self._find_line_planes()

    def __call__(self, data: mujoco.MjData, *, replay_visible_ids: list[str] | None = None) -> dict[str, Any]:
        """Sample detections; optionally collect referee-only associations outside the frame."""
        # Hardware scenes share the calibrated optical transform with RGB-D.
        # Scenes without the hardware camera use the model's existing lens site.
        if self._camera >= 0:
            lens_world = data.cam_xpos[self._camera]
            optical_from_world = OPTICAL_TO_OPENGL @ data.cam_xmat[self._camera].reshape(3, 3).T
        else:
            lens_world = data.site_xpos[self._lens]
            optical_from_world = _FLU_TO_OPTICAL @ data.site_xmat[self._lens].reshape(3, 3).T
        body_rotation = data.xmat[self._root].reshape(3, 3)
        yaw = math.atan2(body_rotation[1, 0], body_rotation[0, 0])
        c, s = math.cos(yaw), math.sin(yaw)
        robot_from_world = np.array([[c, s, 0.], [-s, c, 0.], [0., 0., 1.]])
        base_ground = data.xpos[self._root].copy()
        base_ground[2] = 0.0
        optical_to_robot = robot_from_world @ optical_from_world.T
        camera_robot = robot_from_world @ (lens_world - base_ground)
        camera_quat = np.empty(4, dtype=np.float64)
        mujoco.mju_mat2Quat(camera_quat, optical_to_robot.reshape(-1))
        width, height = self._image_size
        fx, fy, cx, cy = self._intrinsics
        objects: list[dict[str, Any]] = []

        def project(delta: np.ndarray, radius: float = 0.0):
            optical = optical_from_world @ delta
            if optical[2] <= _MIN_DEPTH_M or delta @ delta > self._range**2:
                return None
            _, uv = optical_point_to_uv_calibrated_float(
                optical, width, height, fx, fy, cx, cy, radius=radius,
            )
            return (optical, uv) if uv is not None else None

        def make_object(label: str, world: np.ndarray, projected, radius: float) -> dict[str, Any]:
            optical, uv = projected
            return {
                "label": label, "confidence": 1.0, "uv": list(uv),
                "box": _pixel_box((projected,), radius, self._image_size, self._intrinsics),
                "position_robot": (robot_from_world @ (world - base_ground)).tolist(),
                "position_cam": optical.tolist(),
            }

        def observe_point(label: str, world: np.ndarray, radius: float, target_root: int | None = None) -> bool:
            delta = world - lens_world
            projected = project(delta, radius)
            margin = radius + 0.02 if target_root is None else 0.0
            if projected is not None and not self._occluded(
                data, lens_world, delta, margin=margin, target_root=target_root,
            ):
                objects.append(make_object(label, world, projected, radius))
                return True
            return False

        if self._ball is not None:
            observe_point("Ball", data.xpos[self._ball], self._ball_radius, target_root=self._ball)
        for body, label, robot_id in self._players:
            visible = observe_point(label, data.xpos[body], 0.18, target_root=body)
            if visible and replay_visible_ids is not None:
                replay_visible_ids.append(robot_id)
        for world, radius in self._marks:
            observe_point("PenaltyPoint", world, radius)
        for points, radius in self._posts:
            visible = []
            for world in points:
                delta = world - lens_world
                projected = project(delta, radius)
                if projected is not None and not self._occluded(
                    data, lens_world, delta, margin=2.0 * radius,
                ):
                    visible.append((world, projected))
            if visible:
                world, projected = visible[len(visible) // 2]
                post = make_object("Goalpost", world, projected, radius)
                post["box"] = _pixel_box(
                    (p for _, p in visible), radius, self._image_size, self._intrinsics,
                )
                objects.append(post)

        lines_robot, lines_uv = self._visible_lines(
            data, lens_world, optical_from_world, base_ground, robot_from_world,
        )
        # Screen order avoids carrying the scene's robot roster order onto the wire.
        objects.sort(key=lambda item: (item["uv"][0], item["uv"][1], item["label"]))
        return {
            "width": width, "height": height,
            "k": [fx, 0.0, cx, 0.0, fy, cy, 0.0, 0.0, 1.0],
            "max_range_m": self._range,
            "camera_pos_footprint": camera_robot.tolist(),
            "camera_quat_footprint": camera_quat.tolist(),
            "objects": objects, "lines_robot": lines_robot, "lines_uv": lines_uv,
            "corners_robot": self._ground_corners(camera_robot, optical_to_robot),
        }

    def _occluded(
        self, data: mujoco.MjData, origin: np.ndarray, delta: np.ndarray, *,
        margin: float, target_root: int | None = None,
    ) -> bool:
        return camera_ray_occluded(
            self._model, data, None, origin, delta, float(np.linalg.norm(delta)), margin,
            target_root=target_root, ignored_geoms=self._paint, geom_groups=self._ray_groups,
            excluded_body=self._lens_body,
        )

    def _visible_lines(self, data, lens, optical_from_world, base_ground, robot_from_world):
        width, height = self._image_size
        fx, fy, cx, cy = self._intrinsics
        deltas = self._line_points - lens
        optical = deltas @ optical_from_world.T
        depth = optical[:, 2]
        distance_sq = np.einsum("ij,ij->i", deltas, deltas)
        indices = np.flatnonzero(
            (depth > _MIN_DEPTH_M) & (distance_sq <= self._range**2)
            & (fx * optical[:, 0] >= -cx * depth)
            & (fx * optical[:, 0] <= (width - 1 - cx) * depth)
            & (fy * optical[:, 1] >= -cy * depth)
            & (fy * optical[:, 1] <= (height - 1 - cy) * depth)
        )
        if len(indices) < 2:
            return [], []
        distances = np.sqrt(distance_sq[indices])
        directions = deltas[indices] / distances[:, None]
        blocked = self._plane_blocked_line_rays(data, lens, directions, distances)
        if blocked is not None and np.any(blocked):
            keep = ~blocked
            indices, directions, distances = indices[keep], directions[keep], distances[keep]
            if len(indices) < 2:
                return [], []
        hits = np.empty(len(indices), dtype=np.float64)
        geom_ids = np.empty(len(indices), dtype=np.int32)
        mujoco.mj_multiRay(
            self._model, data, lens, directions.reshape(-1), self._ray_groups, True,
            self._lens_body, geom_ids, hits, None, len(indices), self._range,
        )
        visible = (hits < 0.0) | (hits >= distances - _LINE_OCCLUSION_MARGIN_M)
        if self._paint:
            # For custom models with mixed paint/obstacle groups skip paint on just those rays.
            for i, geom in enumerate(geom_ids):
                if not visible[i] and geom in self._paint:
                    visible[i] = not self._occluded(
                        data, lens, deltas[indices[i]], margin=_LINE_OCCLUSION_MARGIN_M,
                    )
        indices = indices[visible]
        # Never join samples separated by occlusion, frustum clipping, or a change of source line.
        breaks = np.flatnonzero(
            (np.diff(indices) != 1) | (np.diff(self._line_ids[indices]) != 0)
        ) + 1
        endpoints = np.array(
            [index for run in np.split(indices, breaks) if len(run) > 1 for index in (run[0], run[-1])],
            dtype=np.intp,
        )
        xy = (self._line_points[endpoints] - base_ground) @ robot_from_world.T
        uv = optical[endpoints, :2] / depth[endpoints, None] * [fx, fy] + [cx, cy]
        return xy[:, :2].ravel().tolist(), np.clip(uv, 0, [width - 1, height - 1]).ravel().tolist()

    def _find_line_planes(self) -> tuple[int, ...]:
        # The proof below relies on MuJoCo 4.1.0's mju_multiRayPrepare/mju_singleRay.
        if mujoco.mj_version() != 4_001_000 or self._paint or self._lens_body == 0:
            return ()
        model = self._model
        return tuple(
            geom for name in _PITCH_OCCLUDING_PLANES
            if (geom := mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_GEOM, name)) >= 0
            and model.geom_type[geom] == mujoco.mjtGeom.mjGEOM_PLANE
            and model.geom_bodyid[geom] == 0 and model.geom_rbound[geom] == 0
        )

    def _plane_blocked_line_rays(self, data, lens, directions, distances) -> np.ndarray | None:
        """Find definitely blocked rays before asking MuJoCo about the remainder."""
        if not self._line_planes:
            return None
        model = self._model
        world_bvh = int(model.body_bvhadr[0])
        if world_bvh >= 0:
            center, size = model.bvh_aabb[world_bvh].reshape(2, 3)
            offset = lens - (data.ximat[0].reshape(3, 3) @ center + data.xipos[0])
            if not (offset @ offset < 0.25 * (size @ size)):
                return None

        eps = _PLANE_EDGE_EPS_M
        blocked = np.zeros(len(directions), dtype=bool)
        limit = distances - _LINE_OCCLUSION_MARGIN_M - eps
        vx, vy, vz = directions.T
        facing = vz < -1e-10
        for geom in self._line_planes:
            group = max(0, min(len(self._ray_groups) - 1, int(model.geom_group[geom])))
            mat = int(model.geom_matid[geom])
            alpha = model.mat_rgba[mat, 3] if mat >= 0 else model.geom_rgba[geom, 3]
            if not self._ray_groups[group] or alpha == 0 or not np.array_equal(
                data.geom_xmat[geom], _IDENTITY_ROTATION,
            ):
                continue
            origin = lens - data.geom_xpos[geom]
            if not origin[2] > eps:
                continue
            if world_bvh >= 0:
                # The origin is inside the world BVH sphere (checked above). Within
                # the plane AABB's XY interior, the two rear corners span > pi in
                # azimuth, so MuJoCo disables its angular cull for this plane.
                box_center, box_size = model.geom_aabb[geom].reshape(2, 3)
                if not np.all(np.abs(origin[:2] - box_center[:2]) < 0.5 * box_size[:2]):
                    continue
            hit = np.divide(-origin[2], vz, out=np.zeros_like(vz), where=facing)
            sx, sy, _ = model.geom_size[geom]
            blocked |= (
                facing & (hit > eps) & (hit < limit)
                & ((sx <= 0) | (np.abs(origin[0] + hit * vx) < sx - eps))
                & ((sy <= 0) | (np.abs(origin[1] + hit * vy) < sy - eps))
            )
        return blocked

    def _ground_corners(self, camera: np.ndarray, optical_to_robot: np.ndarray) -> list[float]:
        width, height = self._image_size
        fx, fy, cx, cy = self._intrinsics
        pixels = np.array([[0., 0.], [width - 1, 0.], [width - 1, height - 1], [0., height - 1]])
        optical = np.column_stack(((pixels - [cx, cy]) / [fx, fy], np.ones(4)))
        rays = optical @ optical_to_robot.T
        if camera[2] <= 0.0 or camera[2] >= self._range or np.all(rays[:, 2] >= 0.0):
            return []
        ground_range = math.sqrt(self._range**2 - camera[2]**2)
        corners = []
        for ray in rays:
            horizontal = math.hypot(*ray[:2])
            # A ray above the horizon reaches the view's ground-range cap, not a point behind it.
            ground_intersection = camera[2] * horizontal / -ray[2] if ray[2] < 0.0 else ground_range
            span = min(ground_intersection, ground_range)
            xy = camera[:2] + ray[:2] * (span / max(horizontal, 1e-9))
            corners.extend(xy.tolist())
        return corners


def _sample_segment(a: Iterable[float], b: Iterable[float]) -> np.ndarray:
    start, end = np.asarray(tuple(a)), np.asarray(tuple(b))
    steps = max(1, math.ceil(float(np.linalg.norm(end - start)) / _LINE_SAMPLE_SPACING_M))
    return np.linspace(start, end, steps + 1)


def _pixel_box(projected, radius: float, size, intrinsics) -> list[int]:
    width, height = size
    fx, fy, cx, cy = intrinsics
    boxes = []
    for point, _ in projected:
        depth = point[2]
        u, v = cx + fx * point[0] / depth, cy + fy * point[1] / depth
        rx, ry = fx * radius / depth, fy * radius / depth
        boxes.append((u - rx, v - ry, u + rx, v + ry))
    x0, y0, x1, y1 = zip(*boxes)
    return [
        max(0, min(width - 1, math.floor(min(x0)))),
        max(0, min(height - 1, math.floor(min(y0)))),
        max(0, min(width - 1, math.ceil(max(x1)))),
        max(0, min(height - 1, math.ceil(max(y1)))),
    ]
