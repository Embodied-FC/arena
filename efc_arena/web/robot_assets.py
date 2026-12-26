"""Publish browser resources and legacy aliases for verified body appearances."""

from __future__ import annotations

from dataclasses import dataclass, field
import gzip
from itertools import chain
import json
from pathlib import Path
import re
from threading import Lock
from typing import Mapping

from efc_arena.core.robot.assets.appearance import RIG_ID, TEXTURE_NAME, RobotAppearance

_MODEL_NAME = re.compile(r"(?:full|lite)\.json")
# Recordings before per-seat rigs only stored the original T2's 31 joints.
HISTORICAL_RIG_ID = "t2"


@dataclass(slots=True)
class PublishedRig:
    appearance: RobotAppearance
    _cache: dict[tuple[str, str], bytes] = field(default_factory=dict, init=False)
    _lock: Lock = field(default_factory=Lock, init=False)

    @property
    def rig_id(self) -> str:
        return self.appearance.rig_id

    @property
    def legacy_id(self) -> str | None:
        return self.appearance.legacy_id

    @property
    def textures(self) -> Mapping[str, bytes]:
        return self.appearance.textures

    def model(self, level: str, *, alias: str | None = None) -> bytes:
        source = self.appearance.models[level]
        if not self.textures:
            return source
        rig_id = alias or self.rig_id
        key = rig_id, level
        with self._lock:
            if key not in self._cache:
                parts = json.loads(gzip.decompress(source))
                for part in parts:
                    for material in (part, part.get("material", {}), part.get("alternate_material", {})):
                        for name in ("texture", "orm"):
                            if name in material:
                                material[name] = f"/rig-textures/{rig_id}/{material[name]}"
                payload = json.dumps(parts, separators=(",", ":"), allow_nan=False).encode()
                self._cache[key] = gzip.compress(payload, compresslevel=5, mtime=0)
            return self._cache[key]

    def texture_assets(self, *, alias: str | None = None) -> dict[str, bytes]:
        return {f"/rig-textures/{alias or self.rig_id}/{name}": data for name, data in self.textures.items()}


def published_rigs(root_dir: Path, selected=()) -> dict[str, PublishedRig]:
    """Index selected and installed appearances, with exact content IDs for current matches."""
    from efc_arena.core.robot.assets.package import iter_installed_appearances

    rigs = {}
    for rig in chain(selected, map(PublishedRig, iter_installed_appearances(root_dir))):
        rigs.setdefault(rig.rig_id, rig)
        if rig.legacy_id:
            rigs.setdefault(rig.legacy_id, rig)
    return rigs


def legacy_rig(rigs: Mapping[str, PublishedRig]) -> PublishedRig | None:
    return rigs.get(HISTORICAL_RIG_ID)


def replay_asset_route(route: str) -> tuple[str | None, str] | None:
    """Recognize the static replay routes, including older bookmarked URLs."""
    if not route.startswith("/"):
        return None
    _, group, *path = route.split("/")
    if len(path) == 1:
        name, = path
        if group == "replay-rigs" and _MODEL_NAME.fullmatch(name):
            return (None, name)
        if RIG_ID.fullmatch(group) and (_MODEL_NAME.fullmatch(name) or TEXTURE_NAME.fullmatch(name)):
            return (group, name)
    if len(path) == 2:
        rig_id, name = path
        if RIG_ID.fullmatch(rig_id) and (
            (group == "replay-rigs" and _MODEL_NAME.fullmatch(name))
            or (group == "rig-textures" and TEXTURE_NAME.fullmatch(name))
        ):
            return (rig_id, name)
    return None
