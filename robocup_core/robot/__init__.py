"""Layer 2: robot assets, skill packs, sensors, authority and execution."""

from __future__ import annotations

from importlib import import_module

from .assets.registry import AssetRegistry, RobotAsset

# Importing physical model assets must work without the software runtime.
_SOFTWARE_EXPORTS = {
    name: module
    for module, names in (
        (".authority", ("AuthorityError", "SingleSourceAuthority")),
        (".context", ("ResourceCache", "SkillContext")),
        (".executor", ("ExecutorConfig", "SkillExecutor")),
        (".gateway", ("RobotGateway",)),
        (".gates", ("AllowAllGate", "MatchPhaseGate")),
        (".recovery_guard", ("RecoveryConfig", "RecoveryGuard", "RecoveryState")),
        (".skill_registry", ("SkillRegistry", "default_skill_registry")),
        (".skills.base", ("ReceiptTracker", "bool_param", "float_param", "int_param")),
    )
    for name in names
}

__all__ = ["AssetRegistry", "RobotAsset", *_SOFTWARE_EXPORTS]


def __getattr__(name: str):
    module = _SOFTWARE_EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module, __name__), name)
    globals()[name] = value
    return value
