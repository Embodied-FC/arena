"""Per-robot runtime state shared between skill packs.

Several packs (walk, shoot, get_up) need the same heavy policy runtime.  They
must not each load their own copy: some locomotion and kick controllers deliberately
share sensor/action history, and loading the weights twice would double the
memory and break that contract.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from ..contracts import BackendKind
from .assets.registry import RobotAsset


class ResourceCache:
    """Lazily built, process-local heavy objects keyed by name."""

    def __init__(self) -> None:
        self._items: dict[str, Any] = {}

    def get(self, key: str, factory: Callable[[], Any]) -> Any:
        if key not in self._items:
            self._items[key] = factory()
        return self._items[key]

    def has(self, key: str) -> bool:
        return key in self._items

    def clear(self) -> None:
        self._items.clear()


@dataclass(frozen=True, slots=True)
class SkillContext:
    """Everything a skill pack factory needs to build itself."""

    asset: RobotAsset
    backend: BackendKind = BackendKind.MUJOCO
    device: str = "cpu"
    resources: ResourceCache = field(default_factory=ResourceCache)

    def resource(self, key: str, factory: Callable[[], Any]) -> Any:
        return self.resources.get(key, factory)
