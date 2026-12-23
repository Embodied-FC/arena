"""Physical T2 model assets for native motion."""

from pathlib import Path

from robocup_core.robot.assets.registry import RobotAsset

from .profile import T2_PROFILE


def hardware_asset(root: Path) -> RobotAsset:
    """Build the physical T2 model asset for seats driven by native motion."""
    return RobotAsset(T2_PROFILE, root, None)
