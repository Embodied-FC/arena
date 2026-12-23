"""Discover repository robot plugins for simulation and research."""

from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
from pkgutil import iter_modules

from robocup_core.robot.assets.registry import AssetRegistry


def discover(root_dir: Path) -> AssetRegistry:
    registry = AssetRegistry(root_dir)
    for item in sorted(iter_modules(__path__), key=lambda module: module.name):
        if item.ispkg and not item.name.startswith("_"):
            name = f"{__name__}.{item.name}"
            if item.name == "t2":
                name += ".motion_bridge"
                # The hardware host ships the physical profile without this plugin.
                if find_spec(name) is None:
                    continue
            import_module(name).register(registry)
    return registry
