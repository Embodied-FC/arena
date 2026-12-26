"""Convert a world-frame own pose to the hardware team's field frame."""

import math


def team_field_pose(
    x: float, y: float, yaw: float, *, team_id: int = 1, blue_defends: str = "left",
) -> list[float]:
    """Use the current defending end so +X always points toward the opponent's goal.

    This applies only to the explicit own pose, not body-local observations or
    world-frame truth. A rotated yaw is normalized to [-pi, pi). The same
    transform converts a team-relative pose back to world coordinates.
    """
    if team_id not in (1, 2):
        raise ValueError(f"unsupported team_id: {team_id!r}")
    if blue_defends not in ("left", "right"):
        raise ValueError(f"unsupported defending end: {blue_defends!r}")
    if (team_id == 2) == (blue_defends == "left"):
        return [-float(x), -float(y), float(yaw) % math.tau - math.pi]
    return [float(x), float(y), float(yaw)]
