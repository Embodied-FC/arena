"""Synthetic 2-D T2 pose estimates. Only camera pixels and confidence leave the sensor."""

from __future__ import annotations

import mujoco
import numpy as np

from robocup_core.backends.mujoco.scene import MujocoScene
from robocup_core.contracts.leg_pose import LANDMARKS, LegPose
from robocup_core.robot.sensors.camera_projection import (
    optical_point_to_uv_calibrated_float, point_camera_to_optical,
)


# Exclude the collision proxies, not the observing player's arms or the ball.
VISUAL = np.array([1, 1, 1, 0, 1, 1], dtype=np.uint8)


class LegCamera:
    """One observer/target pair. Association is supplied by the caller."""

    def __init__(self, scene: MujocoScene, observer: str, target: str):
        self.scene = scene
        self.observer = observer
        eye = scene.plant(observer)
        self.camera = eye.profile.camera
        self.lens = eye.binding.camera_site_id
        self.head = eye.binding.head_body_id
        opponent = scene.plant(target).binding
        self.markers = []
        for name in LANDMARKS:
            side, joint = name.split("_")
            link = dict(shoulder="shoulder_roll", hip="hip_roll", knee="knee_pitch",
                        ankle="ankle_roll", toe="ankle_roll")[joint]
            body = scene.model.body(f"{opponent.prefix}{side}_{link}_link").id
            # Articulation centres are inside the shell shared by adjacent links.
            allowed = {body}
            if joint != "toe":
                parent = int(scene.model.body_parentid[body])
                allowed.add(parent)
                if joint == "ankle":
                    allowed.add(int(scene.model.body_parentid[parent]))
            self.markers.append((body, allowed, joint == "toe"))

    def capture(self) -> LegPose:
        model, data = self.scene.model, self.scene.plant(self.observer).data
        origin = data.site_xpos[self.lens]
        axes = data.site_xmat[self.lens].reshape(3, 3)
        points = {}
        hit = np.empty(1, dtype=np.int32)
        for name, (body, allowed, toe) in zip(LANDMARKS, self.markers):
            delta = data.xpos[body]-origin
            if toe:
                delta += data.xmat[body].reshape(3, 3) @ (.105, 0., -.028)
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
        return LegPose.from_detection(data.time, self.camera.image_size, points)
