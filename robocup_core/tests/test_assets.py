"""Robot asset and skill catalogue tests (no policy weights are loaded)."""

from __future__ import annotations

import pytest

from robocup_core.contracts import BackendKind
from robocup_core.robot.assets.registry import AssetRegistry, RobotAsset
from robocup_core.robot.skill_registry import SkillRegistry, default_skill_registry


def test_registry_lists_both_families(asset_registry: AssetRegistry):
    keys = asset_registry.keys
    assert "t1/current" in keys
    assert "t2/v1p2-games-2026" in keys


def test_t2_asset_points_at_real_artifacts(t2_asset: RobotAsset):
    from t2_motion import motion_asset

    assert t2_asset.dof_count == 31
    assert t2_asset.model_path.is_file()
    assert t2_asset.mesh_dir.is_dir()
    assert t2_asset.manifest_path.is_file()
    assert t2_asset.policy_dir == motion_asset().policy_dir
    assert t2_asset.weight("t2_walk_policy.pt") is not None
    assert t2_asset.weight("t2_shoot_rma_policy.pt") is not None
    assert t2_asset.weight("t2_getup_soccer_traj.pt") is not None


@pytest.mark.parametrize(
    ("contents", "error", "message"),
    [
        (None, FileNotFoundError, "artifact 'walk' is missing"),
        (b"invalid checkpoint", ValueError, "artifact 'walk' sha256 mismatch"),
    ],
)
def test_t2_asset_rejects_invalid_installed_weights(repo_root, tmp_path, monkeypatch, contents, error, message):
    import t2_motion

    motion_asset = t2_motion.motion_asset
    monkeypatch.setattr(t2_motion, "motion_asset", lambda: motion_asset(tmp_path))
    if contents is not None:
        (tmp_path / "t2_walk_policy.pt").write_bytes(contents)

    from robots import discover

    with pytest.raises(error, match=message):
        discover(repo_root).get("t2")


def test_velocity_limits_are_advertised(t2_asset: RobotAsset):
    limits = t2_asset.velocity_limits
    assert set(limits) == {"vx", "vy", "vtheta"}
    assert limits["vx"] == (-1.5, 3.0)
    assert t2_asset.head_limits == (-1.134, 1.134)


def test_t2_catalogue_exposes_stage1_skills(t2_asset: RobotAsset):
    specs = default_skill_registry().specs(t2_asset)
    assert set(specs) == {"hold", "walk", "shoot", "shoot_stream", "chase", "dribble", "get_up", "raw_joint"}
    assert specs["walk"].kind.value == "streaming"
    assert specs["shoot"].kind.value == "task"
    assert specs["shoot_stream"].kind.value == "streaming"
    assert specs["shoot_stream"].backends == (BackendKind.MUJOCO,)
    assert specs["dribble"].backends == (BackendKind.MUJOCO,)
    assert specs["get_up"].priority > specs["shoot"].priority > specs["chase"].priority > specs["walk"].priority
    assert specs["get_up"].required_sensors == ("proprio", "imu")


def test_t1_catalogue_exposes_its_motion_packs(t1_asset: RobotAsset):
    specs = default_skill_registry().specs(t1_asset)
    assert set(specs) == {"hold", "walk", "dribble", "pass", "raw_joint"}
    assert t1_asset.dof_count == 23


def test_unknown_skill_lookup_fails_loudly(t2_asset: RobotAsset):
    with pytest.raises(KeyError, match="no skill pack"):
        default_skill_registry().spec(t2_asset, "teleport")


def test_custom_registry_can_add_a_pack(t2_asset: RobotAsset):
    from robocup_core.robot.skills import HoldSkillPack

    registry = SkillRegistry(catalog={"t2": {"hold": HoldSkillPack}})
    assert registry.spec(t2_asset, "hold") is HoldSkillPack.spec
    registry.register("t2", "walk", HoldSkillPack)
    assert registry.spec(t2_asset, "walk") is HoldSkillPack.spec


def test_get_with_unknown_key_is_rejected(asset_registry: AssetRegistry):
    with pytest.raises(ValueError, match="unsupported robot profile"):
        asset_registry.get("robot-that-does-not-exist")
