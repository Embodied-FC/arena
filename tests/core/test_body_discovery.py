"""Discover an installed robot without editing the core or application code."""

import builtins
import json

import pytest
import yaml

from efc_arena.core.contracts import BackendKind, WorldPose
from efc_arena.core.robot.assets import discover


def test_installed_body_builds_and_exports_profile(fixture_robot_library, monkeypatch, tmp_path):
    monkeypatch.delenv("EFC_ROBOT_ASSETS", raising=False)
    registry = discover(tmp_path, assets_dir=fixture_robot_library)
    assert registry.keys == ("test-fixture/1.0.0",)
    asset = registry.get("test-fixture/1.0.0")
    for suffix, parse in ((".json", json.loads), (".yaml", yaml.safe_load)):
        path = tmp_path / f"profile{suffix}"
        asset.profile.export(path)
        data = parse(path.read_text(encoding="utf-8"))
        assert data["actuator_names"] == ["hinge"]
        assert data["kp"] == [10.0]
    from efc_arena.core.backends.mujoco import MujocoScene

    scene = MujocoScene()
    scene.add_robot(asset, robot_id="keeper", team_id=1, pose=WorldPose(0, 0, 0))
    scene.build()
    assert scene.plant("keeper").dof_count == 1


def test_physical_discovery_does_not_load_motion_runtime(repo_root, fixture_robot_library, monkeypatch):
    original_import = builtins.__import__

    def reject_motion(name, *args, **kwargs):
        if name.split(".")[0] in {"robots", "t2_motion", "adapters", "efc_league"}:
            raise ModuleNotFoundError(name=name)
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", reject_motion)

    asset = discover(repo_root, assets_dir=fixture_robot_library).get("test-fixture/1.0.0")
    assert asset.model_path.is_file()
    assert asset.policy_dir is None and not asset.skill_factories
    assert asset.hardware_only
    assert not asset.profile.policy_contracts
    assert not asset.profile.policy_joint_names
    assert not asset.profile.runtime_to_lab and not asset.profile.lab_to_runtime
    assert not asset.profile.brain_joint_indices
    capabilities = asset.capabilities(backend=BackendKind.MUJOCO, skills={})
    assert not capabilities.velocity_limits
    assert not capabilities.recovery_available


def test_get_with_unknown_key_is_rejected(repo_root, fixture_robot_library):
    with pytest.raises(ValueError, match="unsupported robot profile"):
        discover(repo_root, assets_dir=fixture_robot_library).get("robot-that-does-not-exist")
