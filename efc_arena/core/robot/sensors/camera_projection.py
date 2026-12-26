"""Camera calibration and projection math shared by sensors and bridges."""

from __future__ import annotations

import math
from typing import Optional, Tuple

import numpy as np


OPTICAL_FRAME_ROTATION = np.array([0.5, 0.5, 0.5, 0.5], dtype=np.float32)


def rotation_matrix_to_quat_xyzw(rotation: np.ndarray) -> np.ndarray:
    """Convert a proper 3x3 rotation matrix to a normalized xyzw quaternion."""
    matrix = np.asarray(rotation, dtype=np.float64)
    if matrix.shape != (3, 3):
        raise ValueError("rotation must be 3x3")
    trace = float(np.trace(matrix))
    if trace > 0.0:
        scale = 0.5 / math.sqrt(trace + 1.0)
        w = 0.25 / scale
        x = (matrix[2, 1] - matrix[1, 2]) * scale
        y = (matrix[0, 2] - matrix[2, 0]) * scale
        z = (matrix[1, 0] - matrix[0, 1]) * scale
    else:
        index = int(np.argmax(np.diag(matrix)))
        if index == 0:
            scale = 2.0 * math.sqrt(max(1e-12, 1.0 + matrix[0, 0] - matrix[1, 1] - matrix[2, 2]))
            w = (matrix[2, 1] - matrix[1, 2]) / scale
            x = 0.25 * scale
            y = (matrix[0, 1] + matrix[1, 0]) / scale
            z = (matrix[0, 2] + matrix[2, 0]) / scale
        elif index == 1:
            scale = 2.0 * math.sqrt(max(1e-12, 1.0 + matrix[1, 1] - matrix[0, 0] - matrix[2, 2]))
            w = (matrix[0, 2] - matrix[2, 0]) / scale
            x = (matrix[0, 1] + matrix[1, 0]) / scale
            y = 0.25 * scale
            z = (matrix[1, 2] + matrix[2, 1]) / scale
        else:
            scale = 2.0 * math.sqrt(max(1e-12, 1.0 + matrix[2, 2] - matrix[0, 0] - matrix[1, 1]))
            w = (matrix[1, 0] - matrix[0, 1]) / scale
            x = (matrix[0, 2] + matrix[2, 0]) / scale
            y = (matrix[1, 2] + matrix[2, 1]) / scale
            z = 0.25 * scale
    result = np.asarray([x, y, z, w], dtype=np.float32)
    return result / max(1e-12, float(np.linalg.norm(result)))


def calibrated_camera_pose_from_head(
    head_pos_robot: np.ndarray,
    head_quat_robot: np.ndarray,
    optical_to_head: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Return the MuJoCo-style camera-mount pose from the brain camera extrinsic.

    The brain publishes ``head_pose`` and then applies its vision config's
    optical-to-head transform.  This helper derives the equivalent mount pose
    so simulator image projection and the brain's pixel back-projection share
    exactly that calibration.
    """
    extrinsic = np.asarray(optical_to_head, dtype=np.float64)
    if extrinsic.shape != (4, 4):
        raise ValueError("optical_to_head must be 4x4")
    mount_to_head = extrinsic[:3, :3] @ np.array(
        [[0.0, -1.0, 0.0], [0.0, 0.0, -1.0], [1.0, 0.0, 0.0]], dtype=np.float64
    )
    mount_pos_robot = np.asarray(head_pos_robot, dtype=np.float32) + quat_rotate(
        np.asarray(head_quat_robot, dtype=np.float32),
        np.asarray(extrinsic[:3, 3], dtype=np.float32),
    )
    mount_quat_robot = quat_mul(
        np.asarray(head_quat_robot, dtype=np.float32),
        rotation_matrix_to_quat_xyzw(mount_to_head),
    )
    return mount_pos_robot.astype(np.float32), mount_quat_robot.astype(np.float32)


def quat_mul(q1: np.ndarray, q2: np.ndarray) -> np.ndarray:
    x1, y1, z1, w1 = q1
    x2, y2, z2, w2 = q2
    return np.array(
        [
            w1 * x2 + x1 * w2 + y1 * z2 - z1 * y2,
            w1 * y2 - x1 * z2 + y1 * w2 + z1 * x2,
            w1 * z2 + x1 * y2 - y1 * x2 + z1 * w2,
            w1 * w2 - x1 * x2 - y1 * y2 - z1 * z2,
        ],
        dtype=np.float32,
    )


def quat_conjugate(q: np.ndarray) -> np.ndarray:
    return np.array([-q[0], -q[1], -q[2], q[3]], dtype=np.float32)


def quat_rotate(q: np.ndarray, v: np.ndarray) -> np.ndarray:
    q_w = q[-1]
    q_vec = q[:3]
    a = v * (2.0 * q_w**2 - 1.0)
    b = np.cross(q_vec, v) * (q_w * 2.0)
    c = q_vec * (np.dot(q_vec, v) * 2.0)
    return a + b + c


def quat_rotate_inverse(q: np.ndarray, v: np.ndarray) -> np.ndarray:
    return quat_rotate(quat_conjugate(q), v)


def point_robot_to_camera_frame(point_robot: np.ndarray, camera_pos_robot: np.ndarray, camera_quat_robot: np.ndarray) -> np.ndarray:
    return quat_rotate_inverse(camera_quat_robot, point_robot - camera_pos_robot)


def point_camera_to_optical(point_camera: np.ndarray) -> np.ndarray:
    # MuJoCo camera site axes are x-forward / y-left / z-up. ROS optical uses
    # x-right / y-down / z-forward, so both lateral and vertical axes flip sign.
    return np.array([-float(point_camera[1]), -float(point_camera[2]), float(point_camera[0])], dtype=np.float32)


def point_optical_to_camera(point_optical: np.ndarray) -> np.ndarray:
    return np.array([float(point_optical[2]), -float(point_optical[0]), -float(point_optical[1])], dtype=np.float32)


def point_robot_to_optical(point_robot: np.ndarray, camera_pos_robot: np.ndarray, camera_quat_robot: np.ndarray) -> np.ndarray:
    return point_camera_to_optical(point_robot_to_camera_frame(point_robot, camera_pos_robot, camera_quat_robot))


def pose_world_to_ground_aligned_robot(
    base_pos_world: np.ndarray,
    base_yaw_world: float,
    pose_pos_world: np.ndarray,
    pose_quat_world: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Express a world pose in the robot's yaw-aligned, ground-origin frame.

    This matches booster_motion's ``/head_pose`` convention: x/y are relative
    to the robot and yaw is removed, while world vertical height and body
    roll/pitch remain observable.
    """
    half_yaw = -0.5 * float(base_yaw_world)
    world_to_robot_yaw = np.array(
        [0.0, 0.0, math.sin(half_yaw), math.cos(half_yaw)],
        dtype=np.float32,
    )
    ground_origin_world = np.array(
        [float(base_pos_world[0]), float(base_pos_world[1]), 0.0],
        dtype=np.float32,
    )
    pos_robot = quat_rotate(world_to_robot_yaw, np.asarray(pose_pos_world, dtype=np.float32) - ground_origin_world)
    quat_robot = quat_mul(world_to_robot_yaw, np.asarray(pose_quat_world, dtype=np.float32))
    return pos_robot.astype(np.float32), quat_robot.astype(np.float32)


def optical_point_to_uv(
    point_optical: np.ndarray,
    width: int,
    height: int,
    hfov: float,
    vfov: float,
    radius: float = 0.0,
) -> tuple[bool, Optional[Tuple[int, int]]]:
    radius = max(0.0, float(radius))
    depth = float(point_optical[2])
    if depth + radius <= 0.05:
        return False, None
    x = float(point_optical[0])
    y = float(point_optical[1])
    yaw = math.atan2(x, depth)
    pitch = math.atan2(y, depth)
    horizontal_range = math.hypot(x, depth)
    vertical_range = math.hypot(y, depth)
    yaw_margin = math.asin(min(1.0, radius / max(1e-6, horizontal_range))) if radius > 0.0 else 0.0
    pitch_margin = math.asin(min(1.0, radius / max(1e-6, vertical_range))) if radius > 0.0 else 0.0
    if abs(yaw) > hfov / 2.0 + yaw_margin or abs(pitch) > vfov / 2.0 + pitch_margin:
        return False, None
    clamped_yaw = max(-hfov / 2.0, min(hfov / 2.0, yaw))
    clamped_pitch = max(-vfov / 2.0, min(vfov / 2.0, pitch))
    u = width / 2.0 + math.tan(clamped_yaw) / math.tan(hfov / 2.0) * (width / 2.0)
    v = height / 2.0 + math.tan(clamped_pitch) / math.tan(vfov / 2.0) * (height / 2.0)
    u = int(max(0, min(width - 1, u)))
    v = int(max(0, min(height - 1, v)))
    return True, (u, v)


def optical_point_to_uv_calibrated(
    point_optical: np.ndarray,
    width: int,
    height: int,
    fx: float,
    fy: float,
    cx: float,
    cy: float,
    radius: float = 0.0,
) -> tuple[bool, Optional[Tuple[int, int]]]:
    """Project with calibrated intrinsics, including asymmetric principal points."""
    visible, uv = optical_point_to_uv_calibrated_float(
        point_optical, width, height, fx, fy, cx, cy, radius=radius
    )
    if not visible or uv is None:
        return False, None
    return True, (int(uv[0]), int(uv[1]))


def optical_point_to_uv_calibrated_float(
    point_optical: np.ndarray,
    width: int,
    height: int,
    fx: float,
    fy: float,
    cx: float,
    cy: float,
    radius: float = 0.0,
) -> tuple[bool, Optional[Tuple[float, float]]]:
    """Project with calibrated intrinsics while preserving subpixel coordinates."""
    if width <= 1 or height <= 1 or fx <= 0.0 or fy <= 0.0:
        raise ValueError("invalid calibrated camera intrinsics")
    radius = max(0.0, float(radius))
    x, y, depth = (float(value) for value in point_optical)
    if depth + radius <= 0.05:
        return False, None
    yaw = math.atan2(x, depth)
    pitch = math.atan2(y, depth)
    yaw_margin = math.asin(min(1.0, radius / max(1e-6, math.hypot(x, depth)))) if radius else 0.0
    pitch_margin = math.asin(min(1.0, radius / max(1e-6, math.hypot(y, depth)))) if radius else 0.0
    left_angle = math.atan2(-float(cx), float(fx))
    right_angle = math.atan2(float(width - 1) - float(cx), float(fx))
    top_angle = math.atan2(-float(cy), float(fy))
    bottom_angle = math.atan2(float(height - 1) - float(cy), float(fy))
    if not (
        left_angle - yaw_margin <= yaw <= right_angle + yaw_margin
        and top_angle - pitch_margin <= pitch <= bottom_angle + pitch_margin
    ):
        return False, None
    projection_depth = max(1e-6, depth)
    u = float(cx) + float(fx) * x / projection_depth
    v = float(cy) + float(fy) * y / projection_depth
    return True, (
        max(0.0, min(float(width - 1), u)),
        max(0.0, min(float(height - 1), v)),
    )


def calibrated_uv_to_ground_robot(
    uv: tuple[float, float],
    camera_pos_robot: np.ndarray,
    camera_quat_robot: np.ndarray,
    fx: float,
    fy: float,
    cx: float,
    cy: float,
) -> Optional[np.ndarray]:
    """Back-project a calibrated image pixel onto the robot-frame ground plane."""
    if fx <= 0.0 or fy <= 0.0:
        raise ValueError("invalid calibrated camera intrinsics")
    ray_optical = np.array(
        [(float(uv[0]) - cx) / fx, (float(uv[1]) - cy) / fy, 1.0],
        dtype=np.float32,
    )
    ray_camera = point_optical_to_camera(ray_optical)
    ray_robot = quat_rotate(camera_quat_robot, ray_camera)
    if float(ray_robot[2]) >= -1e-6:
        return None
    distance = -float(camera_pos_robot[2]) / float(ray_robot[2])
    if distance <= 0.0:
        return None
    point_robot = np.asarray(camera_pos_robot, dtype=np.float32) + ray_robot * distance
    point_robot[2] = 0.0
    return point_robot.astype(np.float32)


def project_sphere_robot_to_calibrated_image(
    center_robot: np.ndarray,
    camera_pos_robot: np.ndarray,
    camera_quat_robot: np.ndarray,
    width: int,
    height: int,
    fx: float,
    fy: float,
    cx: float,
    cy: float,
    *,
    radius: float,
    hidden: bool = False,
    max_distance: Optional[float] = None,
) -> tuple[bool, Optional[Tuple[int, int]], np.ndarray]:
    point_optical = point_robot_to_optical(
        np.asarray(center_robot, dtype=np.float32), camera_pos_robot, camera_quat_robot
    )
    if hidden:
        return False, None, point_optical
    if max_distance is not None:
        max_distance = float(max_distance)
        if not math.isfinite(max_distance) or max_distance <= 0.0:
            raise ValueError("max_distance must be finite and positive")
        if float(np.linalg.norm(point_optical)) > max_distance:
            return False, None, point_optical
    visible, uv = optical_point_to_uv_calibrated(
        point_optical, width, height, fx, fy, cx, cy, radius=radius
    )
    return visible, uv, point_optical


def project_sphere_robot_to_image(
    center_robot: np.ndarray,
    camera_pos_robot: np.ndarray,
    camera_quat_robot: np.ndarray,
    width: int,
    height: int,
    hfov: float,
    vfov: float,
    *,
    radius: float,
    hidden: bool = False,
) -> tuple[bool, Optional[Tuple[int, int]], np.ndarray]:
    """Project a sphere while keeping its center height independent of its radius."""
    point_optical = point_robot_to_optical(
        np.asarray(center_robot, dtype=np.float32),
        camera_pos_robot,
        camera_quat_robot,
    )
    if hidden:
        return False, None, point_optical
    visible, uv = optical_point_to_uv(
        point_optical,
        width,
        height,
        hfov,
        vfov,
        radius=radius,
    )
    return visible, uv, point_optical


def optical_ray_from_angles(yaw: float, pitch: float) -> np.ndarray:
    ray_optical = np.array([math.tan(yaw), math.tan(pitch), 1.0], dtype=np.float32)
    norm = max(1e-6, float(np.linalg.norm(ray_optical)))
    return ray_optical / norm
