"""Validate optional visual meshes and PNGs supplied as pinned robot data."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import math
import re
import zlib
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

LEVELS = ("full", "lite")
RIG_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
TEXTURE_NAME = re.compile(r"[a-zA-Z0-9_-]{1,80}\.png")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_PNG_BYTES = 4 * 1024 * 1024
_MAX_COMPRESSED = 8 * 1024 * 1024
_MAX_JSON = 24 * 1024 * 1024
_INT32_MIN, _INT32_MAX = -(2**31), 2**31 - 1
_PRIMITIVE_AXES = {"box": 3, "sphere": 1, "ellipsoid": 3, "cylinder": 2, "capsule": 2}


@dataclass(frozen=True, slots=True)
class RigLink:
    name: str
    parent: int
    pos: tuple[float, ...]
    quat: tuple[float, ...]
    joint: int | None
    axis: tuple[float, ...]
    motion: str
    pivot: tuple[float, ...]
    ref: float


@dataclass(frozen=True, slots=True)
class RobotAppearance:
    rig_id: str
    legacy_id: str | None
    parts: tuple[RigLink, ...]
    textures: Mapping[str, bytes]
    models: Mapping[str, bytes]


def _pinned_file(root: Path, relative: str, pinned: Mapping[Path, str], suffix: str, limit: int) -> bytes:
    if not isinstance(relative, str) or not relative.endswith(suffix):
        raise ValueError(f"expected an appearance path ending with {suffix}")
    path = root
    for part in relative.split("/"):
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+", part) or part.lower() in (".", "..", ".git"):
            raise ValueError(f"invalid appearance path: {relative!r}")
        path /= part
        if path.is_symlink():
            raise ValueError(f"symbolic links are not allowed in appearances: {relative!r}")
    if path not in pinned or not path.is_file():
        raise ValueError(f"appearance file must be a pinned local file: {relative!r}")
    if path.stat().st_mode & 0o111:
        raise ValueError(f"appearance files must not be executable: {relative!r}")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"appearance file is too large: {relative!r}")
    if hashlib.sha256(data).hexdigest() != pinned[path]:
        raise ValueError(f"appearance sha256 mismatch: {relative!r}")
    return data


def validate_png(data: bytes) -> None:
    if (len(data) < 33 or len(data) > MAX_PNG_BYTES or not data.startswith(PNG_SIGNATURE)
            or data[8:16] != b"\x00\x00\x00\rIHDR"
            or not all(0 < int.from_bytes(data[i:i+4], "big") <= 4096 for i in (16, 20))):
        raise ValueError("expected a PNG texture up to 4096 × 4096 and 4 MiB")


def _number_between(value, low, high) -> bool:
    return type(value) in (int, float) and low <= value <= high


def _vec(part: dict, key: str, length: int, default=None) -> tuple[float, ...]:
    value = part.get(key, default)
    if (not isinstance(value, list) or len(value) != length
            or any(not _number_between(v, _INT32_MIN, _INT32_MAX) for v in value)):
        raise ValueError(f"expected {length} finite numbers for appearance {key}")
    return tuple(value)


def _integers(values, low, high):
    return isinstance(values, list) and all(type(v) is int and low <= v <= high for v in values)


def _geometry(part):
    if "primitive" in part:
        primitive = part["primitive"]
        kind = primitive.get("kind") if isinstance(primitive, dict) else None
        if not isinstance(kind, str) or kind not in _PRIMITIVE_AXES:
            raise ValueError("invalid appearance primitive kind")
        if part.keys() & {"xyz", "normal", "index", "uv"}:
            raise ValueError("appearance primitive cannot also contain an indexed mesh")
        size = _vec(primitive, "size", 3)
        if any(n <= 0 for n in size[:_PRIMITIVE_AXES[kind]]) or any(n < 0 for n in size):
            raise ValueError("invalid appearance primitive size")
        _vec(primitive, "pos", 3)
        if not math.isclose(math.hypot(*_vec(primitive, "quat", 4)), 1., abs_tol=1e-6):
            raise ValueError("appearance primitive rotation must be normalized")
        return

    xyz, normal, indices = (part.get(key, []) for key in ("xyz", "normal", "index"))
    if not _integers(xyz, _INT32_MIN, _INT32_MAX) or len(xyz) % 3:
        raise ValueError("appearance xyz must contain packed integer triplets")
    if not _integers(normal, -128, 127) or len(normal) != len(xyz):
        raise ValueError("appearance normal must contain a signed 8-bit triplet per vertex")
    vertices = len(xyz) // 3
    if not _integers(indices, 0, vertices - 1) or len(indices) % 3 or bool(indices) != bool(vertices):
        raise ValueError("appearance index must contain triangle triplets of vertex indices")
    if "uv" in part:
        uv = part["uv"]
        # Unwrapped UVs may extend beyond [0, 1] across a texture seam.
        if not _integers(uv, _INT32_MIN, _INT32_MAX) or len(uv) != 2 * vertices:
            raise ValueError("appearance uv must contain a packed integer pair per vertex")


def _material(data, textures):
    if not isinstance(data, dict):
        raise ValueError("expected an appearance material object")
    if "rgba" in data:
        rgba = data["rgba"]
        if not isinstance(rgba, list) or len(rgba) != 4 or any(not _number_between(v, 0, 1) for v in rgba):
            raise ValueError("appearance rgba must be four numbers from 0 to 1")
    for field in ("roughness", "metalness", "lite_metalness"):
        if field in data and not _number_between(data[field], 0, 1):
            raise ValueError(f"appearance {field} must be a number from 0 to 1")
    if "team_color" in data and type(data["team_color"]) is not bool:
        raise ValueError("appearance team_color must be a boolean")
    for field in ("texture", "orm"):
        if field in data and (not isinstance(data[field], str) or data[field] not in textures):
            raise ValueError("appearance textures must name a declared PNG")


def _links(parts, textures):
    if not isinstance(parts, list) or not 1 <= len(parts) <= 512:
        raise ValueError("expected a non-empty appearance link array")
    links = []
    for index, part in enumerate(parts):
        if not isinstance(part, dict) or "geometry" in part:
            raise ValueError("expected an appearance link object")
        name, parent, joint = (part.get(key) for key in ("name", "parent", "joint"))
        motion = part.get("motion", "hinge")
        ref = part.get("ref", 0.)
        if (not isinstance(name, str) or not name or type(parent) is not int
                or (index == 0 and (parent != -1 or joint is not None))
                or (index != 0 and not 0 <= parent < index)
                or (joint is not None and (type(joint) is not int or not 0 <= joint < 512))
                or motion not in ("hinge", "slide") or not _number_between(ref, _INT32_MIN, _INT32_MAX)):
            raise ValueError("invalid appearance link or joint")
        link = RigLink(name, parent, _vec(part, "pos", 3), _vec(part, "quat", 4), joint,
                       _vec(part, "axis", 3), motion, _vec(part, "pivot", 3, [0., 0., 0.]), ref)
        if (not math.isclose(math.hypot(*link.quat), 1., abs_tol=1e-6)
                or (joint is not None and not math.isclose(math.hypot(*link.axis), 1., abs_tol=1e-6))):
            raise ValueError("appearance rotations and joint axes must be normalized")
        links.append(link)
        for field in ("role", "owner"):
            if field in part and (not isinstance(part[field], str) or not part[field]):
                raise ValueError(f"appearance {field} must be a non-empty string")
        if "contact" in part:
            _vec(part, "contact", 3)
        _geometry(part)
        for material in (part, part.get("material", {}), part.get("alternate_material", {})):
            _material(material, textures)
    if len({link.name for link in links}) != len(links):
        raise ValueError("appearance body names must be unique")
    return tuple(links)


def _invalid_constant(value):
    raise ValueError(f"non-finite value in appearance JSON: {value}")


def _finite_float(token):
    value = float(token)
    return value if math.isfinite(value) else _invalid_constant(token)


def load_appearance(data, root: Path, pinned: Mapping[Path, str]) -> RobotAppearance:
    """Load the declared LODs and textures without importing or compiling MJCF."""
    if not isinstance(data, dict) or data.keys() - {*LEVELS, "textures", "legacy_id"} or not set(LEVELS) <= data.keys():
        raise ValueError("appearance must declare full and lite rig files")
    legacy_id = data.get("legacy_id")
    if legacy_id is not None and (not isinstance(legacy_id, str) or not RIG_ID.fullmatch(legacy_id)
                                  or legacy_id.startswith(("authored-", "mjcf-"))):
        raise ValueError("invalid appearance legacy_id")
    files = data.get("textures", [])
    if not isinstance(files, list) or len(files) > 16:
        raise ValueError("appearance textures must be a list of up to 16 paths")
    textures = {}
    for path in files:
        png = _pinned_file(root, path, pinned, ".png", MAX_PNG_BYTES)
        name = Path(path).name
        if not TEXTURE_NAME.fullmatch(name) or name in textures:
            raise ValueError("appearance texture basenames must be unique PNG names")
        validate_png(png)
        textures[name] = png
    if sum(map(len, textures.values())) > 12 * 1024 * 1024:
        raise ValueError("appearance textures exceed 12 MiB")

    models = {level: _pinned_file(root, data[level], pinned, ".json.gz", _MAX_COMPRESSED) for level in LEVELS}
    digest = hashlib.sha256()
    for name, content in (*models.items(), *sorted(textures.items())):
        digest.update(name.encode("ascii") + b"\0" + hashlib.sha256(content).digest())
    rig_id = f"authored-{digest.hexdigest()[:32]}"

    links = None
    for level, compressed in models.items():
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as file:
                raw = file.read(_MAX_JSON + 1)
            if len(raw) > _MAX_JSON:
                raise ValueError("appearance JSON is too large")
            parts = json.loads(raw, parse_float=_finite_float, parse_constant=_invalid_constant)
            lod_links = _links(parts, textures)
            if links is not None and lod_links != links:
                raise ValueError("appearance LODs must have matching kinematics")
            links = lod_links
        except (EOFError, OSError, RecursionError, zlib.error) as exc:
            raise ValueError(f"invalid compressed appearance {level}") from exc
    return RobotAppearance(rig_id, legacy_id, links, MappingProxyType(textures), MappingProxyType(models))
