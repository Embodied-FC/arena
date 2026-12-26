"""Multi-robot MuJoCo scene (MuJoCo 4 ``MjSpec``).

One compiled model, one ``MjData``: robots and ball share contacts, which is what
makes a match a match.  Each robot still gets its own :class:`MujocoPlant`
(prefix + binding), so skill packs and the gateway see a normal single-robot
body.
"""

from __future__ import annotations

import math
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Mapping

import mujoco
import numpy as np

from ...contracts import WorldPose
from ...robot.assets.registry import RobotAsset
from .batch_pd import BatchPD
from .plant import MujocoPlant

BALL_RADIUS_M = 0.11
BALL_MASS_KG = 0.41

# The shared hardware match world uses the calibrated pitch solver.
MATCH_PHYSICS_OPTIONS = dict(timestep="0.001", tolerance="1e-6", impratio="10", solver="Newton")

# Legacy turf-force calibration; its reference mass is not the MJCF ball mass.
BALL_DRAG_MASS = 0.45
BALL_DRAG_K = 0.5
BALL_DRAG_EPSILON = 0.05
BALL_DRAG_MU0 = 0.001
BALL_DRAG_G = 9.81
BALL_DRAG_VEL_MIN = 1.0e-4


@dataclass(frozen=True, slots=True)
class SceneRobotSpec:
    robot_id: str
    asset: RobotAsset
    team_id: int = 0
    pose: WorldPose = WorldPose(0.0, 0.0, 0.0)
    prefix: str = ""
    model_path: Path | None = None


class MujocoScene:
    """Builds and steps a shared multi-robot scene."""

    def __init__(
        self, *, timestep: float | None = None, base_xml: Path | None = None,
        configure_robot_spec: Callable[[mujoco.MjSpec, SceneRobotSpec], None] | None = None,
    ) -> None:
        self._timestep = timestep
        self._base_xml = Path(base_xml) if base_xml is not None else None
        self._configure_robot_spec = configure_robot_spec
        self._robots: list[SceneRobotSpec] = []
        self._ball: dict[str, object] | None = None
        self._model: mujoco.MjModel | None = None
        self._data: mujoco.MjData | None = None
        self._plants: dict[str, MujocoPlant] = {}
        self._prefix_by_robot: dict[str, str] = {}
        self._ball_body_id: int | None = None
        self._built = False
        self._sensor_data: mujoco.MjData | None = None
        self._sampling = False
        self._sensor_sample_key: tuple[float, tuple[int, ...]] | None = None
        self._batch_pd: BatchPD | None = None
        self._batch_pd_substeps = 0
        self._pose_holds: dict[MujocoPlant, np.ndarray] = {}

    # -- building --------------------------------------------------------
    def add_robot(
        self,
        asset: RobotAsset,
        *,
        robot_id: str,
        team_id: int = 0,
        pose: WorldPose | None = None,
        prefix: str | None = None,
        model_path: Path | None = None,
    ) -> SceneRobotSpec:
        if self._built:
            raise RuntimeError("scene is already built; create a new MujocoScene to add robots")
        if any(spec.robot_id == robot_id for spec in self._robots):
            raise ValueError(f"duplicate robot_id {robot_id!r}")
        resolved_prefix = (
            prefix
            if prefix is not None
            else ("" if not self._robots else f"r{len(self._robots) + 1}_")
        )
        spec = SceneRobotSpec(
            robot_id=robot_id,
            asset=asset,
            team_id=int(team_id),
            pose=pose or WorldPose(0.0, 0.0, 0.0),
            prefix=resolved_prefix,
            model_path=Path(model_path) if model_path is not None else None,
        )
        self._robots.append(spec)
        return spec

    def add_ball(
        self,
        *,
        radius: float = BALL_RADIUS_M,
        mass: float = BALL_MASS_KG,
        position: tuple[float, float, float] | None = None,
        name: str = "ball",
    ) -> None:
        if self._built:
            raise RuntimeError("scene is already built")
        if radius <= 0.0 or mass <= 0.0:
            raise ValueError("ball radius and mass must be positive")
        self._ball = {
            "name": name,
            "radius": float(radius),
            "mass": float(mass),
            "position": (
                (0.0, 0.0, float(radius))
                if position is None
                else (float(position[0]), float(position[1]), float(position[2]))
            ),
        }

    def build(self) -> "MujocoScene":
        if self._built:
            return self
        if not self._robots:
            raise ValueError("scene needs at least one robot")
        base = self._robots[0]
        if self._base_xml is not None:
            # A dressed pitch (or any robot-free scene) already exists; attach
            # every robot into it instead of using a robot as the base model.
            model_spec = mujoco.MjSpec.from_file(str(self._base_xml))
            for index, entry in enumerate(self._robots):
                # Every attached robot gets a prefix so their asset names cannot collide.
                prefix = entry.prefix or f"r{index + 1}_"
                self._prefix_by_robot[entry.robot_id] = prefix
                self._attach_robot(model_spec, entry, prefix)
        else:
            model_spec = self._robot_spec(base, keep_environment=True)
            world = model_spec.worldbody
            plane = mujoco.mjtGeom.mjGEOM_PLANE
            if not any(geom.type == plane for geom in world.geoms):
                # With no supplied world, practice runs on a bare horizontal floor.
                world.add_geom(type=plane, size=[0.0, 0.0, 1.0], condim=1, friction=[0.8, 0.005, 0.0001])
            for entry in self._robots[1:]:
                self._attach_robot(model_spec, entry, entry.prefix)
        if self._ball is not None:
            body = model_spec.worldbody.add_body()
            body.name = str(self._ball["name"])
            body.pos = list(self._ball["position"])  # type: ignore[arg-type]
            joint = body.add_freejoint()
            joint.name = f"{self._ball['name']}_free"
            geom = body.add_geom()
            geom.name = f"{self._ball['name']}_geom"
            geom.type = mujoco.mjtGeom.mjGEOM_SPHERE
            geom.size = [float(self._ball["radius"]), 0.0, 0.0]
            geom.mass = float(self._ball["mass"])
            geom.friction = [0.8, 0.005, 0.0001]

        # Keep robot-specific bodies and materials, but compile identical mesh
        # and texture assets only once across attached robots.
        model_spec.dedup_assets()
        self._model = model_spec.compile()
        assert self._model is not None
        if self._timestep is not None:
            self._model.opt.timestep = float(self._timestep)
        self._data = mujoco.MjData(self._model)
        for entry in self._robots:
            self._plants[entry.robot_id] = MujocoPlant(
                entry.asset,
                robot_id=entry.robot_id,
                model=self._model,
                data=self._data,
                prefix=self._prefix_by_robot.get(entry.robot_id, entry.prefix),
            )
        if self._ball is not None:
            self._ball_body_id = int(self._model.body(str(self._ball["name"])).id)
        self._built = True
        self.reset()
        self._batch_pd = BatchPD.create(self._model, self._data, tuple(self._plants.values()))
        return self

    def _attach_robot(self, model_spec: mujoco.MjSpec, entry: SceneRobotSpec, prefix: str) -> None:
        child = self._robot_spec(entry, keep_environment=False)
        # The world has one clock and solver; standalone options belong only
        # to a model run on its own, not to a robot attached to a match.
        child.option = model_spec.option
        frame = model_spec.worldbody.add_frame(pos=[entry.pose.x, entry.pose.y, 0.0])
        model_spec.attach(child, prefix=prefix, frame=frame)

    def _robot_spec(self, entry, *, keep_environment: bool):
        spec = mujoco.MjSpec.from_file(str(entry.model_path or entry.asset.model_path))
        world = spec.worldbody
        for body in list(world.bodies):
            if body.name != entry.asset.profile.root_body_name:
                spec.delete(body)
        if not keep_environment:
            # Attached robots inherit the parent scene's global solver capacities.
            spec.njmax = -1
            spec.nconmax = -1
            for decoration in (*world.geoms, *world.lights, *world.cameras, *world.sites):
                spec.delete(decoration)
        if self._configure_robot_spec is not None:
            self._configure_robot_spec(spec, entry)
        return spec

    # -- accessors -------------------------------------------------------
    @property
    def model(self) -> mujoco.MjModel:
        self._require_built()
        assert self._model is not None
        return self._model

    def qpos_layout(self) -> list[dict[str, int | float | str | list[float]]]:
        """Describe which compiled joint owns each segment of a recorded pose."""
        model = self.model
        layout: list[dict[str, int | float | str | list[float]]] = []
        for joint_id in range(model.njnt):
            body_id = int(model.jnt_bodyid[joint_id])
            kind = int(model.jnt_type[joint_id])
            address = int(model.jnt_qposadr[joint_id])
            entry: dict[str, int | float | str | list[float]] = {
                "address": address, "type": kind,
                "body": model.body(body_id).name or body_id,
                "joint": model.joint(joint_id).name,
            }
            if kind != mujoco.mjtJoint.mjJNT_FREE:
                entry["position"] = model.jnt_pos[joint_id].tolist()
            if kind in (mujoco.mjtJoint.mjJNT_HINGE, mujoco.mjtJoint.mjJNT_SLIDE):
                # An unchanged joint name can still represent the opposite motion.
                entry["axis"] = model.jnt_axis[joint_id].tolist()
                entry["reference"] = float(model.qpos0[address])
            layout.append(entry)
        return layout

    def body_layout(self) -> list[dict]:
        """Keep the kinematic tree, including fixed links between moving joints."""
        model = self.model
        layout = []
        for index in range(1, model.nbody):
            parent = int(model.body_parentid[index])
            if parent == 0:
                # A free root's world transform comes from the recorded pose,
                # not the kickoff formation of the new match.
                continue
            layout.append({
                "body": model.body(index).name or index,
                "parent": model.body(parent).name or parent,
                "position": model.body_pos[index].tolist(),
                "quaternion": model.body_quat[index].tolist(),
            })
        return layout

    @property
    def data(self) -> mujoco.MjData:
        self._require_built()
        assert self._data is not None
        return self._data

    @property
    def plants(self) -> Mapping[str, MujocoPlant]:
        self._require_built()
        return dict(self._plants)

    @property
    def robots(self) -> tuple[SceneRobotSpec, ...]:
        return tuple(self._robots)

    def plant(self, robot_id: str) -> MujocoPlant:
        try:
            return self._plants[robot_id]
        except KeyError as exc:
            raise KeyError(f"unknown robot {robot_id!r}") from exc

    @property
    def sim_time(self) -> float:
        return float(self.data.time)

    @property
    def batch_pd_substeps(self) -> int:
        """Number of scene substeps whose controls were written by the native kernel."""
        return self._batch_pd_substeps

    def team_of(self, robot_id: str) -> int:
        return next(spec.team_id for spec in self._robots if spec.robot_id == robot_id)

    def robot_pose(self, robot_id: str) -> WorldPose:
        return self.plant(robot_id).world_pose()

    @property
    def ball_body_id(self) -> int | None:
        return self._ball_body_id

    def ball_position(self) -> tuple[float, float, float] | None:
        if self._ball_body_id is None:
            return None
        # The ball is a world-root free joint. mj_step integrates qpos but
        # leaves xpos and solved contacts at the beginning of the step.
        address = int(self.model.body_jntadr[self._ball_body_id])
        start = int(self.model.jnt_qposadr[address])
        x, y, z = self.data.qpos[start : start + 3]
        return (float(x), float(y), float(z))

    def ball_contact_position(self) -> tuple[float, float, float] | None:
        """World position at which the current contacts were solved."""
        if self._ball_body_id is None:
            return None
        position = self.data.xpos[self._ball_body_id]
        return (float(position[0]), float(position[1]), float(position[2]))

    def ball_velocity(self) -> tuple[float, float, float] | None:
        if self._ball is None:
            return None
        joint_id = int(self.model.body(str(self._ball["name"])).jntadr[0])
        address = int(self.model.jnt_dofadr[joint_id])
        velocity = self.data.qvel[address : address + 3]
        return (float(velocity[0]), float(velocity[1]), float(velocity[2]))

    @contextmanager
    def sensor_batch(self) -> Iterator[None]:
        """Scope a set of read-only sensor calls on the simulation thread."""
        was_sampling = self._sampling
        self._sampling = True
        self._sensor_sample_key = None
        try:
            yield
        finally:
            self._sampling = was_sampling
            self._sensor_sample_key = None

    def forwarded_sensor_data(self) -> mujoco.MjData:
        """Borrow sensor data without mutating live physics or retaining the result.

        The caller must only read it and must not write directly to live MjData
        within a batch. Outside a batch every call refreshes the scratch data.
        """
        model, data = self.model, self.data
        if self._sensor_data is None:
            self._sensor_data = mujoco.MjData(model)
        key = None
        if self._sampling:
            key = float(data.time), tuple(plant.reset_count for plant in self._plants.values())
        if key is None or key != self._sensor_sample_key:
            # mj_step integrates qpos but leaves derived fields at the old state.
            mujoco.mj_copyData(self._sensor_data, model, data)
            mujoco.mj_forward(model, self._sensor_data)
            for plant in self._pose_holds:
                plant._sample_pose_hold(self._sensor_data)
            self._sensor_sample_key = key
        return self._sensor_data

    # -- simulation ------------------------------------------------------
    def reset(
        self, poses: Mapping[str, WorldPose] | None = None, *, keep: frozenset[str] = frozenset(),
    ) -> None:
        self._require_built()
        for entry in self._robots:
            if entry.robot_id in keep:
                continue
            self.release_robot_pose(entry.robot_id)
            pose = (poses or {}).get(entry.robot_id, entry.pose)
            self._plants[entry.robot_id].reset(pose)
        if self._ball is not None:
            self._reset_ball()
        mujoco.mj_forward(self.model, self.data)

    def hold_robot_pose(self, robot_id: str) -> None:
        """Support one robot at its current pose until release or a scene reset."""
        plant = self.plant(robot_id)
        if plant not in self._pose_holds:
            self._pose_holds[plant] = plant._capture_pose()
        plant._enforce_pose_hold(self._pose_holds[plant])
        self._sensor_sample_key = None

    def release_robot_pose(self, robot_id: str) -> None:
        """Resume integration at the held pose, without a controller reset."""
        if self._pose_holds.pop(self.plant(robot_id), None) is not None:
            self._sensor_sample_key = None

    def place_ball(
        self,
        position: tuple[float, float, float],
        *,
        velocity: tuple[float, float, float] | None = None,
    ) -> None:
        """Referee/administrator placement (never exposed to pilots)."""

        self._require_built()
        ball_body_id = self._ball_body_id
        if ball_body_id is None:
            raise RuntimeError("scene has no ball")
        assert self._data is not None and self._model is not None
        joint_id = int(self._model.body_jntadr[ball_body_id])
        qpos_address = int(self._model.jnt_qposadr[joint_id])
        qvel_address = int(self._model.jnt_dofadr[joint_id])
        x, y, z = (float(value) for value in position)
        self._data.qpos[qpos_address : qpos_address + 7] = (x, y, z, 1.0, 0.0, 0.0, 0.0)
        if velocity is None:
            self._data.qvel[qvel_address : qvel_address + 6] = 0.0
        else:
            vx, vy, vz = (float(value) for value in velocity)
            self._data.qvel[qvel_address : qvel_address + 6] = (vx, vy, vz, 0.0, 0.0, 0.0)
        self._data.xfrc_applied[ball_body_id, :3] = 0.0
        self._sensor_sample_key = None
        mujoco.mj_forward(self._model, self._data)

    def _reset_ball(self) -> None:
        assert self._ball is not None and self._data is not None and self._model is not None
        ball_body_id = self._ball_body_id
        assert ball_body_id is not None
        joint_id = int(self._model.body_jntadr[ball_body_id])
        qpos_address = int(self._model.jnt_qposadr[joint_id])
        qvel_address = int(self._model.jnt_dofadr[joint_id])
        x, y, z = self._ball["position"]  # type: ignore[misc]
        self._data.qpos[qpos_address : qpos_address + 7] = (x, y, z, 1.0, 0.0, 0.0, 0.0)
        self._data.qvel[qvel_address : qvel_address + 6] = 0.0
        self._data.xfrc_applied[ball_body_id, :3] = 0.0

    def step(self, substeps: int = 1, *, after_step=None) -> None:
        model, data = self.model, self.data
        ball_body_id = self._ball_body_id
        plants = self._plants.values()
        batch_pd = self._batch_pd
        pose_holds = self._pose_holds
        for _ in range(max(0, int(substeps))):
            batch_applied = batch_pd is not None and batch_pd.apply_control()
            if batch_applied:
                self._batch_pd_substeps += 1
            for plant in plants:
                if not batch_applied:
                    plant.apply_control()
                plant.steps += 1
            if ball_body_id is not None:
                address = model.body_dofadr[ball_body_id]
                vx, vy = data.qvel[address : address + 2]
                speed = math.hypot(vx, vy)
                force = data.xfrc_applied[ball_body_id, :3]
                if speed > BALL_DRAG_VEL_MIN:
                    accel = BALL_DRAG_MU0 * BALL_DRAG_G + BALL_DRAG_K / (speed + BALL_DRAG_EPSILON) ** 0.43
                    scale = -BALL_DRAG_MASS * accel / speed
                    force[:] = (scale * vx, scale * vy, 0.0)
                else:
                    force[:] = 0.0
            # Apply after either control path so even a live balancing command
            # cannot move the supported robot. Restore before sampling or the
            # next substep so gravity/contact never accumulates pose drift.
            for plant, pose in pose_holds.items():
                plant._enforce_pose_hold(pose)
            mujoco.mj_step(model, data)
            for plant, pose in pose_holds.items():
                plant._enforce_pose_hold(pose)
            if after_step is not None:
                with self.sensor_batch():
                    after_step()

    def _require_built(self) -> None:
        if not self._built:
            raise RuntimeError("call build() before using the scene")
