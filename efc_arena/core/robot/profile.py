"""Versioned robot model and lower-policy contracts."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

import numpy as np

from ..contracts.pose import LANDMARKS
from .release_manifest import ReleaseManifest, load_release_manifest


@dataclass(frozen=True, slots=True)
class PolicyContract:
    name: str
    observation_frame_size: int
    history_steps: int
    action_size: int
    frequency_hz: float = 50.0
    auxiliary_frame_size: int = 0
    auxiliary_history_steps: int = 0
    observation_tail_size: int = 0

    def __post_init__(self) -> None:
        for field_name in ("observation_frame_size", "history_steps", "action_size"):
            if int(getattr(self, field_name)) <= 0:
                raise ValueError(f"{self.name}.{field_name} must be positive")
        if not np.isfinite(self.frequency_hz) or self.frequency_hz <= 0.0:
            raise ValueError(f"{self.name}.frequency_hz must be positive and finite")
        auxiliary_sizes = (self.auxiliary_frame_size, self.auxiliary_history_steps)
        if any(value < 0 for value in auxiliary_sizes):
            raise ValueError(f"{self.name} auxiliary dimensions must not be negative")
        if (self.auxiliary_frame_size == 0) != (self.auxiliary_history_steps == 0):
            raise ValueError(f"{self.name} auxiliary dimensions must both be zero or both be positive")

        if self.observation_tail_size < 0:
            raise ValueError(f"{self.name}.observation_tail_size must not be negative")

    @property
    def input_size(self) -> int:
        return self.observation_frame_size * self.history_steps + self.observation_tail_size

    @property
    def auxiliary_input_size(self) -> int:
        return self.auxiliary_frame_size * self.auxiliary_history_steps


@dataclass(frozen=True, slots=True)
class CameraContract:
    parent_body_name: str
    site_name: str
    position: tuple[float, float, float]
    quaternion_wxyz: tuple[float, float, float, float]
    head_point: tuple[float, float, float]
    image_size: tuple[int, int]
    intrinsics: tuple[float, float, float, float]
    optical_to_head: tuple[tuple[float, float, float, float], ...]


@dataclass(frozen=True, slots=True)
class PoseLandmark:
    """Point in a model body's local frame and ancestor shells that may cover it.

    Names refer to the robot model before a scene adds its per-player prefix.
    """

    body_name: str
    local_offset: tuple[float, float, float] = (0.0, 0.0, 0.0)
    occlusion_ancestors: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.body_name:
            raise ValueError("pose landmark requires a body name")
        if len(self.local_offset) != 3 or not np.isfinite(self.local_offset).all():
            raise ValueError("pose landmark offset must contain three finite values")


@dataclass(frozen=True, slots=True)
class RobotProfile:
    key: str
    family: str
    version: str
    display_name: str
    model_relpath: Path
    mesh_relpath: Path
    manifest_relpath: Path
    root_body_name: str
    root_joint_name: str | None
    head_body_name: str
    camera: CameraContract
    actuator_names: tuple[str, ...]
    policy_joint_names: tuple[str, ...]
    default_joint_positions: tuple[float, ...]
    kp: tuple[float, ...]
    kd: tuple[float, ...]
    reset_base_height: float
    physics_timestep: float
    capabilities: frozenset[str]
    policy_contracts: Mapping[str, PolicyContract]
    runtime_to_lab: tuple[int, ...] = ()
    lab_to_runtime: tuple[int, ...] = ()
    brain_joint_indices: tuple[int, ...] = ()
    velocity_limits: Mapping[str, tuple[float, float]] = field(default_factory=dict)
    head_limits: tuple[float, float] | None = None
    head_joints: tuple[str, str] | None = None  # yaw, pitch
    pose_landmarks: Mapping[str, PoseLandmark] = field(default_factory=dict)
    imu_site_name: str | None = None  # Accelerometer mount used by virtual hardware.
    placement_radius_m: float | None = None

    def __post_init__(self) -> None:
        unknown_landmarks = self.pose_landmarks.keys() - set(LANDMARKS)
        if unknown_landmarks:
            raise ValueError(f"{self.key}.pose_landmarks contains unknown points: {sorted(unknown_landmarks)}")
        dof_count = len(self.actuator_names)
        if dof_count == 0:
            raise ValueError(f"{self.key}.actuator_names must not be empty")
        if len(set(self.actuator_names)) != dof_count:
            raise ValueError(f"{self.key}.actuator_names must be unique")
        if len(set(self.policy_joint_names)) != len(self.policy_joint_names):
            raise ValueError(f"{self.key}.policy_joint_names must be unique")
        for field_name in ("default_joint_positions", "kp", "kd"):
            if len(getattr(self, field_name)) != dof_count:
                raise ValueError(f"{self.key}.{field_name} must contain {dof_count} values")
            if not np.isfinite(np.asarray(getattr(self, field_name), dtype=np.float64)).all():
                raise ValueError(f"{self.key}.{field_name} must contain finite values")
        if any(value < 0.0 for value in self.kp) or any(value < 0.0 for value in self.kd):
            raise ValueError(f"{self.key}.kp and kd must not contain negative gains")
        if not np.isfinite(self.reset_base_height) or self.reset_base_height <= 0.0:
            raise ValueError(f"{self.key}.reset_base_height must be positive and finite")
        if not np.isfinite(self.physics_timestep) or self.physics_timestep <= 0.0:
            raise ValueError(f"{self.key}.physics_timestep must be positive and finite")
        if self.placement_radius_m is not None and (
            type(self.placement_radius_m) not in (int, float)
            or not np.isfinite(self.placement_radius_m) or self.placement_radius_m <= 0.0
        ):
            raise ValueError(f"{self.key}.placement_radius_m must be positive and finite")
        unknown = set(self.policy_joint_names) - set(self.actuator_names)
        if unknown:
            raise ValueError(f"{self.key}.policy_joint_names contains unknown joints: {sorted(unknown)}")
        for contract in self.policy_contracts.values():
            if contract.action_size > dof_count:
                raise ValueError(
                    f"{self.key}.{contract.name} outputs {contract.action_size}, but profile only has {dof_count} joints"
                )
        mapping_size = len(self.policy_joint_names)
        if bool(self.runtime_to_lab) != bool(self.lab_to_runtime):
            raise ValueError(f"{self.key} must define runtime_to_lab and lab_to_runtime together")
        if self.runtime_to_lab:
            expected = set(range(mapping_size))
            if len(self.runtime_to_lab) != mapping_size or set(self.runtime_to_lab) != expected:
                raise ValueError(f"{self.key}.runtime_to_lab must be a {mapping_size}-element permutation")
            if len(self.lab_to_runtime) != mapping_size or set(self.lab_to_runtime) != expected:
                raise ValueError(f"{self.key}.lab_to_runtime must be a {mapping_size}-element permutation")
            if any(self.runtime_to_lab[self.lab_to_runtime[index]] != index for index in range(mapping_size)):
                raise ValueError(f"{self.key}.runtime_to_lab and lab_to_runtime must be inverse permutations")
        if self.brain_joint_indices:
            if len(set(self.brain_joint_indices)) != len(self.brain_joint_indices):
                raise ValueError(f"{self.key}.brain_joint_indices must be unique")
            if min(self.brain_joint_indices) < 0 or max(self.brain_joint_indices) >= dof_count:
                raise ValueError(f"{self.key}.brain_joint_indices contains an out-of-range joint")

    @property
    def dof_count(self) -> int:
        return len(self.actuator_names)

    @property
    def policy_joint_indices(self) -> tuple[int, ...]:
        return tuple(self.actuator_names.index(name) for name in self.policy_joint_names)

    def model_path(self, root_dir: Path) -> Path:
        return (root_dir / self.model_relpath).resolve()

    def mesh_dir(self, root_dir: Path) -> Path:
        return (root_dir / self.mesh_relpath).resolve()

    def manifest(self, root_dir: Path) -> ReleaseManifest:
        return load_release_manifest((root_dir / self.manifest_relpath).resolve())

    def to_payload(self) -> dict[str, Any]:
        """Versioned joint and controller configuration for training exporters."""
        return {
            "schema_version": 1,
            "key": self.key,
            "actuator_names": list(self.actuator_names),
            "policy_joint_names": list(self.policy_joint_names),
            "default_joint_positions": list(self.default_joint_positions),
            "kp": list(self.kp),
            "kd": list(self.kd),
            "physics_timestep": self.physics_timestep,
            "reset_base_height": self.reset_base_height,
            "velocity_limits": {name: list(bounds) for name, bounds in self.velocity_limits.items()},
            "head_limits": list(self.head_limits) if self.head_limits is not None else None,
            "runtime_to_lab": list(self.runtime_to_lab),
            "lab_to_runtime": list(self.lab_to_runtime),
        }

    def export(self, path: Path) -> None:
        path = Path(path)
        if path.suffix == ".json":
            payload = json.dumps(self.to_payload(), indent=2, allow_nan=False) + "\n"
        elif path.suffix in (".yaml", ".yml"):
            import yaml

            payload = yaml.safe_dump(self.to_payload(), sort_keys=False)
        else:
            raise ValueError("profile export requires a .json, .yaml, or .yml path")
        path.write_text(payload, encoding="utf-8")

    def bind_model(self, model: Any, prefix: str = "") -> "RobotModelBinding":
        import mujoco

        full = lambda name: f"{prefix}{name}" if prefix else name
        actuator_ids = tuple(_lookup_id(model, "actuator", full(name)) for name in self.actuator_names)
        joint_ids = tuple(_lookup_id(model, "joint", full(name)) for name in self.actuator_names)
        body_id = _lookup_id(model, "body", full(self.root_body_name))
        root_joint_id = (
            _lookup_id(model, "joint", full(self.root_joint_name))
            if self.root_joint_name is not None
            else int(model.body_jntadr[body_id])
        )
        if (body_id == 0 or model.body_parentid[body_id] != 0 or root_joint_id < 0
                or model.jnt_bodyid[root_joint_id] != body_id
                or model.jnt_type[root_joint_id] != mujoco.mjtJoint.mjJNT_FREE):
            raise ValueError(f"body {full(self.root_body_name)!r} must own the root free joint")
        tree = model.body_rootid == body_id
        for name, joint_id in zip(self.actuator_names, joint_ids):
            if not tree[model.jnt_bodyid[joint_id]]:
                raise ValueError(f"joint {full(name)!r} must belong to the robot's body tree")
            if int(model.jnt_type[joint_id]) not in (mujoco.mjtJoint.mjJNT_HINGE, mujoco.mjtJoint.mjJNT_SLIDE):
                raise ValueError(f"joint {full(name)!r} must be a scalar hinge or slide")
        head_id = _lookup_id(model, "body", full(self.head_body_name))
        camera_body_id = _lookup_id(model, "body", full(self.camera.parent_body_name))
        camera_site_id = _lookup_id(model, "site", full(self.camera.site_name))
        if not tree[head_id] or not tree[camera_body_id] or model.site_bodyid[camera_site_id] != camera_body_id:
            raise ValueError(f"{self.key}: head and camera must be mounted on the robot's body tree")
        return RobotModelBinding(
            profile=self,
            prefix=prefix,
            actuator_ids=actuator_ids,
            joint_ids=joint_ids,
            qpos_addresses=tuple(int(model.jnt_qposadr[joint_id]) for joint_id in joint_ids),
            qvel_addresses=tuple(int(model.jnt_dofadr[joint_id]) for joint_id in joint_ids),
            root_body_id=body_id,
            root_joint_id=root_joint_id,
            root_qpos_address=int(model.jnt_qposadr[root_joint_id]),
            root_qvel_address=int(model.jnt_dofadr[root_joint_id]),
            head_body_id=head_id,
            camera_site_id=camera_site_id,
        )


@dataclass(frozen=True, slots=True)
class RobotModelBinding:
    profile: RobotProfile
    prefix: str
    actuator_ids: tuple[int, ...]
    joint_ids: tuple[int, ...]
    qpos_addresses: tuple[int, ...]
    qvel_addresses: tuple[int, ...]
    root_body_id: int
    root_joint_id: int
    root_qpos_address: int
    root_qvel_address: int
    head_body_id: int
    camera_site_id: int


def _lookup_id(model: Any, kind: str, name: str) -> int:
    try:
        return int(getattr(model, kind)(name).id)
    except (KeyError, ValueError, AttributeError) as exc:
        raise ValueError(f"{kind} {name!r} required by robot profile is missing") from exc
