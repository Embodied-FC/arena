"""Convert a world-frame own pose to the hardware team's field frame."""

import math


def team_field_pose(x: float, y: float, yaw: float, *, team_id: int = 1) -> list[float]:
    """Return blue identity or red 180-degree rotation; team IDs are 1 and 2.

    This applies only to the explicit own pose, not body-local observations or
    world-frame truth. Red yaw is normalized to the half-open interval [-pi, pi).
    """
    if team_id == 1:
        return [float(x), float(y), float(yaw)]
    if team_id == 2:
        return [-float(x), -float(y), float(yaw) % math.tau - math.pi]
    raise ValueError(f"unsupported team_id: {team_id!r}")
