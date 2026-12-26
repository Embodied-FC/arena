"""Pack browser poses and visual geometry from the same compiled MuJoCo scene."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import math
from collections import defaultdict
from dataclasses import dataclass
from threading import Lock
from typing import Callable

import mujoco
import numpy as np

from efc_arena.core.robot.assets.appearance import LEVELS, RobotAppearance
from efc_arena.web.robot_assets import PublishedRig

_MOTIONS = {
    int(mujoco.mjtJoint.mjJNT_HINGE): ("hinge", 1),
    int(mujoco.mjtJoint.mjJNT_SLIDE): ("slide", 1),
    int(mujoco.mjtJoint.mjJNT_BALL): ("ball", 4),
}
_ORIGIN = (0., 0., 0.)
_IDENTITY = (1., 0., 0., 0.)
_GEOM = mujoco.mjtGeom
_PRIMITIVES = {
    int(kind): kind.name.removeprefix("mjGEOM_").lower() for kind in (
        _GEOM.mjGEOM_BOX, _GEOM.mjGEOM_SPHERE, _GEOM.mjGEOM_ELLIPSOID,
        _GEOM.mjGEOM_CYLINDER, _GEOM.mjGEOM_CAPSULE,
    )
}
def camera_lens(camera) -> dict:
    return {"position": camera.position, "rotation": camera.quaternion_wxyz,
            "fov": math.degrees(2 * math.atan(camera.image_size[1] / (2 * camera.intrinsics[1])))}


def rig_pose(qpos, indices):
    return qpos[indices]


def _rotation(quaternion):
    out = np.empty(9)
    mujoco.mju_quat2Mat(out, quaternion)
    return out.reshape(3, 3)


def _link(parent, name, pos=_ORIGIN, quat=_IDENTITY):
    return {"parent": parent, "name": name, "pos": list(pos), "quat": list(quat),
            "joint": None, "surface": "mjcf", "axis": [0., 0., 1.]}


def _color(model, geom):
    rgba = model.geom_rgba[geom]
    material = model.geom_matid[geom]
    if material >= 0:
        # MuJoCo uses material color when the geom has its default rgba.
        if np.array_equal(rgba, np.array([.5, .5, .5, 1.], dtype=rgba.dtype)):
            rgba = model.mat_rgba[material]
        metallic, roughness = model.mat_metallic[material], model.mat_roughness[material]
    else:
        metallic = roughness = -1
    return {
        "rgba": rgba.tolist(), "metalness": float(metallic) if metallic >= 0 else 0.,
        "roughness": float(roughness) if roughness >= 0 else .65,
    }


def _mesh(model, mesh):
    v, n, f = (int(getattr(model, f"mesh_{field}adr")[mesh]) for field in ("vert", "normal", "face"))
    faces = slice(f, f + model.mesh_facenum[mesh])
    return (model.mesh_vert[v + model.mesh_face[faces]],
            model.mesh_normal[n + model.mesh_facenormal[faces]])


def _packed_mesh(model, geom, lite):
    points, normals = _mesh(model, model.geom_dataid[geom])
    transform = _rotation(model.geom_quat[geom])
    points = points @ transform.T + model.geom_pos[geom]
    normals = normals @ transform.T
    normals /= np.maximum(np.linalg.norm(normals, axis=-1, keepdims=True), 1e-12)
    # Weld CAD submillimetre detail at a distance. Keep exact local positions
    # to within 10 µm on the close LOD.
    step = 120 if lite else 1
    positions = np.rint(points * (100_000 / step)).astype(np.int64) * step
    a, b, c = positions.transpose(1, 0, 2)
    valid = np.any(np.cross(b - a, c - a), axis=1)
    positions = positions[valid]
    normals = np.rint(normals[valid] * 127).astype(np.int64)
    corners = np.concatenate((positions, normals), axis=2).reshape(-1, 6)
    values, indices = np.unique(corners, axis=0, return_inverse=True)
    faces = np.unique(indices.reshape(-1, 3), axis=0)
    return {"xyz": values[:, :3].ravel().tolist(), "normal": values[:, 3:].ravel().tolist(),
            "index": faces.ravel().tolist()}


@dataclass(slots=True)
class _ModelRig:
    model: mujoco.MjModel
    parts: list[dict]
    geometry: dict[int, int]

    def key(self):
        digest = hashlib.blake2s(digest_size=12)
        digest.update(json.dumps(self.parts, separators=(",", ":")).encode())
        for geom in self.geometry.values():
            model = self.model
            for array in (model.geom_type, model.geom_size, model.geom_pos, model.geom_quat):
                digest.update(array[geom].tobytes())
            if model.geom_type[geom] == _GEOM.mjGEOM_MESH:
                for corners in _mesh(model, model.geom_dataid[geom]):
                    digest.update(corners.tobytes())
        return f"mjcf-{digest.hexdigest()}"

    def asset(self, level):
        parts = [{**part, **(_packed_mesh(self.model, self.geometry[i], level == "lite")
                           if i in self.geometry else {"xyz": [], "normal": [], "index": []})}
                 for i, part in enumerate(self.parts)]
        return gzip.compress(json.dumps(parts, separators=(",", ":"), allow_nan=False).encode(),
                             compresslevel=5, mtime=0)


def _model_rig(model, binding):
    root = binding.root_body_id
    profile = binding.profile
    camera_parent = profile.camera.parent_body_name
    children = defaultdict(list)
    for body in range(1, model.nbody):
        if model.body_rootid[body] == root and body != root:
            children[int(model.body_parentid[body])].append(body)
    geoms = {}
    for body in [root, *(b for bodies in children.values() for b in bodies)]:
        ids = range(model.body_geomadr[body], model.body_geomadr[body] + model.body_geomnum[body])
        visible = [g for g in ids if (model.geom_type[g] in _PRIMITIVES
                   or model.geom_type[g] == _GEOM.mjGEOM_MESH) and _color(model, g)["rgba"][3] > 0.]
        # An explicit non-colliding visual suppresses debug collision shapes
        # on that body. Collision geometry is still useful for primitive MJCF.
        geoms[body] = [g for g in visible if not (model.geom_contype[g] or model.geom_conaffinity[g])] or visible

    feet = {p.body_name: p.local_offset for k, p in profile.pose_landmarks.items() if k.endswith("_toe")}
    keep = {root}
    for body, ids in geoms.items():
        name = model.body(body).name.removeprefix(binding.prefix)
        if ids or name == camera_parent or name in feet:
            while body not in keep:
                keep.add(body)
                body = int(model.body_parentid[body])
    parts, geometry, addresses = [], {}, []

    def visit(body, parent):
        if body not in keep:
            return
        name = model.body(body).name.removeprefix(binding.prefix) or f"body-{len(parts)}"
        part = (_link(parent, name) if body == root else
                _link(parent, name, model.body_pos[body], model.body_quat[body]))
        ids = range(model.body_jntadr[body], model.body_jntadr[body] + model.body_jntnum[body])
        for joint in ids:
            if joint == binding.root_joint_id:
                continue
            if part["joint"] is not None:
                part["name"] = f"{name}/joint-{part['joint']}"
                parent = len(parts)
                parts.append(part)
                part = _link(parent, name)
            motion, width = _MOTIONS[model.jnt_type[joint]]
            address = int(model.jnt_qposadr[joint])
            part.update(joint=len(addresses), motion=motion, axis=model.jnt_axis[joint].tolist(),
                        pivot=model.jnt_pos[joint].tolist())
            if width == 1 and model.qpos0[address] != 0:
                part["ref"] = float(model.qpos0[address])
            addresses.extend(range(address, address + width))
        index = len(parts)
        if name == camera_parent:
            part["role"] = "head"
        elif name in feet:
            part.update(role="foot", contact=list(feet[name]))
        parts.append(part)
        for number, geom in enumerate(geoms[body]):
            if number:
                geom_part = _link(index, f"{name}/geom-{number}")
                geom_part["owner"] = name
                geom_index = len(parts)
                parts.append(geom_part)
            else:
                geom_part, geom_index = part, index
            geom_part.update(_color(model, geom))
            kind = model.geom_type[geom]
            if kind == _GEOM.mjGEOM_MESH:
                geometry[geom_index] = geom
            else:
                geom_part["primitive"] = {"kind": _PRIMITIVES[kind], "size": model.geom_size[geom].tolist(),
                                          "pos": model.geom_pos[geom].tolist(), "quat": model.geom_quat[geom].tolist()}
        for child in children[body]:
            visit(child, index)

    visit(root, -1)
    return _ModelRig(model, parts, geometry), addresses


def _authored_order(appearance: RobotAppearance, model, binding):
    """Use a package rig only when its hierarchy and joint frames match this scene."""
    body_ids = []
    for link in appearance.parts:
        try:
            body = model.body(binding.prefix + link.name)
        except KeyError:
            return None
        body_ids.append(body.id)
        if link.parent < 0:
            if body.id != binding.root_body_id:
                return None
            continue
        if (body.parentid[0] != body_ids[link.parent] or not np.allclose(body.pos, link.pos, atol=1e-7)
                or abs(np.dot(body.quat, link.quat)) < 1 - 1e-7):
            return None
        if link.joint is None:
            if body.jntnum[0] != 0:
                return None
            continue
        if link.joint >= len(binding.joint_ids) or body.jntnum[0] != 1:
            return None
        joint = binding.joint_ids[link.joint]
        address = binding.qpos_addresses[link.joint]
        if (model.jnt_bodyid[joint] != body.id or _MOTIONS.get(model.jnt_type[joint]) != (link.motion, 1)
                or not np.allclose(model.jnt_axis[joint], link.axis, atol=1e-7)
                or not np.allclose(model.jnt_pos[joint], link.pivot, atol=1e-7)
                or not np.isclose(model.qpos0[address], link.ref, atol=1e-7)):
            return None
    if not any(link.name == binding.profile.camera.parent_body_name for link in appearance.parts):
        return None
    return binding.qpos_addresses


class BrowserRigCatalog:
    """Per-scene resources shared by the live game, hardware and replay recorder."""

    def __init__(self, scene):
        model = scene.model
        self.indices: dict[str, np.ndarray] = {}
        self._sources: dict[str, Callable[[str], bytes]] = {}
        self.appearances: dict[str, PublishedRig] = {}
        self._lock = Lock()
        self._cache: dict[tuple[str, str], bytes] = {}
        rigs, lenses = {}, {}
        for robot_id, plant in scene.plants.items():
            binding = plant.binding
            appearance = plant.asset.appearance
            joints = None if appearance is None else _authored_order(appearance, model, binding)
            if joints is None:
                rig, joints = _model_rig(model, binding)
                rig_id, source = rig.key(), rig.asset
            else:
                rig_id = appearance.rig_id
                published = self.appearances.get(rig_id)
                if published is None:
                    published = self.appearances[rig_id] = PublishedRig(appearance)
                source = published.model
            self._sources.setdefault(rig_id, source)
            start = binding.root_qpos_address
            self.indices[robot_id] = np.array([*range(start, start + 7), *joints], dtype=np.intp)
            rigs[robot_id] = rig_id
            camera = plant.asset.profile.camera
            lenses[robot_id] = {**camera_lens(camera), "body": camera.parent_body_name}
        start = int(model.joint("ball_free").qposadr[0])
        self.ball = slice(start, start + 7)
        self.description = {"rigs": rigs, "lenses": lenses,
                            "pose_widths": {robot_id: len(order) for robot_id, order in self.indices.items()}}
        first = next(iter(lenses.values()))
        if all(lens == first for lens in lenses.values()):
            self.description["lens"] = {key: value for key, value in first.items() if key != "body"}

    def asset(self, rig_id, level):
        """Return gzipped JSON, or None for ids and LODs outside this scene."""
        if level not in LEVELS or rig_id not in self._sources:
            return None
        key = rig_id, level
        with self._lock:
            if key not in self._cache:
                self._cache[key] = self._sources[rig_id](level)
            return self._cache[key]

    def archive_assets(self, level) -> dict[str, str]:
        """Embed the appearance actually used, independent of the installed revision."""
        if level not in LEVELS:
            raise ValueError(f"unknown browser LOD: {level!r}")
        return {rig_id: base64.b64encode(self.asset(rig_id, level)).decode("ascii")
                for rig_id in self._sources}

    def texture_asset(self, rig_id, name) -> bytes | None:
        appearance = self.appearances.get(rig_id)
        return appearance.textures.get(name) if appearance else None

    def archive_textures(self) -> dict[str, str]:
        return {url: base64.b64encode(data).decode("ascii")
                for appearance in self.appearances.values() for url, data in appearance.texture_assets().items()}


def browser_rigs(scene):
    if getattr(scene, "_browser_rigs", None) is None:
        scene._browser_rigs = BrowserRigCatalog(scene)
    return scene._browser_rigs
