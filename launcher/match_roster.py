"""Seat numbering, legacy lineup defaults, and physical body resolution."""

import re

TEAM_NUMBERS = (117, 118)
HARDWARE_TEAM_LIMIT = 5
DEFAULT_FIELD = "beijing2026"
HARDWARE_FIELDS = (DEFAULT_FIELD, "stadium")
LEGACY_PRESETS = {1: "t2-5v5", 2: "t2"}
LEGACY_BODY_ID = "t2/v1p2-games-2026"
BODY_ID = re.compile(r"[a-z0-9][a-z0-9_.-]*/[a-z0-9][a-z0-9_.-]*(?:\+[a-z0-9-]+(?:\.[a-z0-9-]+)*)?")


def hardware_seats(blue: int, red: int) -> tuple[tuple[str, int, int], ...]:
    """Resolve the two seat counts to Arena side IDs and native jersey numbers."""
    counts = (blue, red)
    if any(type(count) is not int or not 0 <= count <= HARDWARE_TEAM_LIMIT for count in counts):
        raise ValueError(f"Expected blue and red roster counts from 0 to {HARDWARE_TEAM_LIMIT}")
    if not any(counts):
        raise ValueError("Expected at least one robot in the roster")
    return tuple(
        (f"{side}_{player}", team, player)
        for (side, team), count in zip((("blue", 1), ("red", 2)), counts)
        for player in range(1, count + 1)
    )


def hardware_body_roster(bodies):
    """Check explicit body assignments and derive the existing official lineup."""
    if not isinstance(bodies, dict) or not bodies:
        raise ValueError("Expected roster mapping each robot ID to its body ID")
    if any(not isinstance(name, str) or not re.fullmatch(r"(blue|red)_[1-9][0-9]*", name) for name in bodies):
        raise ValueError("Expected roster seat IDs like blue_1 or red_1")
    blue = sum(name.startswith("blue_") for name in bodies)
    red = len(bodies) - blue
    seats = hardware_seats(blue, red)
    if {name for name, _, _ in seats} != bodies.keys():
        raise ValueError("Expected roster seat IDs numbered consecutively from 1 on each side")
    for name, body in bodies.items():
        if not isinstance(body, str) or not BODY_ID.fullmatch(body) or any(
            len(part) > 64 for part in body.split("/")
        ):
            raise ValueError(f"Invalid body ID for roster seat {name}; expected family/version")
    return seats, blue, red


def resolve_robot_bodies(root, bodies):
    """Resolve only the declared bodies through Arena's physical asset registry."""
    from efc_arena.core.robot.assets import discover

    registry = discover(root)
    assets = {}
    for name, body in bodies.items():
        try:
            asset = registry.get(body)
        except (OSError, ValueError) as exc:
            raise ValueError(f"{name}: {exc}") from exc
        if asset.key != body:
            raise ValueError(f"{name}: body ID {body!r} must use its canonical key {asset.key!r}")
        assets[name] = asset
    return assets
