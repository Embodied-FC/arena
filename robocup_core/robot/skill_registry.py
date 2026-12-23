"""Skill registry: which packs a given asset runs.

Pilots never construct packs.  They read ``RobotCapabilities.skills`` (built from
this registry) and send semantic commands; the executor resolves the pack.
"""

from __future__ import annotations

from typing import Callable, Iterable, Mapping

from ..contracts import BackendKind, SkillPack, SkillSpec
from .assets.registry import RobotAsset
from .context import ResourceCache, SkillContext
from .skills import HoldSkillPack, RawJointSkillPack

SkillFactory = Callable[[SkillContext], SkillPack]


class SkillRegistry:
    """Per-family catalogue of skill packs."""

    def __init__(self, catalog: Mapping[str, Mapping[str, SkillFactory]] | None = None) -> None:
        self._catalog: dict[str, dict[str, SkillFactory]] = {
            family: dict(entries) for family, entries in (catalog or {}).items()
        }

    def register(self, family: str, name: str, factory: SkillFactory) -> None:
        self._catalog.setdefault(family, {})[name] = factory

    def families(self) -> tuple[str, ...]:
        return tuple(sorted(self._catalog))

    def names(self, asset: RobotAsset) -> tuple[str, ...]:
        return tuple(sorted(self._factories(asset)))

    def _factories(self, asset: RobotAsset) -> dict[str, SkillFactory]:
        return {
            "hold": HoldSkillPack,
            "raw_joint": RawJointSkillPack,
            **asset.skill_factories,
            **self._catalog.get(asset.family, {}),
        }

    def spec(self, asset: RobotAsset, name: str) -> SkillSpec:
        factory = self._factories(asset).get(name)
        if factory is None:
            raise KeyError(f"{asset.key}: no skill pack named {name!r}")
        spec = getattr(factory, "spec", None)
        if not isinstance(spec, SkillSpec):
            raise TypeError(f"{asset.key}.{name}: factory must expose a SkillSpec class attribute")
        return spec

    def specs(
        self,
        asset: RobotAsset,
        *,
        backend: BackendKind = BackendKind.MUJOCO,
        names: Iterable[str] | None = None,
    ) -> dict[str, SkillSpec]:
        selected = list(names) if names is not None else list(self._factories(asset))
        result: dict[str, SkillSpec] = {}
        for name in selected:
            spec = self.spec(asset, name)
            if not spec.supports(backend):
                continue
            result[name] = spec
        return result

    def build(
        self,
        asset: RobotAsset,
        *,
        backend: BackendKind = BackendKind.MUJOCO,
        device: str = "cpu",
        names: Iterable[str] | None = None,
        resources: ResourceCache | None = None,
    ) -> dict[str, SkillPack]:
        context = SkillContext(
            asset=asset,
            backend=backend,
            device=device,
            resources=resources or ResourceCache(),
        )
        catalog = self._factories(asset)
        selected = list(names) if names is not None else list(catalog)
        packs: dict[str, SkillPack] = {}
        for name in selected:
            factory = catalog.get(name)
            if factory is None:
                raise KeyError(f"{asset.key}: no skill pack named {name!r}")
            if not factory.spec.supports(backend):
                continue
            packs[name] = factory(context)
        return packs


_DEFAULT_REGISTRY: SkillRegistry | None = None


def default_skill_registry() -> SkillRegistry:
    global _DEFAULT_REGISTRY
    if _DEFAULT_REGISTRY is None:
        _DEFAULT_REGISTRY = SkillRegistry()
    return _DEFAULT_REGISTRY
