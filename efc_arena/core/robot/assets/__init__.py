"""Robot asset registry."""

from __future__ import annotations

from .package import discover
from .registry import AssetRegistry, RobotAsset

__all__ = [
    "AssetRegistry",
    "RobotAsset",
    "discover",
]
