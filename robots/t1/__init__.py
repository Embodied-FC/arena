"""Released T1 robot plugin."""

from robocup_core.robot.assets.registry import AssetRegistry, RobotAsset

from ..motion_services import load_services
from .profile import T1_PROFILE


def register(registry: AssetRegistry) -> None:
    registry.register(
        RobotAsset(
            T1_PROFILE, registry.root_dir, registry.root_dir / "robots/t1/weights",
            skill_factories=load_services(f"{__name__}.motion"),
        ),
        aliases=("t1",),
    )
