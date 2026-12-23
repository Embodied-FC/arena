"""Sensor-only and serial motor-only MuJoCo endpoint for a T2 seat."""

from __future__ import annotations

import math
import time
from collections import Counter, OrderedDict
from typing import TYPE_CHECKING, Any, Callable, Mapping

import mujoco
import numpy as np

from ..backends.mujoco.plant import MujocoPlant
from ..backends.mujoco.scene import SceneRobotSpec
from ..contracts import JointTarget
from ..robot.t2_actuators import T2MotorEnvelope
from .team_pose import team_field_pose
from .transport import SeatLink, VERSION

if TYPE_CHECKING:
    from concurrent.futures import Future

    from .observation_pipeline import ObservationPipeline
    from .rgbd import SharedRgbdRenderer
    from .transport import SeatSendWorker

CAMERA_NAME = "hardware_camera"
ACCEL_NAME = "hardware_accelerometer"
OPTICAL_TO_OPENGL = np.diag([1.0, -1.0, -1.0])
JOINT_COUNT = 31
SIM_CLOCK_ORIGIN_NS = 1_000_000_000
T2_MOTOR_ENVELOPE_CONTRACT = "t2-torque-speed-pd-v1"
UINT64_MAX = (1 << 64) - 1
_FALL_UPRIGHT_COS = 0.55
_RESTRICTED_ROOT_SETTLE_S = 2.0


class _StaleGeneration(ValueError):
    pass


class _StalePermissionFrame(ValueError):
    pass


def _is_t2_serial(profile) -> bool:
    return profile.family == "t2" and profile.dof_count == JOINT_COUNT


def _serial_motor_envelope(joint_names: tuple[str, ...]) -> Callable[[np.ndarray, np.ndarray], np.ndarray]:
    return T2MotorEnvelope(joint_names)


def configure_t2_hardware(spec: mujoco.MjSpec, robot: SceneRobotSpec) -> None:
    """Add the calibrated left head camera and accelerometer before scene compilation."""
    profile = robot.asset.profile
    if not _is_t2_serial(profile):
        return
    calibration = profile.camera
    extrinsic = np.asarray(calibration.optical_to_head, dtype=np.float64)
    gl_to_head = extrinsic[:3, :3] @ OPTICAL_TO_OPENGL
    quat = np.empty(4, dtype=np.float64)
    mujoco.mju_mat2Quat(quat, gl_to_head.reshape(-1))
    width, height = calibration.image_size
    fx, fy, cx, cy = calibration.intrinsics
    spec.body(calibration.parent_body_name).add_camera(
        name=CAMERA_NAME, pos=extrinsic[:3, 3], quat=quat,
        resolution=[width, height], sensor_size=[width * 1e-5, height * 1e-5],
        focal_pixel=[fx, fy], principal_pixel=[cx - width / 2, height / 2 - cy],
    )
    spec.add_sensor(
        name=ACCEL_NAME, type=mujoco.mjtSensor.mjSENS_ACCELEROMETER,
        objtype=mujoco.mjtObj.mjOBJ_SITE, objname="imu",
    )
    spec.visual.global_.offwidth = max(spec.visual.global_.offwidth, width)
    spec.visual.global_.offheight = max(spec.visual.global_.offheight, height)


class _Cadence:
    def __init__(self, frequency: float, phase_s: float = 0.0) -> None:
        self.period = 1.0 / frequency if frequency else math.inf
        self.phase_s = phase_s
        self.next = None

    def due(self, now: float) -> bool:
        if not math.isfinite(self.period):
            return False
        if self.next is None:
            self.next = now + self.phase_s
        if now + 1e-9 < self.next:
            return False
        self.next += self.period * (1 + max(0, math.floor((now - self.next + 1e-9) / self.period)))
        return True


class T2HardwareSeat:
    """Sample one built plant and apply serial LowCmd without running a skill pack.

    The simulator thread owns this object and any standalone offscreen GL context.
    The seat always gets a geometric observation and its own pose. A renderer
    is created lazily only if ``rgbd=True`` and the seat consumes a frame.
    Set ``rgbd_hz`` to sample RGB/depth independently of ``camera_hz``, which
    controls geometric observations. Omitting it preserves synchronized frames.
    With a shared renderer, RGB/depth uses wall time for cadence and simulation
    time for frame stamps.
    Pass the scene's ``forwarded_sensor_data`` to share the forwarded state
    with other seats. Observers and renderers must only read the borrowed data.
    An optional observation pipeline runs position-only observers off-thread
    and synchronizes their messages before this seat publishes a newer sample.
    Set ``observation_data`` to sample positions directly from the live physics
    data; otherwise the optional ``sensor_data`` provider supplies positions.
    Call ``before_step`` and ``after_step`` around physics, or ``warmup`` while
    physics is paused, then ``close`` on that same thread.
    """

    def __init__(
        self, plant: MujocoPlant, *, host: str = "127.0.0.1", port: int = 0,
        state_hz: float = 100.0, camera_hz: float = 15.0,
        command_timeout_s: float = 0.20,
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
        send_worker: SeatSendWorker | None = None,
    ) -> None:
        if not _is_t2_serial(plant.profile):
            raise ValueError("the T2 hardware seat requires the 31-joint serial model")
        if (
            not all(map(math.isfinite, (state_hz, camera_hz, command_timeout_s)))
            or state_hz <= 0 or camera_hz < 0 or command_timeout_s <= 0
        ):
            raise ValueError("state rate and timeout must be positive; camera rate must be nonnegative")
        if not math.isfinite(observation_phase_s) or observation_phase_s < 0:
            raise ValueError("observation phase must be finite and nonnegative")
        if camera_hz > 0 and observation_phase_s >= 1.0 / camera_hz:
            raise ValueError("observation phase must be inside one sampling period")
        if camera_hz > 0 and observer is None:
            raise ValueError("geometric perception requires a seat observer")
        if rgbd and rgbd_hz is not None:
            if not math.isfinite(rgbd_hz) or rgbd_hz <= 0:
                raise ValueError("RGB-D rate must be finite and positive")
            if not math.isfinite(rgbd_phase_s) or not 0 <= rgbd_phase_s < 1.0 / rgbd_hz:
                raise ValueError("RGB-D phase must be inside one sampling period")
        if type(team_id) is not int or team_id not in (1, 2):
            raise ValueError("hardware seat team_id must be 1 (blue) or 2 (red)")
        if type(motor_envelope) is not bool:
            raise ValueError("motor_envelope must be a boolean")
        if type(referee_balance) is not bool or (referee_balance and not motor_envelope):
            raise ValueError("referee_balance must be a boolean and requires the motor envelope")
        self._plant = plant
        self._model = plant.model
        if observation_pipeline is not None:
            observation_pipeline.validate_model(self._model)
        if observation_data is not None and observation_pipeline is None:
            raise ValueError("observation_data requires an observation pipeline")
        self._observation_pipeline = observation_pipeline
        self._observation_data = observation_data
        self._pending_observation: tuple[Future[dict[str, Any]], int, float] | None = None
        self._observation_submitted = 0
        self._observation_disconnected = 0
        self._observation_waits = 0
        self._observation_wait_s = 0.0
        self._observation_max_wait_s = 0.0
        self._observation_max_latency_s = 0.0
        if rgbd_renderer is not None:
            if not rgbd or rgbd_hz is None:
                raise ValueError("a shared RGB-D renderer requires RGB-D and an independent cadence")
            rgbd_renderer.validate_camera_model(self._model, plant.profile.camera.image_size)
        self._rgbd_renderer = rgbd_renderer
        self._sensor_data = sensor_data
        self._private_data = mujoco.MjData(self._model) if sensor_data is None else None
        self._positions = np.asarray(plant.binding.qpos_addresses)
        self._velocities = np.asarray(plant.binding.qvel_addresses)
        self._actuators = np.asarray(plant.binding.actuator_ids)
        if motor_envelope:
            ctrl_limits = self._model.actuator_ctrlrange[self._actuators]
            if (
                self._model.opt.disableflags & mujoco.mjtDisableBit.mjDSBL_CLAMPCTRL
                or not self._model.actuator_ctrllimited[self._actuators].all()
                or not np.isfinite(ctrl_limits).all()
                or not ((ctrl_limits[:, 0] < 0) & (ctrl_limits[:, 1] > 0)).all()
            ):
                raise ValueError("the T2 motor envelope requires enabled, finite static MJCF torque limits")
        self._root = plant.binding.root_body_id
        prefix = self._model.body(self._root).name.removesuffix(plant.profile.root_body_name)
        try:
            self._accel = int(self._model.sensor(prefix + ACCEL_NAME).id)
            self._camera = int(self._model.camera(prefix + CAMERA_NAME).id)
        except KeyError as exc:
            raise ValueError("build the scene with configure_robot_spec=configure_t2_hardware") from exc
        self._orientation = int(self._model.sensor(prefix + "orientation").id)
        self._gyro = int(self._model.sensor(prefix + "angular-velocity").id)
        joints = self._model.actuator_trnid[self._actuators, 0]
        limits = self._model.jnt_range[joints]
        limited = self._model.jnt_limited[joints].astype(bool)
        self._q_min = np.where(limited, limits[:, 0], -np.inf)
        self._q_max = np.where(limited, limits[:, 1], np.inf)
        self._state = _Cadence(state_hz)
        self._observation = _Cadence(camera_hz, observation_phase_s)
        self._warm_state = _Cadence(state_hz)
        self._warm_observation = _Cadence(camera_hz, observation_phase_s)
        self._camera_on_observation = rgbd and rgbd_hz is None
        self._rgbd_cadence = self._warm_rgbd_cadence = None
        if rgbd and rgbd_hz is not None:
            self._rgbd_cadence = _Cadence(rgbd_hz, rgbd_phase_s)
            self._warm_rgbd_cadence = (
                self._rgbd_cadence if rgbd_renderer is not None else _Cadence(rgbd_hz, rgbd_phase_s)
            )
        self._warmup_started: float | None = None
        self._warmup_clock_ns = 0
        self._last_state_stamp_ns: int | None = None
        self._timeout = command_timeout_s
        self._team_id = team_id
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
        self._observer = observer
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
        self._reference_yaw: float | None = None
        self._last_reset_count = plant.reset_count
        self._generation = 0
        self._game_controller: bytes | None = None
        self._renderer: mujoco.Renderer | None = None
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
        limit = _serial_motor_envelope(plant.profile.actuator_names) if motor_envelope else None
        self._link = SeatLink(host, port) if send_worker is None else SeatLink(
            host, port, send_worker=send_worker,
        )
        self.address = self._link.address
        if limit is not None:
            self._plant.set_motor_effort_limit(limit)

    @property
    def connected(self) -> bool:
        return self._link.connected

    def command_available(self, *, now: float) -> bool:
        """Whether the seat can apply a current command at this monotonic time."""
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
        if self._renderer is not None:
            self._renderer.close()
            self._renderer = None

    def _parse_command(self, record: dict[str, Any]) -> JointTarget | None:
        version = record.get("version", VERSION)
        if record.get("type") != "cmd" or type(version) is not int or version != VERSION:
            raise ValueError("unsupported hardware command")
        if record.get("valid") is False:
            return None
        cmd_type = record.get("cmd_type")
        if record.get("valid") is not True or type(cmd_type) is not int or cmd_type != 1:
            raise ValueError("only serial LowCmd is supported")
        generation = record.get("generation", None if self._referee_balance else 0)
        if type(generation) is not int or not 0 <= generation <= self._generation:
            raise ValueError("invalid command reset generation")

        def vector(field: str) -> np.ndarray:
            values = record.get(field)
            if (
                not isinstance(values, list) or len(values) != JOINT_COUNT
                or any(type(value) not in (int, float) for value in values)
            ):
                raise ValueError(f"expected {JOINT_COUNT} numeric values for {field}")
            a = np.asarray(values, dtype=np.float64)
            if not np.isfinite(a).all() or np.any(np.abs(a) > 1e5):
                raise ValueError(f"invalid {field}")
            return a

        if not (np.all(vector("mode") == 1) and np.all(vector("weight") == 1)):
            raise ValueError("only active motor mode 1 with unit weight is supported")
        q = np.clip(vector("q"), self._q_min, self._q_max)
        dq, tau, kp, kd = (vector(name) for name in ("dq", "tau", "kp", "kd"))
        # The existing plant's PD law assumes zero target velocity; the added
        # feedforward term gives the equivalent kd * (dq_des - dq_measured).
        target = JointTarget(q_des=q, kp=kp, kd=kd, tau_ff=tau + kd * dq)
        if generation < self._generation:
            if self._referee_balance:
                raise _StalePermissionFrame("stale_generation")
            raise _StaleGeneration("command predates the current reset generation")
        return target

    def _command_source_deadline(self, record: dict[str, Any], now: float) -> float:
        deadline = now + self._timeout
        if not self._referee_balance:
            return deadline
        epoch = record.get("permission_epoch")
        restricted = record.get("restricted")
        stamp = record.get("source_stamp_ns")
        if (
            type(epoch) is not int or not 0 <= epoch <= UINT64_MAX
            or type(restricted) is not bool
            or type(stamp) is not int or not 0 <= stamp <= UINT64_MAX
        ):
            raise ValueError("expected command permission and source tags")
        if epoch != self._permission_epoch or restricted != self._restricted:
            raise _StalePermissionFrame("stale_permission")
        sent = self._state_sources.get(stamp)
        if sent is None or stamp <= self._last_command_source or now >= sent + self._timeout:
            raise _StalePermissionFrame("stale_source")
        self._last_command_source = stamp
        return sent + self._timeout

    def _advance_permission_epoch(self) -> None:
        self._permission_epoch += 1
        self._restricted_epoch_steps = self._restricted_epoch_balance_applied_steps = 0
        self._hold = self._latest = None
        self._state_sources.clear()
        self._highest_issued_source = -1
        self._last_command_source = -1
        self._command_deadline = -math.inf
        # The next sample must announce the changed permission even at a low state rate.
        self._state.next = self._warm_state.next = None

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
            self._hold = self._latest = None
            self._unavailable_reason = "reset"
            self._unavailable_events["reset"] += 1
            self._reference_yaw = None
            self._generation += self._plant.reset_count - self._last_reset_count
            self._last_reset_count = self._plant.reset_count

    def _receive(self, now: float) -> None:
        self._check_reset()
        was_connected = self._link.connected
        if not was_connected:
            self._latest = None
            self._state_sources.clear()
        frame_errors = self._link.frame_errors
        records = self._link.receive()
        if not was_connected and self._link.connected:
            self._unavailable_reason = "no_command"
            self._last_accepted_at = None
            if self._game_controller is not None:
                self.publish_game_controller(self._game_controller)
        for record in records:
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
            self._latest = None
        elif self._latest is not None and now >= self._command_deadline:
            self._unavailable_reason = "expired"
            self._unavailable_events["expired"] += 1
            self._latest = None

    def publish_game_controller(self, packet: bytes) -> None:
        """Relay official public referee bytes; the hardware endpoint cannot alter them."""
        if not isinstance(packet, bytes) or len(packet) != 198 or not packet.startswith(b"RGme\x13"):
            raise ValueError("expected a 198-byte v19 GameController packet")
        self.flush_observations()
        self._game_controller = packet
        self._link.publish({"type": "game_controller", "version": VERSION, "data": packet})

    def before_step(self, *, enabled: bool = True) -> None:
        now = time.monotonic()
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

    def after_step(self) -> None:
        self._check_reset()
        if self._restricted:
            self._sample_restricted_root_pose()
        now = self._plant.sim_time
        rgbd_now = time.monotonic() if self._rgbd_renderer is not None else now
        self._sample(self._state, self._observation, now, warmup=False, rgbd_now=rgbd_now)

    def warmup(self, *, clock_s: float | None = None) -> None:
        """Stream with frozen physics but a moving ROS clock for controller startup.

        Pass the same elapsed warmup time to every seat in a match. The final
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
        self._receive(now)
        rgbd_now = now if self._rgbd_renderer is not None else elapsed
        self._sample(self._warm_state, self._warm_observation, now, warmup=True, rgbd_now=rgbd_now)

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
        future, connection, captured_at = pending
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
        self._link.publish(message)
        self.observation_count += 1
        self._link.flush()

    def _forwarded_data(self) -> mujoco.MjData:
        if self._sensor_data is not None:
            return self._sensor_data()
        data = self._private_data
        assert data is not None
        mujoco.mj_copyData(data, self._model, self._plant.data)
        mujoco.mj_forward(self._model, data)
        return data

    def _sample(
        self, state: _Cadence, observation: _Cadence, now: float, *, warmup: bool, rgbd_now: float,
    ) -> None:
        rgbd_cadence = self._warm_rgbd_cadence if warmup else self._rgbd_cadence
        # Keep camera slots staggered even when the seats connect at different times.
        camera_due = rgbd_cadence is not None and rgbd_cadence.due(rgbd_now)
        if not self._link.connected:
            self._collect_observation(wait=False)
            return
        renderer = self._rgbd_renderer
        pipeline = self._observation_pipeline
        session = self._generation, self._link.connections
        state_due, observation_due = state.due(now), observation.due(now)
        if self._camera_on_observation and observation_due:
            camera_due = True
        self._collect_observation(wait=state_due or observation_due or camera_due)
        if state_due or observation_due or camera_due:
            stamp = self.ros_clock_ns
            data = self._forwarded_data() if (state_due or camera_due or pipeline is None) else None
            if state_due:
                assert data is not None
                if self._referee_balance and stamp > self._highest_issued_source:
                    queued_at = time.monotonic()
                    while self._state_sources:
                        oldest = next(iter(self._state_sources))
                        if queued_at < self._state_sources[oldest] + self._timeout:
                            break
                        self._state_sources.popitem(last=False)
                    self._state_sources[stamp] = queued_at
                    self._highest_issued_source = stamp
                self._link.publish(self._state_message(data, stamp, warmup=warmup))
                self.state_count += 1
                self._last_state_stamp_ns = stamp
                self._link.flush()
            if observation_due:
                if pipeline is None:
                    assert data is not None
                    self._link.publish(self._observation_message(data, stamp, self._generation))
                    self.observation_count += 1
                    self._link.flush()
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
                        lambda snapshot: self._observation_message(snapshot, stamp, generation),
                    )
                    self._pending_observation = future, self._link.connections, captured_at
                    self._observation_submitted += 1
            if camera_due:
                assert data is not None
                if renderer is None:
                    frame = self._camera_message(data, stamp)
                    self.flush_observations()
                    self._link.publish(frame)
                    self.camera_count += 1
                else:
                    renderer.submit(self._camera, data, self._camera_metadata(data, stamp), session, rgbd_now)
        if renderer is not None:
            frame = renderer.take(self._camera, session, rgbd_now)
            if frame is not None:
                self.flush_observations()
                self._link.publish(frame)
                self.camera_count += 1
        self._link.flush()

    def _state_message(self, data: mujoco.MjData, stamp: int, *, warmup: bool = False) -> dict[str, Any]:
        raw_quat = data.sensor(self._orientation).data
        if self._reference_yaw is None:
            self._reference_yaw = _rpy(raw_quat)[2]
        half = -self._reference_yaw / 2
        reference_quat = np.array([math.cos(half), 0.0, 0.0, math.sin(half)])
        quat = np.empty(4, dtype=np.float64)
        mujoco.mju_mulQuat(quat, reference_quat, raw_quat)
        head = self._plant.profile.head_joints
        positions = data.qpos[self._positions].tolist()
        message = {
            "type": "state", "version": VERSION, "stamp_ns": stamp,
            "sim_time_ns": round(data.time * 1e9),
            "generation": self._generation, "warmup": warmup,
            "joint_names": list(self._plant.profile.actuator_names),
            "q": positions, "dq": data.qvel[self._velocities].tolist(),
            "ddq": data.qacc[self._velocities].tolist(),
            "tau_est": data.actuator_force[self._actuators].tolist(),
            "head": [positions[self._plant.profile.actuator_names.index(name)] for name in head or ()],
            "rpy": _rpy(quat), "quaternion": quat.tolist(),
            "gyro": data.sensor(self._gyro).data.tolist(),
            "acc": data.sensor(self._accel).data.tolist(),
        }
        if self._referee_balance:
            message.update(permission_epoch=self._permission_epoch, restricted=self._restricted)
        return message

    def _camera_message(self, data: mujoco.MjData, stamp: int) -> dict[str, Any]:
        calibration = self._plant.profile.camera
        width, height = calibration.image_size
        if self._renderer is None:
            self._renderer = mujoco.Renderer(self._model, width=width, height=height)
        renderer = self._renderer
        renderer.update_scene(data, camera=self._camera)
        rgb = renderer.render().tobytes()
        renderer.enable_depth_rendering()
        try:
            depth = renderer.render().astype("<f4", copy=False).tobytes()
        finally:
            renderer.disable_depth_rendering()
        return dict(self._camera_metadata(data, stamp), rgb=rgb, depth=depth)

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

    def _observation_message(self, data: mujoco.MjData, stamp: int, generation: int) -> dict[str, Any]:
        assert self._observer is not None
        payload = self._observer(data)
        x, y = data.xpos[self._root, :2]
        yaw = _rpy(data.xquat[self._root])[2]
        return {
            **payload, "type": "observation", "version": VERSION, "stamp_ns": stamp,
            "sim_time_ns": round(data.time * 1e9), "generation": generation,
            "self_pose": team_field_pose(x, y, yaw, team_id=self._team_id),
        }


def _rpy(quat: np.ndarray) -> list[float]:
    w, x, y, z = quat
    return [
        math.atan2(2 * (w * x + y * z), 1 - 2 * (x * x + y * y)),
        math.asin(max(-1.0, min(1.0, 2 * (w * y - z * x)))),
        math.atan2(2 * (w * z + x * y), 1 - 2 * (y * y + z * z)),
    ]
