"""Discover motion services within one robot plugin, never across families."""

from importlib import import_module
from pkgutil import iter_modules

from robocup_core.contracts import SkillSpec
from robocup_core.robot.skill_registry import SkillFactory


def load_services(package: str) -> dict[str, SkillFactory]:
    """Collect factories without creating a controller or loading policy weights."""
    root = import_module(package)
    factories = {}
    owners = {}
    for item in sorted(iter_modules(root.__path__), key=lambda item: item.name):
        if not item.ispkg or item.name.startswith("_"):
            continue
        path = f"{package}.{item.name}"
        skills = getattr(import_module(path), "SKILLS", None)
        if not isinstance(skills, tuple) or not skills:
            raise TypeError(f"{path}: SKILLS must be a non-empty tuple of factories")
        for factory in skills:
            spec = getattr(factory, "spec", None)
            if not callable(factory) or not isinstance(spec, SkillSpec):
                raise TypeError(f"{path}: each SKILLS factory must expose a SkillSpec")
            if spec.name in owners:
                raise ValueError(f"duplicate skill {spec.name!r}: {owners[spec.name]} and {path}")
            owners[spec.name] = path
            factories[spec.name] = factory
    return factories
