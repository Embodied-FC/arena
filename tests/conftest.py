"""Shared fixtures for Arena tests."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:  # allow running this file directly
    sys.path.insert(0, str(REPO_ROOT))

from efc_arena.core.robot.assets import discover
from tests.robot_fixture import install_body, mixed_match_bodies


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return REPO_ROOT


@pytest.fixture(scope="session")
def batch_library(tmp_path_factory, repo_root):
    if sys.platform not in ("darwin", "linux") or not shutil.which(os.environ.get("CC", "cc")):
        pytest.skip("native batch PD needs a macOS or Linux C compiler")
    if not (Path(sysconfig.get_path("include")) / "Python.h").exists():
        pytest.skip("native batch PD needs CPython development headers")
    library = tmp_path_factory.mktemp("batch-pd") / "libpd"
    subprocess.run(
        ["bash", str(repo_root / "tools/build_batch_pd.sh"), str(library)],
        env={**os.environ, "PYTHON": sys.executable}, check=True,
    )
    return library


@pytest.fixture(scope="session")
def fixture_robot_library(tmp_path_factory):
    library = tmp_path_factory.mktemp("robot-bodies")
    install_body(library)
    return library


@pytest.fixture(scope="session")
def fixture_robot_asset(repo_root, fixture_robot_library):
    return discover(repo_root, assets_dir=fixture_robot_library).get("test-fixture/1.0.0")


@pytest.fixture
def mixed_fixture_robot_assets(repo_root, tmp_path):
    library = tmp_path / "assets"
    bodies = mixed_match_bodies(library)
    registry = discover(repo_root, assets_dir=library)
    return tuple(registry.get(body) for body in bodies.values())
