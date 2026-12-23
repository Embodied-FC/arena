"""Shared fixtures for the core tests."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Callable

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:  # allow running this file directly
    sys.path.insert(0, str(REPO_ROOT))

from robocup_core.contracts import BackendKind, RobotCapabilities
from robocup_core.robot.assets.registry import AssetRegistry, RobotAsset
from robots import discover
from robots.t2 import hardware_asset
from robocup_core.robot.sensors.registry import default_sensor_registry
from robocup_core.robot.skill_registry import default_skill_registry


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return REPO_ROOT


@pytest.fixture(scope="session")
def asset_registry(repo_root: Path) -> AssetRegistry:
    return discover(repo_root)


@pytest.fixture(scope="session")
def t2_asset(asset_registry: AssetRegistry) -> RobotAsset:
    return asset_registry.get("t2")


@pytest.fixture(scope="session")
def t2_hardware_asset(repo_root: Path) -> RobotAsset:
    return hardware_asset(repo_root)


@pytest.fixture(scope="session")
def t1_asset(asset_registry: AssetRegistry) -> RobotAsset:
    return asset_registry.get("t1")


@pytest.fixture(scope="session")
def capability_factory(asset_registry: AssetRegistry) -> Callable[..., RobotCapabilities]:
    """Build capabilities for an asset, optionally adding sensor packs."""

    def build(
        asset: RobotAsset | None = None,
        *,
        backend: BackendKind = BackendKind.MUJOCO,
        backend_name: str = "mujoco",
        robot_id: str = "blue_1",
    ) -> RobotCapabilities:
        chosen = asset if asset is not None else asset_registry.get("t2")
        skills = default_skill_registry().specs(chosen, backend=backend)
        sensors = default_sensor_registry(backend_name).capabilities()
        return chosen.capabilities(
            backend=backend, skills=skills, sensors=sensors, robot_id=robot_id
        )

    return build
