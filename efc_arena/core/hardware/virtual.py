"""Serve one MuJoCo robot's sensors and serial joint commands over TCP."""

from __future__ import annotations

import math
import ssl
import time
from collections import Counter, OrderedDict
from typing import TYPE_CHECKING, Any, Callable, Mapping

import mujoco
import numpy as np

from ..contracts import JointTarget
from ..contracts.control import COMMAND_TIMEOUT_S
from .descriptor import PD_COMMAND_FIELDS, SERIAL_CMD_TYPE, SERIAL_MOTOR_MODE, SERIAL_MOTOR_WEIGHT
from .geometric import OPTICAL_TO_OPENGL, VIRTUAL_CAMERA_NAME, GeometricObserver
from .observation import (
    ACCEL_NAME, DEFAULT_OBSERVATION_HZ, SIM_CLOCK_ORIGIN_NS, SamplingCadence, SeatSensorFrames,
)
from .transport import MAX_COMMAND_BYTES, VERSION, HardwareLink

if TYPE_CHECKING:
    from concurrent.futures import Future

    from ..backends.mujoco.plant import MujocoPlant
    from ..backends.mujoco.scene import SceneRobotSpec
    from .observation_pipeline import ObservationPipeline
    from .rgbd import SharedRgbdRenderer
    from .transport import HardwareSendWorker

UINT64_MAX = (1 << 64) - 1
_FALL_UPRIGHT_COS = 0.55
_RESTRICTED_ROOT_SETTLE_S = 2.0
_REMOVAL_SOURCE_MAX_AGE_S = 0.2
_REMOVAL_SOURCE_LIMIT = 64
_REMOVAL_COOLDOWN_S = 0.5
_REMOVAL_FIELDS = frozenset(("type", "version", "generation", "removal_epoch", "source_stamp_ns"))
_GET_UP_PROGRESS_FIELDS = _REMOVAL_FIELDS | {"attempt_seq"}
_GET_UP_PROGRESS_COOLDOWN_S = 0.05
_GET_UP_PROGRESS_LEASE_S = 0.40


class _StaleGeneration(ValueError):
    pass


class _StalePermissionFrame(ValueError):
    pass


def configure_virtual_hardware(spec: mujoco.MjSpec, robot: SceneRobotSpec) -> None:
    """Attach virtual sensors at the calibrated camera and IMU locations."""
    profile = robot.asset.profile
    if profile.imu_site_name is None:
        raise ValueError(f"{profile.key}: virtual hardware requires an IMU site in the robot profile")
    if spec.site(profile.imu_site_name) is None:
        raise ValueError(f"{profile.key}: virtual hardware IMU site {profile.imu_site_name!r} is missing")
    configure_geometric_camera(spec, robot)
    spec.add_sensor(
        name=ACCEL_NAME, type=mujoco.mjtSensor.mjSENS_ACCELEROMETER,
        objtype=mujoco.mjtObj.mjOBJ_SITE, objname=profile.imu_site_name,
    )


def configure_geometric_camera(spec: mujoco.MjSpec, robot: SceneRobotSpec) -> None:
    """Attach the calibrated camera without requiring a hardware IMU site."""
    profile = robot.asset.profile
    calibration = profile.camera
    mount = spec.body(calibration.parent_body_name)
    if mount is None:
        raise ValueError(f"{profile.key}: calibrated camera body {calibration.parent_body_name!r} is missing")
    extrinsic = np.asarray(calibration.optical_to_head, dtype=np.float64)
    gl_to_head = extrinsic[:3, :3] @ OPTICAL_TO_OPENGL
    quat = np.empty(4, dtype=np.float64)
    mujoco.mju_mat2Quat(quat, gl_to_head.reshape(-1))
    width, height = calibration.image_size
    fx, fy, cx, cy = calibration.intrinsics
    mount.add_camera(
        name=VIRTUAL_CAMERA_NAME, pos=extrinsic[:3, 3], quat=quat,
        resolution=[width, height], sensor_size=[width * 1e-5, height * 1e-5],
        focal_pixel=[fx, fy], principal_pixel=[cx - width / 2, height / 2 - cy],
    )


class VirtualHardware:
    """Sample one built plant and apply serial LowCmd without running a skill pack.

    With an observer, the robot gets geometric observations and its own pose.
    RGB-D requires the match's shared renderer. It samples on a wall clock
    independent of observations and preserves the sensor's simulation stamp.
    Pass the scene's ``forwarded_sensor_data`` to share the forwarded state
    with other robots. Observers and renderers must only read the borrowed data.
    The shared renderer's ``capture_batch`` gives all seats the same wall clock
    and commits their cameras together after the sensor pass.
    An optional observation pipeline runs position-only observers off-thread
    and synchronizes their messages before this robot publishes a newer sample.
    Set ``observation_data`` to sample positions directly from the live physics
    data; otherwise the optional ``sensor_data`` provider supplies positions.
    With ``observation_match_generation``, retain the latest live geometric
    frame and the Arena generation at its capture, separately from the wire.
    To expose voluntary removal, bind ``request_removal`` to this robot and
    supply the current match generation, or ``None`` when requests are closed,
    through ``removal_match_generation``. Both callbacks run on the simulator thread.
    Set ``recovery_attempts`` to accept separate get-up progress on the same lane.
    Call ``before_step`` and ``after_step`` around physics, or ``warmup`` while
    physics is paused, then ``close`` on that same thread.
    """

    def __init__(
        self, plant: MujocoPlant, *, host: str = "127.0.0.1", port: int = 0,
        state_hz: float = 100.0, camera_hz: float = DEFAULT_OBSERVATION_HZ,
        command_timeout_s: float = COMMAND_TIMEOUT_S,
        observation_phase_s: float = 0.0,
        team_id: int = 1,
        motor_envelope: bool = False,
        referee_balance: bool = False,
        rgbd: bool = False,
        rgbd_hz: float | None = None,
        rgbd_phase_s: float = 0.0,
        rgbd_renderer: SharedRgbdRenderer | None = None,
        observer: Callable[[mujoco.MjData], Mapping[str, Any]] | None = None,
        sensor_data: Callable[[], mujoco.MjData] | None = None,
        observation_pipeline: ObservationPipeline | None = None,
        observation_data: Callable[[], mujoco.MjData] | None = None,
        observation_match_generation: Callable[[], int] | None = None,
        blue_defends: Callable[[], str] | None = None,
        send_worker: HardwareSendWorker | None = None,
        request_removal: Callable[[], bool] | None = None,
        removal_match_generation: Callable[[], int | None] | None = None,
        recovery_attempts: bool = False,
        command_clock: Callable[[], float] | None = None,
        tls_context: ssl.SSLContext | None = None,
        client_cert_sha256: bytes | None = None,
    ) -> None:
        from ..backends.mujoco.plant import validate_hardware_actuators

        if (
            not all(map(math.isfinite, (state_hz, camera_hz, command_timeout_s)))
            or state_hz <= 0 or camera_hz < 0 or command_timeout_s <= 0
        ):
            raise ValueError("state rate and timeout must be positive; camera rate must be nonnegative")
        if not math.isfinite(observation_phase_s) or observation_phase_s < 0:
            raise ValueError("observation phase must be finite and nonnegative")
        if camera_hz > 0 and observation_phase_s >= 1.0 / camera_hz:
            raise ValueError("observation phase must be inside one sampling period")
        if isinstance(observer, GeometricObserver) and observer.plant is not plant:
            raise ValueError("camera and motor interface must belong to the same robot")
        if camera_hz > 0 and observer is None:
            raise ValueError("geometric perception requires a robot observer")
        if rgbd:
            if rgbd_renderer is None or rgbd_hz is None:
                raise ValueError("RGB-D requires a shared renderer and an independent cadence")
            if not math.isfinite(rgbd_hz) or rgbd_hz <= 0:
                raise ValueError("RGB-D rate must be finite and positive")
            if not math.isfinite(rgbd_phase_s) or not 0 <= rgbd_phase_s < 1.0 / rgbd_hz:
                raise ValueError("RGB-D phase must be inside one sampling period")
        if type(team_id) is not int or team_id not in (1, 2):
            raise ValueError("hardware endpoint team_id must be 1 (blue) or 2 (red)")
        if type(motor_envelope) is not bool:
            raise ValueError("motor_envelope must be a boolean")
        if type(referee_balance) is not bool:
            raise ValueError("referee_balance must be a boolean")
        if referee_balance and plant.asset.motor_envelope_factory is not None and not motor_envelope:
            raise ValueError("referee_balance requires the motor envelope declared by this robot")
        if (request_removal is None) != (removal_match_generation is None):
            raise ValueError("removal requires a robot callback and live match generation provider")
        if recovery_attempts and request_removal is None:
            raise ValueError("get-up progress requires a live removal lane")
        self._request_removal = request_removal
        self._command_clock = command_clock if command_clock is not None else lambda: time.monotonic()
        self._removal_match_generation = removal_match_generation
        self._recovery_attempts = recovery_attempts
        self._removal_context: tuple[int, int, int] | None = None
        self._removal_epoch = 0
        self._removal_sources: OrderedDict[int, float] = OrderedDict()
        self._last_removal_source = -1
        self._next_removal_attempt = -math.inf
        self._removal_requests: Counter[str] = Counter()
        self._get_up_progress_records: Counter[str] = Counter()
        self._get_up_progress_at = -math.inf
        self._get_up_progress_source = -1
        self._get_up_attempt_seq = 0
        self._next_get_up_progress = -math.inf
        self._plant = plant
        self._model = plant.model
        if observation_pipeline is not None:
            observation_pipeline.validate_model(self._model)
        if observation_data is not None and observation_pipeline is None:
            raise ValueError("observation_data requires an observation pipeline")
        self._observation_pipeline = observation_pipeline
        self._observation_data = observation_data
        self._observation_match_generation = observation_match_generation
        self._blue_defends = blue_defends
        self._pending_observation: tuple[Future[dict[str, Any]], int, float, int | None] | None = None
        self._published_observation: tuple[int, int, dict[str, Any]] | None = None
        self._observation_submitted = 0
        self._observation_disconnected = 0
        self._observation_waits = 0
        self._observation_wait_s = 0.0
        self._observation_max_wait_s = 0.0
        self._observation_max_latency_s = 0.0
        if rgbd:
            from .rgbd import validate_rgbd_size

            validate_rgbd_size(plant.profile.camera.image_size)
            rgbd_renderer.validate_camera_model(self._model, plant.profile.camera.image_size)
        elif rgbd_renderer is not None:
            raise ValueError("a shared RGB-D renderer requires RGB-D and an independent cadence")
        self._rgbd_renderer = rgbd_renderer
        self._sensor_data = sensor_data
        self._private_data = mujoco.MjData(self._model) if sensor_data is None else None
        self._positions = np.asarray(plant.binding.qpos_addresses)
        self._dof_count = plant.dof_count
        self._joint_names = plant.profile.actuator_names
        validate_hardware_actuators(self._model, plant.binding, plant.robot_id)
        limit = None
        if motor_envelope:
            factory = plant.asset.motor_envelope_factory
            if factory is None:
                raise ValueError(f"{plant.profile.key}: no motor envelope specified by the robot asset")
            limit = factory(self._joint_names)
        self._root = plant.binding.root_body_id
        prefix = plant.binding.prefix
        try:
            self._camera = int(self._model.camera(prefix + VIRTUAL_CAMERA_NAME).id)
            self._frames = SeatSensorFrames(plant, team_id, observer, auxiliary_state=True)
        except KeyError as exc:
            raise ValueError("build the scene with configure_robot_spec=configure_virtual_hardware") from exc
        joints = np.asarray(plant.binding.joint_ids)
        limits = self._model.jnt_range[joints]
        limited = self._model.jnt_limited[joints].astype(bool)
        self._q_min = np.where(limited, limits[:, 0], -np.inf)
        self._q_max = np.where(limited, limits[:, 1], np.inf)
        self._state = SamplingCadence(state_hz)
        self._observation = SamplingCadence(camera_hz, observation_phase_s)
        self._warm_state = SamplingCadence(state_hz)
        self._warm_observation = SamplingCadence(camera_hz, observation_phase_s)
        self._warm_observation_connection: int | None = None
        self._rgbd_cadence = SamplingCadence(rgbd_hz, rgbd_phase_s) if rgbd else None
        self._rgbd_connection: int | None = None
        self._warmup_started: float | None = None
        self._warmup_clock_ns = 0
        self._last_state_stamp_ns: int | None = None
        self._state_boundary: tuple[int, int, int] | None = None
        self._observation_boundary: tuple[int, int] | None = None
        self._timeout = command_timeout_s
        self._motor_envelope = motor_envelope
        self._referee_balance = referee_balance
        self._restricted = False
        self._permission_epoch = 0
        self._restricted_epoch_steps = 0
        self._restricted_epoch_balance_applied_steps = 0
        self._restricted_root_anchor: tuple[float, float, float, float] | None = None
        self._restricted_root_segments = 0
        self._restricted_root_max_displacement_m = 0.0
        self._restricted_root_max_abs_yaw_rad = 0.0
        self._restricted_root_after_2s_anchor: tuple[float, float] | None = None
        self._restricted_root_after_2s_max_displacement_m: float | None = None
        self._state_sources: OrderedDict[int, float] = OrderedDict()
        self._highest_issued_source = -1
        self._last_command_source = -1
        self._command_deadline = -math.inf
        self._latest: JointTarget | None = None
        self._latest_zero_gain = False
        self._received = -math.inf
        self._unavailable_reason = "disconnected"
        self._last_accepted_at: float | None = None
        self._max_command_gap_s = 0.0
        self._max_applied_age_s = 0.0
        self._first_applied_sim_ns: int | None = None
        self._first_zero_gain_applied_sim_ns: int | None = None
        self._zero_gain_commands = 0
        self._zero_gain_applied_steps = 0
        self._unavailable_events: Counter[str] = Counter()
        self._hold_reasons: Counter[str] = Counter()
        self._first_hold_sim_ns: dict[str, int] = {}
        self._hold: JointTarget | None = None
        self._last_reset_count = plant.reset_count
        self._generation = 0
        self.command_count = 0
        self.invalid_command_count = 0
        self.stale_command_count = 0
        self.applied_command_steps = 0
        self.referee_balance_commands = 0
        self.referee_balance_applied_steps = 0
        self.restricted_steps = 0
        self.watchdog_hold_steps = 0
        self.referee_hold_steps = 0
        self.state_count = 0
        self.observation_count = 0
        self.camera_count = 0
        # A MessagePack float64 uses nine bytes. Include mode and weight and
        # allow for array headers and the command's scalar metadata.
        command_bytes = 9 * (len(PD_COMMAND_FIELDS) + 2) * self._dof_count + 512
        self._link = HardwareLink(
            host, port, send_worker=send_worker, command_array_limit=self._dof_count,
            max_command_bytes=max(MAX_COMMAND_BYTES, command_bytes),
            tls_context=tls_context, client_cert_sha256=client_cert_sha256,
        )
        self.address = self._link.address
        if limit is not None:
            self._plant.set_motor_effort_limit(limit)

    @property
    def robot_id(self) -> str:
        return self._plant.robot_id

    @property
    def connected(self) -> bool:
        return self._link.connected

    @property
    def telemetry_connection(self) -> int | None:
        """Local observer epoch for the current hardware connection."""
        return self._link.connections if self.connected else None

    @property
    def published_observation(self) -> tuple[int, dict[str, Any]] | None:
        """The Arena generation and latest live frame queued for this peer."""
        sample = self._published_observation
        if sample is not None:
            generation, connection, message = sample
            if (connection == self.telemetry_connection and message["generation"] == self._generation
                    and self._plant.reset_count == self._last_reset_count):
                return generation, message
        return None

    @property
    def camera_ready(self) -> bool:
        """Whether an RGB-D frame has been published to the current peer."""
        return self.connected and self._rgbd_connection == self._link.connections

    def command_available(self, *, now: float) -> bool:
        """Whether the robot can apply a current command at this monotonic time."""
        return (
            self.connected
            and self._latest is not None
            and self._plant.reset_count == self._last_reset_count
            and self._received <= now < self._command_deadline
        )

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def ros_warmup_offset_ns(self) -> int:
        return self._warmup_clock_ns

    @property
    def ros_clock_ns(self) -> int:
        return SIM_CLOCK_ORIGIN_NS + self._warmup_clock_ns + round(self._plant.sim_time * 1e9)

    @property
    def last_state_stamp_ns(self) -> int | None:
        """Simulation stamp of the latest queued state; not a delivery acknowledgment."""
        return self._last_state_stamp_ns

    @property
    def sensor_boundary(self) -> tuple[tuple[int, int, int] | None, tuple[int, int] | None]:
        """Latest queued state and geometric observation identities, for synchronized playback."""
        return self._state_boundary, self._observation_boundary

    def diagnostics(self) -> dict[str, Any]:
        """Summarize host-side commands, socket activity, and restricted root motion."""
        data = {
            "unavailable_events": dict(self._unavailable_events),
            "hold_steps_by_reason": dict(self._hold_reasons),
            "first_hold_sim_ns": dict(self._first_hold_sim_ns),
            "first_applied_sim_ns": self._first_applied_sim_ns,
            "stale_command_count": self.stale_command_count,
            "motor_envelope": self._motor_envelope,
            "zero_gain_commands": self._zero_gain_commands,
            "zero_gain_applied_steps": self._zero_gain_applied_steps,
            "first_zero_gain_applied_sim_ns": self._first_zero_gain_applied_sim_ns,
            "max_command_receive_gap_s": self._max_command_gap_s,
            "max_applied_receive_age_s": self._max_applied_age_s,
            "transport": self._link.diagnostics(),
        }
        if self._request_removal is not None:
            data["removal_requests"] = dict(self._removal_requests)
        if self._recovery_attempts:
            data["get_up_progress"] = dict(self._get_up_progress_records)
        if self._observation_pipeline is not None:
            data["observation_pipeline"] = {
                "submitted": self._observation_submitted,
                "discarded_disconnected": self._observation_disconnected,
                "waits": self._observation_waits,
                "total_wait_s": self._observation_wait_s,
                "max_wait_s": self._observation_max_wait_s,
                "max_capture_to_publish_s": self._observation_max_latency_s,
            }
        if self._referee_balance:
            data.update(
                referee_balance=True, permission_epoch=self._permission_epoch, restricted=self._restricted,
                referee_balance_commands=self.referee_balance_commands,
                referee_balance_applied_steps=self.referee_balance_applied_steps,
                restricted_epoch_steps=self._restricted_epoch_steps,
                restricted_epoch_balance_applied_steps=self._restricted_epoch_balance_applied_steps,
                restricted_root_pose={
                    "upright_segments": self._restricted_root_segments,
                    "max_displacement_m": self._restricted_root_max_displacement_m,
                    "max_abs_yaw_rad": self._restricted_root_max_abs_yaw_rad,
                    "after_2s_max_displacement_m": self._restricted_root_after_2s_max_displacement_m,
                },
            )
        return data

    def close(self) -> None:
        if self._pending_observation is not None:
            self._pending_observation[0].cancel()
            self._pending_observation = None
        self._link.close()
        if self._motor_envelope:
            self._plant.set_motor_effort_limit(None)

    def _parse_command(self, record: dict[str, Any]) -> JointTarget | None:
        version = record.get("version", VERSION)
        if record.get("type") != "cmd" or type(version) is not int or version != VERSION:
            raise ValueError("unsupported hardware command")
        if record.get("valid") is False:
            return None
        cmd_type = record.get("cmd_type")
        if record.get("valid") is not True or type(cmd_type) is not int or cmd_type != SERIAL_CMD_TYPE:
            raise ValueError("only serial LowCmd is supported")
        generation = record.get("generation", None if self._referee_balance else 0)
        if type(generation) is not int or not 0 <= generation <= self._generation:
            raise ValueError("invalid command reset generation")

        def vector(field: str) -> np.ndarray:
            values = record.get(field)
            if (
                not isinstance(values, list) or len(values) != self._dof_count
                or any(type(value) not in (int, float) for value in values)
            ):
                raise ValueError(f"expected {self._dof_count} numeric values for {field}")
            a = np.asarray(values, dtype=np.float64)
            if not np.isfinite(a).all() or np.any(np.abs(a) > 1e5):
                raise ValueError(f"invalid {field}")
            return a

        if not (np.all(vector("mode") == SERIAL_MOTOR_MODE) and np.all(vector("weight") == SERIAL_MOTOR_WEIGHT)):
            raise ValueError("only active motor mode 1 with unit weight is supported")
        q, dq, tau, kp, kd = (vector(name) for name in PD_COMMAND_FIELDS)
        q = np.clip(q, self._q_min, self._q_max)
        # The existing plant's PD law assumes zero target velocity; the added
        # feedforward term gives the equivalent kd * (dq_des - dq_measured).
        target = JointTarget(q_des=q, kp=kp, kd=kd, tau_ff=tau + kd * dq)
        if generation < self._generation:
            if self._referee_balance:
                raise _StalePermissionFrame("stale_generation")
            raise _StaleGeneration("command predates the current reset generation")
        return target

    def _command_source_deadline(self, record: dict[str, Any], now: float) -> float:
        if not self._referee_balance and "source_stamp_ns" not in record:
            return now + self._timeout
        stamp = record.get("source_stamp_ns")
        if type(stamp) is not int or not 0 <= stamp <= UINT64_MAX:
            raise ValueError("expected command source stamp")
        if self._referee_balance:
            epoch = record.get("permission_epoch")
            restricted = record.get("restricted")
            if type(epoch) is not int or not 0 <= epoch <= UINT64_MAX or type(restricted) is not bool:
                raise ValueError("expected command permission tags")
            if epoch != self._permission_epoch or restricted != self._restricted:
                raise _StalePermissionFrame("stale_permission")
        queued_at = self._state_sources.get(stamp)
        if queued_at is None or stamp <= self._last_command_source or now >= queued_at + self._timeout:
            raise _StalePermissionFrame("stale_source")
        self._last_command_source = stamp
        return queued_at + self._timeout

    def _advance_permission_epoch(self) -> None:
        self._permission_epoch += 1
        self._restricted_epoch_steps = self._restricted_epoch_balance_applied_steps = 0
        self._hold = None
        self._clear_command_context()
        # The next sample must announce the changed permission even at a low state rate.
        self._state.next = self._warm_state.next = None

    def _clear_command_context(self) -> None:
        self._latest = None
        self._state_sources.clear()
        self._highest_issued_source = -1
        self._last_command_source = -1
        self._command_deadline = -math.inf

    def set_referee_permission(self, *, enabled: bool) -> None:
        """Record a permission edge, including when physics does not step."""
        if self._referee_balance and self._restricted != (not enabled):
            self._restricted = not enabled
            self._advance_permission_epoch()
            self._unavailable_reason = "permission_change"
            self._unavailable_events["permission_change"] += 1
            self._restricted_root_anchor = None
            if self._restricted and self._plant.reset_count == self._last_reset_count:
                self._sample_restricted_root_pose()

    def _sample_restricted_root_pose(self) -> None:
        # qpos is already integrated; xpos and xquat lag behind until mj_forward.
        root = self._plant.binding.root_qpos_address
        x, y, _, qw, qx, qy, qz = map(float, self._plant.data.qpos[root : root + 7])
        if not all(map(math.isfinite, (x, y, qw, qx, qy, qz))) or (
            1.0 - 2.0 * (qx * qx + qy * qy) < _FALL_UPRIGHT_COS
        ):
            self._restricted_root_anchor = None
            return
        yaw = math.atan2(2 * (qw * qz + qx * qy), 1 - 2 * (qy * qy + qz * qz))
        anchor = self._restricted_root_anchor
        if anchor is None:
            self._restricted_root_anchor = (x, y, yaw, self._plant.sim_time)
            self._restricted_root_after_2s_anchor = None
            self._restricted_root_segments += 1
            return
        anchor_x, anchor_y, anchor_yaw, anchor_time = anchor
        self._restricted_root_max_displacement_m = max(
            self._restricted_root_max_displacement_m, math.hypot(x - anchor_x, y - anchor_y),
        )
        self._restricted_root_max_abs_yaw_rad = max(
            self._restricted_root_max_abs_yaw_rad, abs(math.remainder(yaw - anchor_yaw, math.tau)),
        )
        if self._plant.sim_time >= anchor_time + _RESTRICTED_ROOT_SETTLE_S:
            if self._restricted_root_after_2s_anchor is None:
                self._restricted_root_after_2s_anchor = (x, y)
            settled_x, settled_y = self._restricted_root_after_2s_anchor
            self._restricted_root_after_2s_max_displacement_m = max(
                self._restricted_root_after_2s_max_displacement_m or 0.0, math.hypot(x - settled_x, y - settled_y),
            )

    def _check_reset(self) -> None:
        if self._plant.reset_count != self._last_reset_count:
            # Finish the old generation before announcing the new one.
            self.flush_observations()
            if self._referee_balance:
                self._advance_permission_epoch()
                self._restricted_root_anchor = None
                if self._restricted:
                    self._sample_restricted_root_pose()
            else:
                self._clear_command_context()
                self._state.next = self._warm_state.next = None
            self._hold = None
            self._unavailable_reason = "reset"
            self._unavailable_events["reset"] += 1
            self._generation += self._plant.reset_count - self._last_reset_count
            self._last_reset_count = self._plant.reset_count

    def _refresh_removal_context(self, *, warmup: bool) -> bool:
        match_generation = (
            self._removal_match_generation() if self._removal_match_generation is not None
            and not warmup and self._link.connected else None
        )
        context = (
            (self._link.connections, self._generation, match_generation)
            if match_generation is not None else None
        )
        if context != self._removal_context:
            self._removal_context = context
            self._removal_epoch += 1
            self._removal_sources.clear()
            self._last_removal_source = -1
            self._get_up_progress_at = -math.inf
            self._get_up_progress_source = -1
            self._get_up_attempt_seq = 0
            self._next_get_up_progress = -math.inf
        return context is not None

    def _validate_removal_source(
        self, record: dict[str, Any], now: float, *, progress: bool, last_source: int,
    ) -> str | None:
        if record.keys() != (_GET_UP_PROGRESS_FIELDS if progress else _REMOVAL_FIELDS) or any(
            type(record[key]) is not int or not 0 <= record[key] <= UINT64_MAX
            for key in ("version", "generation", "removal_epoch", "source_stamp_ns")
        ) or record["version"] != VERSION:
            return "invalid"
        if self._removal_context is None:
            return "unavailable"
        if record["generation"] != self._generation or record["removal_epoch"] != self._removal_epoch:
            return "stale_generation"
        stamp = record["source_stamp_ns"]
        if stamp <= last_source:
            return "duplicate"
        issued = self._removal_sources.get(stamp)
        if issued is None or not 0 <= now - issued < _REMOVAL_SOURCE_MAX_AGE_S:
            return "stale_source"
        return None

    def _receive_removal(self, record: dict[str, Any], now: float) -> str:
        # The match callback is bound to this robot by the host. The peer cannot
        # supply a robot, pose, penalty or any parameters for the referee.
        problem = self._validate_removal_source(
            record, now, progress=False, last_source=self._last_removal_source,
        )
        if problem is not None:
            return problem
        if now < self._next_removal_attempt:
            return "rate_limited"
        self._last_removal_source = record["source_stamp_ns"]
        self._next_removal_attempt = now + _REMOVAL_COOLDOWN_S
        assert self._request_removal is not None
        return "queued" if self._request_removal() else "unavailable"

    def _receive_get_up_progress(self, record: dict[str, Any], now: float) -> str:
        if not self._recovery_attempts:
            return "unavailable"
        problem = self._validate_removal_source(
            record, now, progress=True, last_source=self._get_up_progress_source,
        )
        if problem is not None:
            return problem
        attempt = record["attempt_seq"]
        if type(attempt) is not int or not 0 < attempt <= UINT64_MAX:
            return "invalid"
        if attempt < self._get_up_attempt_seq:
            return "stale_attempt"
        if now < self._next_get_up_progress:
            return "rate_limited"
        self._get_up_attempt_seq = attempt
        stamp = self._get_up_progress_source = record["source_stamp_ns"]
        self._get_up_progress_at = self._removal_sources[stamp]
        self._next_get_up_progress = now + _GET_UP_PROGRESS_COOLDOWN_S
        return "accepted"

    def get_up_in_progress(self) -> bool:
        """Read a recent attempt on the simulator thread, invalidating old scopes."""
        self._check_reset()
        return (
            self._recovery_attempts and self._refresh_removal_context(warmup=False)
            and 0 <= self._command_clock() - self._get_up_progress_at < _GET_UP_PROGRESS_LEASE_S
        )

    def _receive(self, now: float, *, warmup: bool = False) -> None:
        self._check_reset()
        was_connected = self._link.connected
        frame_errors = self._link.frame_errors
        records = self._link.receive()
        if not was_connected and self._link.connected:
            if self._referee_balance and self._link.connections > 1:
                # A reconnect can sample at the same simulation stamp. Give
                # the new peer its own permission epoch to reject old replies.
                self._advance_permission_epoch()
            else:
                self._clear_command_context()
                self._state.next = self._warm_state.next = None
            self._unavailable_reason = "no_command"
            self._last_accepted_at = None
        if self._request_removal is not None:
            self._refresh_removal_context(warmup=warmup)
        for record in records:
            if record.get("type") == "request_removal":
                self._removal_requests[self._receive_removal(record, now)] += 1
                continue
            if record.get("type") == "get_up_progress":
                self._get_up_progress_records[self._receive_get_up_progress(record, now)] += 1
                continue
            try:
                target = self._parse_command(record)
                if target is not None:
                    self._command_deadline = self._command_source_deadline(record, now)
                self._latest = target
            except _StalePermissionFrame as exc:
                self.stale_command_count += 1
                reason = str(exc)
                self._unavailable_events[reason] += 1
                if self._latest is None:
                    self._unavailable_reason = reason
                continue
            except _StaleGeneration:
                self.stale_command_count += 1
                self._latest = None
                reason = "stale_generation"
            except ValueError:
                self.invalid_command_count += 1
                self._latest = None
                reason = "invalid_command"
            else:
                reason = "explicit_idle" if self._latest is None else ""
                if self._latest is not None:
                    self._latest_zero_gain = not (np.any(self._latest.kp) or np.any(self._latest.kd))
                    if self._restricted:
                        self.referee_balance_commands += 1
                    else:
                        self._zero_gain_commands += self._latest_zero_gain
            if reason:
                self._unavailable_reason = reason
                self._unavailable_events[reason] += 1
            else:
                self.command_count += 1
                if self._last_accepted_at is not None:
                    self._max_command_gap_s = max(self._max_command_gap_s, now - self._last_accepted_at)
                self._last_accepted_at = now
            self._received = now
        if not self._link.connected:
            if self._link.frame_errors > frame_errors:
                self._unavailable_reason = "invalid_frame"
                self._unavailable_events["invalid_frame"] += 1
            elif self._unavailable_reason != "invalid_frame":
                if self._unavailable_reason != "disconnected":
                    self._unavailable_events["disconnected"] += 1
                self._unavailable_reason = "disconnected"
            self._clear_command_context()
        elif self._latest is not None and now >= self._command_deadline:
            self._unavailable_reason = "expired"
            self._unavailable_events["expired"] += 1
            self._latest = None

    def before_step(self, *, enabled: bool = True) -> None:
        now = self._command_clock()
        self.set_referee_permission(enabled=enabled)
        self._receive(now)
        if self._referee_balance and not enabled:
            self.restricted_steps += 1
            self._restricted_epoch_steps += 1
        if self._latest is not None and (enabled or self._referee_balance):
            self._hold = None
            self._plant.apply_command(self._latest)
            if self._restricted:
                self.referee_balance_applied_steps += 1
                self._restricted_epoch_balance_applied_steps += 1
            else:
                self.applied_command_steps += 1
                if self._first_applied_sim_ns is None:
                    self._first_applied_sim_ns = round(self._plant.sim_time * 1e9)
                if self._latest_zero_gain:
                    self._zero_gain_applied_steps += 1
                    if self._first_zero_gain_applied_sim_ns is None:
                        self._first_zero_gain_applied_sim_ns = round(self._plant.sim_time * 1e9)
            self._max_applied_age_s = max(self._max_applied_age_s, now - self._received)
        else:
            if self._hold is None:
                q = self._plant.data.qpos[self._positions]
                self._hold = JointTarget(q_des=np.clip(q, self._q_min, self._q_max))
            self._plant.apply_command(self._hold)
            if enabled:
                self.watchdog_hold_steps += 1
            else:
                self.referee_hold_steps += 1
            reason = self._unavailable_reason if enabled or self._referee_balance else "referee"
            self._hold_reasons[reason] += 1
            if reason not in self._first_hold_sim_ns:
                self._first_hold_sim_ns[reason] = round(self._plant.sim_time * 1e9)

    def after_step(self, *, refresh_sensors: bool = False) -> None:
        self._check_reset()
        if self._restricted:
            self._sample_restricted_root_pose()
        now = self._plant.sim_time
        rgbd_now = self._rgbd_clock() if self._rgbd_renderer is not None else now
        self._sample(self._state, self._observation, now, warmup=False, rgbd_now=rgbd_now,
                     refresh_sensors=refresh_sensors)

    def warmup(self, *, clock_s: float | None = None) -> None:
        """Stream with frozen physics but a moving ROS clock for controller startup.

        Pass the same elapsed warmup time to every robot in a match. The final
        value is retained as a constant clock offset during actual physics.
        """
        now = time.monotonic()
        if self._warmup_started is None:
            self._warmup_started = now
        elapsed = now - self._warmup_started if clock_s is None else clock_s
        if not math.isfinite(elapsed) or elapsed < 0:
            raise ValueError("warmup clock must be finite and nonnegative")
        self._warmup_clock_ns = max(self._warmup_clock_ns, round(elapsed * 1e9))
        self.set_referee_permission(enabled=True)
        self._receive(self._command_clock(), warmup=True)
        self._sample(self._warm_state, self._warm_observation, now, warmup=True, rgbd_now=self._rgbd_clock(now))

    def poll_warmup_commands(self) -> None:
        """Refresh the kickoff gate without scheduling another sensor frame."""
        self._receive(self._command_clock(), warmup=True)

    def finish_warmup(self) -> None:
        """Leave room for a live sample at simulation time zero after warmup."""
        if self._warmup_started is not None:
            self._warmup_clock_ns += (
                max(1, round(self._state.period * 1e9)) if math.isfinite(self._state.period) else 1
            )

    def poll_paused(self, *, refresh_on_connect: bool = False) -> None:
        """Keep a paused link alive; optionally seed new peers from its frozen scene."""
        previous = self.telemetry_connection if refresh_on_connect else None
        self._receive(self._command_clock())
        if refresh_on_connect and self.connected:
            if previous != self.telemetry_connection:
                self.after_step(refresh_sensors=True)
            self._collect_observation(wait=False)
            if self._rgbd_renderer is not None:
                self._collect_rgbd(self._rgbd_clock(), frozen_stamp_ns=self.ros_clock_ns)
        self._link.flush()

    def flush_observations(self) -> None:
        """Publish any pending observation before a stream boundary."""
        self._collect_observation(wait=True)

    def flush_transport(self) -> None:
        """Give any queued hardware records a nonblocking send attempt."""
        self._link.flush()

    def _collect_observation(self, *, wait: bool) -> None:
        pending = self._pending_observation
        if pending is None:
            return
        future, connection, captured_at, match_generation = pending
        current = self._link.connected and connection == self._link.connections
        if not current:
            # A running task still owns its snapshot. Keep it in the single
            # slot until it finishes so rapid reconnects cannot build a queue.
            future.cancel()
        if not future.done() and not wait:
            return
        self._pending_observation = None
        waited_at = time.monotonic() if not future.done() else None
        try:
            message = future.result() if current or not future.cancelled() else None
        finally:
            if waited_at is not None:
                elapsed = time.monotonic() - waited_at
                self._observation_waits += 1
                self._observation_wait_s += elapsed
                self._observation_max_wait_s = max(self._observation_max_wait_s, elapsed)
        if not current:
            self._observation_disconnected += 1
            return
        assert message is not None
        self._observation_max_latency_s = max(
            self._observation_max_latency_s, time.monotonic() - captured_at,
        )
        self._publish_observation(message, connection, match_generation)

    def _publish_observation(self, message: dict[str, Any], connection: int, match_generation: int | None) -> None:
        self._link.publish(message)
        if match_generation is not None:
            self._published_observation = match_generation, connection, message
        self.observation_count += 1
        self._observation_boundary = message["generation"], message["stamp_ns"]
        self._link.flush()
    def _forwarded_data(self) -> mujoco.MjData:
        if self._sensor_data is not None:
            return self._sensor_data()
        data = self._private_data
        assert data is not None
        mujoco.mj_copyData(data, self._model, self._plant.data)
        mujoco.mj_forward(self._model, data)
        return data

    def _rgbd_clock(self, fallback: float | None = None) -> float:
        if self._rgbd_renderer is not None and (now := self._rgbd_renderer.capture_time) is not None:
            return now
        return time.monotonic() if fallback is None else fallback

    def _sample(
        self, state: SamplingCadence, observation: SamplingCadence, now: float, *, warmup: bool, rgbd_now: float,
        refresh_sensors: bool = False,
    ) -> None:
        rgbd_cadence = self._rgbd_cadence
        # Advance the regular cadence before the seat connects. An on-demand
        # refresh while paused leaves its next regular wall-clock slot intact.
        camera_due = rgbd_cadence is not None and (refresh_sensors or rgbd_cadence.due(rgbd_now))
        observation_due = observation.due(now)
        if not self._link.connected:
            self._collect_observation(wait=False)
            return
        renderer = self._rgbd_renderer
        pipeline = self._observation_pipeline
        session = self._generation, self._link.connections
        if math.isfinite(observation.period):
            # Seed each warmup peer without waiting for its normal camera slot,
            # which can be hundreds of seconds away at very low frequencies.
            if warmup and self._warm_observation_connection != self._link.connections:
                self._warm_observation_connection = self._link.connections
                observation_due = True
            elif refresh_sensors:
                observation_due = True
        state_due = state.due(now)
        self._collect_observation(wait=state_due or observation_due)
        if state_due or observation_due or camera_due:
            stamp = self.ros_clock_ns
            data = self._forwarded_data() if (state_due or camera_due or pipeline is None) else None
            if state_due:
                assert data is not None
                if stamp > self._highest_issued_source:
                    queued_at = self._command_clock()
                    while self._state_sources:
                        oldest = next(iter(self._state_sources))
                        if queued_at < self._state_sources[oldest] + self._timeout:
                            break
                        self._state_sources.popitem(last=False)
                    self._state_sources[stamp] = queued_at
                    self._highest_issued_source = stamp
                message = self._state_message(data, stamp, warmup=warmup)
                if self._request_removal is not None and self._refresh_removal_context(warmup=warmup):
                    message["removal_epoch"] = self._removal_epoch
                    if self._recovery_attempts:
                        message["recovery_attempts"] = True
                    # Do not refresh the age of a state sampled again at the same simulation time.
                    self._removal_sources.setdefault(stamp, self._command_clock())
                    if len(self._removal_sources) > _REMOVAL_SOURCE_LIMIT:
                        self._removal_sources.popitem(last=False)
                self._link.publish(message)
                self.state_count += 1
                self._last_state_stamp_ns = stamp
                self._state_boundary = self._generation, self._permission_epoch, stamp
                self._link.flush()
            if observation_due:
                source = self._observation_match_generation
                match_generation = source() if not warmup and source is not None else None
                # Capture the defending end on the simulation thread. The worker
                # may finish processing this snapshot after the sides switch.
                side = self._blue_defends() if self._blue_defends is not None else "left"
                if pipeline is None:
                    assert data is not None
                    self._publish_observation(
                        self._frames.observation(data, stamp, self._generation, blue_defends=side),
                        session[1], match_generation,
                    )
                elif self._link.connected:
                    generation = self._generation
                    captured_at = time.monotonic()
                    if self._observation_data is not None:
                        positions = self._observation_data()
                    elif data is not None:
                        positions = data
                    elif self._sensor_data is not None:
                        positions = self._sensor_data()
                    else:
                        positions = self._plant.data
                    future = pipeline.submit(
                        positions,
                        lambda snapshot: self._frames.observation(snapshot, stamp, generation, blue_defends=side),
                    )
                    self._pending_observation = future, session[1], captured_at, match_generation
                    self._observation_submitted += 1
            if camera_due:
                assert data is not None
                assert renderer is not None
                renderer.submit(self._camera, data, self._camera_metadata(data, stamp), session, rgbd_now)
        if renderer is not None:
            self._collect_rgbd(rgbd_now)
        self._link.flush()

    def _collect_rgbd(self, now: float, *, frozen_stamp_ns: int | None = None) -> None:
        renderer = self._rgbd_renderer
        assert renderer is not None
        frame = renderer.take(self._camera, (self._generation, self._link.connections), now,
                              frozen_stamp_ns=frozen_stamp_ns)
        if frame is not None:
            self._link.publish(frame)
            self.camera_count += 1
            self._rgbd_connection = self._link.connections

    def _state_message(self, data: mujoco.MjData, stamp: int, *, warmup: bool = False) -> dict[str, Any]:
        message = self._frames.state(data, stamp, self._generation, warmup=warmup)
        if self._referee_balance:
            message.update(permission_epoch=self._permission_epoch, restricted=self._restricted)
        return message

    def _camera_metadata(self, data: mujoco.MjData, stamp: int) -> dict[str, Any]:
        calibration = self._plant.profile.camera
        width, height = calibration.image_size
        base_from_world = data.xmat[self._root].reshape(3, 3).T
        camera_position = base_from_world @ (data.cam_xpos[self._camera] - data.xpos[self._root])
        camera_rotation = base_from_world @ data.cam_xmat[self._camera].reshape(3, 3) @ OPTICAL_TO_OPENGL
        camera_quat = np.empty(4, dtype=np.float64)
        mujoco.mju_mat2Quat(camera_quat, camera_rotation.reshape(-1))
        fx, fy, cx, cy = calibration.intrinsics
        return {
            "type": "camera", "version": VERSION, "stamp_ns": stamp,
            "sim_time_ns": round(data.time * 1e9),
            "generation": self._generation, "width": width, "height": height,
            "k": [fx, 0.0, cx, 0.0, fy, cy, 0.0, 0.0, 1.0],
            "camera_pos_robot": camera_position.tolist(), "camera_quat_robot": camera_quat.tolist(),
            "nominal_base_height": self._plant.profile.reset_base_height,
        }
