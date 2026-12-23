"""Manifest-driven, single-input locomotion inference for simulation."""

from functools import partial
from math import floor
from pathlib import Path

import numpy as np
import yaml

from ...contracts import BackendKind, JointTarget, SkillKind, SkillPhase, SkillSpec
from .base import ReceiptTracker, float_param


_TERMS = {
    "joint_pos_rel", "joint_vel", "base_ang_vel", "projected_gravity",
    "velocity_command", "last_action",
}


class OnnxPolicySkillPack:
    """A CPU policy taking one batched float32 observation vector."""

    @classmethod
    def factory(cls, manifest_path: Path):
        """Build a SkillRegistry factory from a versioned skill manifest."""
        path = Path(manifest_path).resolve()
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(config, dict) or config.get("schema_version") != 1:
            raise ValueError("expected ONNX skill manifest schema_version: 1")
        terms = config["observations"]
        if not isinstance(terms, list) or not terms or any(term not in _TERMS for term in terms):
            raise ValueError(f"observations must name supported terms: {sorted(_TERMS)}")
        rate = float(config["rate_hz"])
        if not np.isfinite(rate):
            raise ValueError("rate_hz must be finite")
        spec = SkillSpec(
            name=config["name"], kind=SkillKind.STREAMING, rate_hz=rate,
            priority=int(config.get("priority", 10)), required_sensors=("proprio",),
            backends=(BackendKind.MUJOCO,),
            params={key: {"type": "number"} for key in ("vx", "vy", "vtheta")}
            if "velocity_command" in terms else {},
        )
        factory = partial(cls, spec=spec, config=config, model_path=path.parent / config["model"])
        factory.spec = spec
        return factory

    def __init__(self, context, *, spec, config, model_path):
        try:
            import onnxruntime as ort
        except ImportError as exc:
            raise RuntimeError("ONNX skills require the optional [onnx] extra") from exc

        self.spec = spec
        self.profile = context.asset.profile
        joints = config["joints"]
        if not isinstance(joints, list) or not joints or len(set(joints)) != len(joints):
            raise ValueError("joints must be a nonempty list of unique actuator names")
        self._joint_indices = np.array([self.profile.actuator_names.index(name) for name in joints])
        self._terms = config["observations"]
        self._scale = np.broadcast_to(np.asarray(config["action_scale"], dtype=float), (len(joints),))
        self._nominal = np.asarray(self.profile.default_joint_positions, dtype=float)
        self._offset = np.broadcast_to(
            np.asarray(config.get("action_offset", self._nominal[self._joint_indices]), dtype=float),
            (len(joints),),
        )
        if not np.all(np.isfinite(self._scale)) or not np.all(np.isfinite(self._offset)):
            raise ValueError("action scale and offset must be finite")
        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        self._session = context.resource(
            f"onnx:{model_path.resolve()}",
            lambda: ort.InferenceSession(str(model_path), options, providers=["CPUExecutionProvider"]),
        )
        inputs, outputs = self._session.get_inputs(), self._session.get_outputs()
        input_size = sum(len(joints) if term in {"joint_pos_rel", "joint_vel", "last_action"} else 3
                         for term in self._terms)
        for nodes, size, label in ((inputs, input_size, "input"), (outputs, len(joints), "output")):
            if len(nodes) != 1 or nodes[0].type != "tensor(float)":
                raise ValueError(f"policy must expose one float32 {label}")
            shape = nodes[0].shape
            if len(shape) != 2 or (isinstance(shape[0], int) and shape[0] != 1) or shape[1] != size:
                raise ValueError(f"policy {label} must have shape [batch, {size}], got {shape}")
        self._input, self._output = inputs[0].name, outputs[0].name
        self._tracker = ReceiptTracker(spec.name)
        self._last_action = np.zeros(len(joints), dtype=np.float32)
        self._target = JointTarget(self._nominal)
        self._next_inference = None

    def reset(self):
        self._tracker.reset()
        self._last_action.fill(0)
        self._next_inference = None

    def _velocity(self, command):
        return [
            float_param(command, name, default=0.0, **dict(zip(
                ("low", "high"), self.profile.velocity_limits.get(name, (None, None))
            )))
            for name in ("vx", "vy", "vtheta")
        ]

    def can_enter(self, observation, command):
        if observation.proprio.dof_count != self.profile.dof_count:
            return False, "dof_mismatch"
        if "velocity_command" in self._terms:
            try:
                self._velocity(command)
            except ValueError as exc:
                return False, f"invalid_params:{exc}"
        return True, ""

    def on_enter(self, observation, command):
        self._last_action.fill(0)
        self._next_inference = None

    def step(self, observation, command):
        now = observation.sim_time
        if self._next_inference is not None and now + 1e-9 < self._next_inference:
            self._tracker.emit(command.seq, SkillPhase.RUNNING, sim_time=now)
            return self._target
        period = 1 / self.spec.rate_hz
        deadline = now if self._next_inference is None else self._next_inference
        self._next_inference = deadline + period * (1 + max(0, floor((now + 1e-9 - deadline) / period)))
        proprio = observation.proprio
        joints = self._joint_indices
        values = {
            "joint_pos_rel": (proprio.dof_pos - self._nominal)[joints],
            "joint_vel": proprio.dof_vel[joints],
            "base_ang_vel": proprio.base_ang_vel,
            "projected_gravity": proprio.projected_gravity,
            "last_action": self._last_action,
        }
        if "velocity_command" in self._terms:
            values["velocity_command"] = self._velocity(command)
        obs = np.concatenate([values[term] for term in self._terms]).astype(np.float32)
        action = self._session.run([self._output], {self._input: obs[None, :]})[0][0]
        if not np.all(np.isfinite(action)):
            self._tracker.emit(command.seq, SkillPhase.FAILED, reason="nonfinite_policy_action",
                               sim_time=observation.sim_time)
            return JointTarget(self._nominal)
        self._last_action = action
        target = self._nominal.copy()
        target[joints] = self._offset + self._scale * action
        self._tracker.emit(command.seq, SkillPhase.RUNNING, sim_time=observation.sim_time)
        self._target = JointTarget(target)
        return self._target

    def status(self):
        return self._tracker.status()

    def on_exit(self, reason):
        current = self.status()
        if not current.terminal:
            self._tracker.emit(current.seq, SkillPhase.PREEMPTED, reason=reason, sim_time=current.sim_time)
