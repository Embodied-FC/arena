"""Motion services are discovered from independent skill packages."""

import importlib
import sys

import pytest

from robots.motion_services import load_services


FACTORIES = """\
from robocup_core.contracts.skills import SkillKind, SkillSpec

def factory(name):
    def create(*args, **kwargs):
        return None
    create.spec = SkillSpec(name=name, kind=SkillKind.TASK, rate_hz=50, priority=1)
    return create
"""


@pytest.fixture
def package(tmp_path, monkeypatch):
    root = tmp_path / "test_motion_discovery"
    root.mkdir()
    (root / "__init__.py").write_text("", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    yield root
    for name in list(sys.modules):
        if name == root.name or name.startswith(root.name + "."):
            del sys.modules[name]
    importlib.invalidate_caches()


def add_service(package, name, declaration):
    service = package / name
    service.mkdir()
    (service / "__init__.py").write_text(FACTORIES + declaration, encoding="utf-8")
    importlib.invalidate_caches()


def test_discovers_sorted_packages_and_multiple_skills(package):
    add_service(package, "z_last", 'SKILLS = (factory("third"),)\n')
    add_service(package, "a_first", 'SKILLS = (factory("first"), factory("second"))\n')
    add_service(package, "_private", 'raise AssertionError("private package imported")\n')
    (package / "module.py").write_text('raise AssertionError("module imported")\n', encoding="utf-8")
    services = load_services(package.name)
    assert list(services) == ["first", "second", "third"]
    assert all(callable(factory) and factory.spec.name == name for name, factory in services.items())


def test_new_package_is_discovered_on_next_load(package):
    add_service(package, "a_existing", 'SKILLS = (factory("existing"),)\n')
    assert list(load_services(package.name)) == ["existing"]
    add_service(package, "b_new", 'SKILLS = (factory("new"),)\n')
    assert list(load_services(package.name)) == ["existing", "new"]


def test_duplicate_names_rejected(package):
    add_service(package, "a", 'SKILLS = (factory("same"),)\n')
    add_service(package, "b", 'SKILLS = (factory("same"),)\n')
    with pytest.raises(ValueError, match="same"):
        load_services(package.name)


@pytest.mark.parametrize("declaration", [
    "",
    "SKILLS = ()\n",
    'SKILLS = [factory("walk")]\n',
    'SKILLS = (object(),)\n',
    'SKILLS = (lambda: None,)\n',
    'f = factory("walk")\nf.spec = "walk"\nSKILLS = (f,)\n',
])
def test_invalid_declaration_rejected(package, declaration):
    add_service(package, "invalid", declaration)
    with pytest.raises(TypeError):
        load_services(package.name)


def test_t1_motion_services():
    assert list(load_services("robots.t1.motion")) == ["walk", "dribble", "pass"]
