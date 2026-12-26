"""Describe the virtual hardware exported by one compiled MuJoCo seat."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

import mujoco

from ..backends.mujoco.plant import validate_hardware_actuators
from ..robot.ros_driver import project_driver
from .geometric import VIRTUAL_CAMERA_NAME
from .observation import ACCEL_NAME

if TYPE_CHECKING:
    from ..backends.mujoco.plant import MujocoPlant

PD_COMMAND_FIELDS = ("q", "dq", "tau", "kp", "kd")
SERIAL_CMD_TYPE = 1
SERIAL_MOTOR_MODE = 1
SERIAL_MOTOR_WEIGHT = 1.0


def describe_hardware(
    plant: MujocoPlant, *,
    control_step_s: float,
    state_hz: float,
    observation_hz: float,
    rgbd_hz: float | None = None,
    rgbd_wall_clock: bool = False,
    motor_envelope: bool = False,
    referee_balance: bool = False,
) -> dict:
    """Read the compiled plant and the topic rates of a planned or running seat.

    Pass the effective control step, not the nominal requested step. A missing
    RGB-D frequency means that the seat produces no RGB-D frames. To describe
    RGB-D synchronized with observation instead, pass the observation rate.
    Topic directions are from the point of view of the seat's driver.
    """
    binding, model, profile = plant.binding, plant.model, plant.profile
    required_positive = (control_step_s, state_hz, float(model.opt.timestep))
    if (
        not all(math.isfinite(x) and x > 0 for x in required_positive)
        or not math.isfinite(observation_hz) or observation_hz < 0
        or (rgbd_hz is not None and (not math.isfinite(rgbd_hz) or rgbd_hz <= 0))
    ):
        raise ValueError("hardware description requires finite positive steps and enabled sampling rates")
    # A simulation-clock stream can publish at most once per integration step.
    physics_hz = 1.0 / float(model.opt.timestep)
    control_hz = 1.0 / control_step_s
    if not math.isfinite(physics_hz) or not math.isfinite(control_hz):
        raise ValueError("hardware description requires finite physics and control frequencies")
    for field, rate in (("state_hz", state_hz), ("observation_hz", observation_hz),
                        ("rgbd_hz", None if rgbd_wall_clock else rgbd_hz)):
        if rate and not math.isfinite(1.0 / rate):
            raise ValueError(f"{plant.robot_id}: {field} requires a finite sampling period")
        if rate is not None and rate > physics_hz and not math.isclose(rate, physics_hz, rel_tol=1e-12):
            raise ValueError(f"{plant.robot_id}: {field}={rate:g} exceeds physics_hz={physics_hz:g}")
    validate_hardware_actuators(model, binding, plant.robot_id)

    joints = []
    for i, (name, joint, actuator) in enumerate(
        zip(profile.actuator_names, binding.joint_ids, binding.actuator_ids)
    ):
        hinge = model.jnt_type[joint] == mujoco.mjtJoint.mjJNT_HINGE
        effort = model.actuator_ctrlrange[actuator].tolist()
        for limited, bounds in (
            (model.actuator_forcelimited[actuator], model.actuator_forcerange[actuator]),
            (model.jnt_actfrclimited[joint], model.jnt_actfrcrange[joint]),
        ):
            if limited:
                lo, hi = map(float, bounds)
                effort = [min(max(limit, lo), hi) for limit in effort]
        joints.append({
            "name": name, "type": "hinge" if hinge else "slide", "unit": "rad" if hinge else "m",
            "position_limits": model.jnt_range[joint].tolist() if model.jnt_limited[joint] else None,
            "effort_limits": effort,
            "default_position": float(profile.default_joint_positions[i]),
            "default_kp": float(profile.kp[i]), "default_kd": float(profile.kd[i]),
        })

    imu_site = profile.imu_site_name
    if imu_site is None:
        raise ValueError(f"{plant.robot_id}: virtual hardware requires an IMU site")
    accel = model.sensor(binding.prefix + ACCEL_NAME).id
    if (model.sensor_type[accel] != mujoco.mjtSensor.mjSENS_ACCELEROMETER
            or model.sensor_objtype[accel] != mujoco.mjtObj.mjOBJ_SITE
            or model.sensor_objid[accel] != model.site(binding.prefix + imu_site).id):
        raise ValueError(f"{plant.robot_id}: virtual accelerometer is not mounted on the IMU site")
    sensors = {
        "imu": {
            "frame": imu_site, "frequency_hz": float(state_hz), "clock": "simulation",
            "outputs": ["rpy", "quaternion", "gyro", "acc"],
        },
    }
    output_rates = {}
    if observation_hz > 0:
        output_rates["observation"] = {
            "frequency_hz": float(observation_hz),
            "clock": "simulation", "wire_type": "observation",
        }
    if rgbd_hz is not None:
        camera_rate = {
            "frequency_hz": float(rgbd_hz),
            "clock": "wall" if rgbd_wall_clock else "simulation",
            "wire_type": "camera",
        }
        output_rates["rgb8"] = dict(camera_rate, wire_field="rgb")
        output_rates["depth_f32"] = dict(camera_rate, wire_field="depth", unit="m", measure="optical_axis")
    if output_rates:
        camera_id = model.camera(binding.prefix + VIRTUAL_CAMERA_NAME).id
        width, height = map(int, model.cam_resolution[camera_id])
        if (width, height) != profile.camera.image_size:
            raise ValueError(f"{plant.robot_id}: compiled virtual camera resolution differs from its calibration")
        if rgbd_hz is not None:
            from .rgbd import validate_rgbd_size

            validate_rgbd_size((width, height))
        primary = next(iter(output_rates.values()))
        sensors["head_camera"] = {
            "frame": "optical", "width": width, "height": height,
            # This is the calibration actually published in observation/camera frames.
            "intrinsics": list(map(float, profile.camera.intrinsics)),
            "joint_names": list(profile.head_joints or ()),
            "outputs": list(output_rates), "output_rates": output_rates,
            "frequency_hz": primary["frequency_hz"], "clock": primary["clock"],
        }

    actuation = {
        "modes": ["joint_pd"], "mode_codes": {"joint_pd": SERIAL_MOTOR_MODE},
        "cmd_type": SERIAL_CMD_TYPE, "command_constants": {"weight": SERIAL_MOTOR_WEIGHT},
        "command_fields": [*PD_COMMAND_FIELDS, "mode", "weight"],
    }
    asset = plant.asset
    if motor_envelope:
        if asset.motor_envelope_factory is None:
            raise ValueError(f"{plant.robot_id}: the selected body has no motor envelope")
        actuation["motor_envelope"] = {"contract": asset.motor_envelope_contract, "curve": asset.motor_envelope_curve}
    if referee_balance:
        actuation["referee_balance_fields"] = ["permission_epoch", "restricted", "source_stamp_ns"]

    return project_driver({
        "schema_version": 1, "robot_id": plant.robot_id, "body_id": asset.key,
        "timing": {
            "physics_hz": physics_hz,
            "control_hz": control_hz, "state_hz": float(state_hz),
        },
        "joints": joints, "sensors": sensors, "actuation": actuation,
    }, asset.driver)
