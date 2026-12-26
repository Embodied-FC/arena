"""Offline checks for explicit hardware-host body inclusion."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile

import pytest

from tests.robot_fixture import install_body, mixed_match_bodies


SCRIPT = Path(__file__).resolve().parents[2] / "tools/package_hardware_host.py"
spec = importlib.util.spec_from_file_location("package_hardware_host", SCRIPT)
package = importlib.util.module_from_spec(spec)
spec.loader.exec_module(package)


def test_assets_are_only_included_when_explicit(tmp_path, monkeypatch):
    library = tmp_path / "assets"
    mixed_match_bodies(library)
    (library / "test-fixture/source/robot/unlisted.txt").write_text("private")
    gc = tmp_path / "arena-gc"
    gc.write_bytes(b"test binary")
    monkeypatch.setattr(package, "FILES", ())
    monkeypatch.setattr(package.subprocess, "check_output", lambda *args, **kwargs: str(gc))
    monkeypatch.setenv("EFC_ROBOT_ASSETS", str(library))
    monkeypatch.setenv("EFC_PROJECT_ROBOT_ASSETS", str(library))

    default_archive = tmp_path / "default.tar.gz"
    package.build(default_archive)
    with tarfile.open(default_archive) as archive:
        assert not any("/.efc/assets/" in name for name in archive.getnames())

    included_archive = tmp_path / "included.tar.gz"
    package.build(included_archive, library)
    with tarfile.open(included_archive) as archive:
        names = archive.getnames()
        assert "arena-host/.efc/assets/test-fixture/install.json" in names
        assert "arena-host/.efc/assets/test-fixture/source/robot/model.xml" in names
        assert not any(name.endswith("unlisted.txt") for name in names)


def test_explicit_missing_asset_directory_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="Expected a robot asset directory"):
        list(package.installed_sources(tmp_path / "missing"))
    with pytest.raises(ValueError, match="No installed robot bodies"):
        list(package.installed_sources(tmp_path))


def test_archived_host_describes_body_driver_without_executing_its_source(tmp_path):
    library = tmp_path / "assets"
    driver_body = install_body(library, ros_driver=True)
    default_body = install_body(library, name="default-fixture")
    gc = tmp_path / "arena-gc"
    gc.write_bytes(b"unused by offline describe")
    output = tmp_path / "host.tar.gz"
    package.write_archive(output, gc, library)
    with tarfile.open(output) as archive:
        assert archive.getmember(
            "arena-host/.efc/assets/test-fixture/source/robot/driver/setup.py",
        ).mode == 0o644
        archive.extractall(tmp_path, filter="data")

    host = tmp_path / "arena-host"
    config = tmp_path / "input.yaml"
    config.write_text(json.dumps({
        "version": 3, "duration_s": 2, "field": "stadium", "referee_balance": False,
        "roster": {"blue_1": driver_body, "red_1": default_body},
    }))
    env = {key: value for key, value in os.environ.items() if key not in {
        "EFC_PROJECT_ROBOT_ASSETS", "EFC_ROBOT_ASSETS", "PYTHONPATH",
    }}
    result = subprocess.run(
        [sys.executable, "launcher/match.py", "describe", str(config)],
        cwd=host, env=env, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr
    descriptions = json.loads(result.stdout)
    assert descriptions["blue_1"]["driver"]["package"] == "fixture_driver"
    assert descriptions["blue_1"]["topics"]["/vendor/cmd"]["type"] == "fixture_interface/msg/Command"
    assert "driver" not in descriptions["red_1"]
    assert descriptions["red_1"]["topics"]["/low_cmd"]["type"] == "efc_interfaces/msg/LowCmd"
