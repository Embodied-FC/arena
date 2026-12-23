"""Robot assets: profile + on-disk model + policy bundle.

An asset is the answer to "which robot is this, where is its MJCF, and where are
its policy weights".  Skill packs are built against an asset, never against a
hard-coded file path.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Callable, Mapping

import numpy as np

from ...contracts import BackendKind
from ...contracts.control import RobotCapabilities
from ...contracts.sensors import SensorCapability
from ...contracts.skills import SkillSpec
from ..profile import RobotProfile

if TYPE_CHECKING:
    from ..skill_registry import SkillFactory

EffortClip = Callable[[np.ndarray, np.ndarray], np.ndarray]


class RobotAsset:
    """A robot family/version ready to be driven."""

    def __init__(
        self,
        profile: RobotProfile,
        root_dir: Path,
        policy_dir: Path | None,
        *,
        skill_factories: Mapping[str, SkillFactory] | None = None,
        extra_policy_dirs: tuple[Path, ...] = (),
        effort_clip_hooks: Mapping[str, EffortClip] | None = None,
    ) -> None:
        self.profile = profile
        self.root_dir = Path(root_dir)
        self.policy_dir = None if policy_dir is None else Path(policy_dir)
        self.skill_factories = dict(skill_factories or {})
        self.extra_policy_dirs = extra_policy_dirs
        self.effort_clip_hooks = dict(effort_clip_hooks or {})

    @property
    def key(self) -> str:
        return self.profile.key

    @property
    def family(self) -> str:
        return self.profile.family

    @property
    def display_name(self) -> str:
        return self.profile.display_name

    @property
    def dof_count(self) -> int:
        return self.profile.dof_count

    @property
    def model_path(self) -> Path:
        return self.profile.model_path(self.root_dir)

    @property
    def mesh_dir(self) -> Path:
        return self.profile.mesh_dir(self.root_dir)

    @property
    def manifest_path(self) -> Path:
        return (self.root_dir / self.profile.manifest_relpath).resolve()

    @property
    def velocity_limits(self) -> Mapping[str, tuple[float, float]]:
        return self.profile.velocity_limits

    @property
    def head_limits(self) -> tuple[float, float] | None:
        return self.profile.head_limits

    def weight(self, name: str, *, required: bool = True) -> Path | None:
        """Resolve a policy file inside this asset's bundle."""

        path = None if self.policy_dir is None else (self.policy_dir / name).resolve()
        if path is not None and path.is_file():
            return path
        if required:
            raise FileNotFoundError(f"{self.key}: required policy weight is missing: {path or name}")
        return None

    def find_weight(self, name: str) -> Path | None:
        """Resolve a policy from the bundle or the plugin's extra search paths."""

        local = self.weight(name, required=False)
        if local is not None:
            return local
        for directory in self.extra_policy_dirs:
            candidate = directory / name
            if candidate.is_file():
                return candidate
        return None

    def require_weight(self, name: str) -> Path:
        resolved = self.find_weight(name)
        if resolved is None:
            searched = ", ".join(str(path) for path in (self.policy_dir, *self.extra_policy_dirs) if path)
            raise FileNotFoundError(f"{self.key}: policy {name!r} not found; searched {searched}")
        return resolved

    def capabilities(
        self,
        *,
        backend: BackendKind,
        skills: Mapping[str, SkillSpec],
        sensors: tuple[SensorCapability, ...] = (),
        robot_id: str = "",
    ) -> RobotCapabilities:
        return RobotCapabilities(
            robot_id=robot_id or self.key,
            profile_key=self.key,
            backend=backend,
            skills=dict(skills),
            sensors=sensors,
            velocity_limits=dict(self.velocity_limits),
            head_limits=self.head_limits,
            recovery_available="get_up" in skills or "recovery" in self.profile.capabilities,
        )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"RobotAsset(key={self.key!r}, dof={self.dof_count}, policy_dir={str(self.policy_dir)!r})"


class AssetRegistry:
    """Stores assets contributed by the composition root."""

    def __init__(self, root_dir: Path) -> None:
        self.root_dir = Path(root_dir).resolve()
        self._assets: dict[str, RobotAsset | Callable[[], RobotAsset]] = {}
        self._aliases: dict[str, str] = {}
        self._validated: set[str] = set()

    def register(self, asset: RobotAsset, *, aliases: tuple[str, ...] = ()) -> None:
        self._register(asset.key, asset, aliases)

    def register_lazy(self, key: str, build: Callable[[], RobotAsset], *, aliases: tuple[str, ...] = ()) -> None:
        self._register(key, build, aliases)

    def _register(self, key: str, asset: RobotAsset | Callable[[], RobotAsset], aliases: tuple[str, ...]) -> None:
        keys = (key, *aliases)
        if len(set(keys)) != len(keys) or any(key in self._aliases for key in keys):
            raise ValueError(f"duplicate robot profile key or alias: {keys}")
        self._assets[key] = asset
        self._aliases.update({alias: key for alias in keys})

    @property
    def keys(self) -> tuple[str, ...]:
        return tuple(sorted(self._assets))

    def get(self, key: str | None = None, *, verify_manifest: bool = False) -> RobotAsset:
        normalized = key.strip().lower() if key else next(iter(self._assets), "")
        resolved_key = self._aliases.get(normalized, normalized)
        try:
            asset = self._assets[resolved_key]
        except KeyError as exc:
            raise ValueError(f"unsupported robot profile {key!r}; available: {', '.join(self.keys)}") from exc
        if callable(asset):
            asset = asset()
            if asset.key != resolved_key:
                raise ValueError(f"asset factory for {resolved_key!r} returned {asset.key!r}")
            self._assets[resolved_key] = asset
        if verify_manifest or resolved_key not in self._validated:
            if not asset.model_path.is_file():
                raise FileNotFoundError(f"robot profile {asset.key!r} model is missing: {asset.model_path}")
            asset.profile.manifest(asset.root_dir).validate(asset.root_dir, verify_hashes=verify_manifest)
            self._validated.add(resolved_key)
        return asset
