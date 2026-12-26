"""Load Arena field presets and generate room-sized pitches."""

from __future__ import annotations

from dataclasses import fields, replace
from pathlib import Path
import re

import yaml

from .dimensions import FieldDimensions


PITCH_ASSETS = Path(__file__).resolve().parents[2] / "assets" / "pitch"
PRESET_DIR = PITCH_ASSETS / "presets"
CUSTOM_FIELD_LIMITS = {"length": (8.0, 105.0), "width": (5.0, 68.0)}
_SPECIAL_MODES = ("none", "compact", "custom")
_MODE_PATTERN = re.compile(r"[a-z][a-z0-9_-]*")
_DIMENSION_KEYS = frozenset(dimension.name for dimension in fields(FieldDimensions))
_PRESET_BYTES_LIMIT = 16_384


class _PresetLoader(yaml.SafeLoader):
    """Presets are flat scalar mappings, with each dimension specified once."""

    def construct_mapping(self, node, deep=False):
        keys = set()
        for key, value in node.value:
            if not isinstance(key, yaml.ScalarNode) or key.tag != "tag:yaml.org,2002:str":
                raise ValueError("preset keys must be strings")
            if key.value in keys:
                raise ValueError(f"duplicate key {key.value!r}")
            if not isinstance(value, yaml.ScalarNode):
                raise ValueError(f"preset field {key.value!r} must be a scalar")
            keys.add(key.value)
        return super().construct_mapping(node, deep=deep)


def _preset_modes() -> tuple[str, ...]:
    return tuple(sorted(
        path.stem for path in PRESET_DIR.glob("*.yaml")
        if _MODE_PATTERN.fullmatch(path.stem)
        and path.stem not in _SPECIAL_MODES
        and not path.is_symlink()
        and path.is_file()
    ))


def pitch_modes() -> tuple[str, ...]:
    """Return the built-in modes followed by the available preset file stems."""

    return _SPECIAL_MODES + _preset_modes()


def _load_preset(mode: str) -> FieldDimensions:
    path = PRESET_DIR / f"{mode}.yaml"
    try:
        with path.open("rb") as source:
            data = source.read(_PRESET_BYTES_LIMIT + 1)
        if len(data) > _PRESET_BYTES_LIMIT:
            raise ValueError(f"preset exceeds {_PRESET_BYTES_LIMIT} bytes")
        values = yaml.load(data, Loader=_PresetLoader)
        if not isinstance(values, dict):
            raise ValueError("expected a mapping of field dimensions")
        unknown = values.keys() - _DIMENSION_KEYS
        if unknown:
            raise ValueError("unknown fields: " + ", ".join(sorted(unknown)))
        return FieldDimensions(**values)
    except (OSError, TypeError, ValueError, RecursionError, yaml.YAMLError) as exc:
        raise ValueError(f"invalid pitch preset {path.name}: {exc}") from exc


# Stable named dimensions remain available to callers that use these rulesets.
STADIUM = _load_preset("stadium")
BEIJING = _load_preset("beijing2026")
FIFA = _load_preset("fifa")
WORKBENCH_GOAL_HEIGHT_M = STADIUM.goal_height


def stadium_field_dimensions() -> FieldDimensions:
    return STADIUM


def field_for_mode(mode: str, length: float = 3.0, width: float = 2.4, goal_width: float = 1.2) -> FieldDimensions:
    if mode == "compact":
        return demo_field_dimensions(length, width, goal_width)
    if mode == "custom":
        return custom_field_dimensions(length, width)
    if mode in _preset_modes():
        return _load_preset(mode)
    raise ValueError(f"unknown pitch mode {mode!r}")


def custom_field_dimensions(length: float, width: float) -> FieldDimensions:
    """Fit the Arena markings to a room's dimensions in metres."""

    for axis, value in (("length", length), ("width", width)):
        lower, upper = CUSTOM_FIELD_LIMITS[axis]
        if type(value) not in (int, float) or not lower <= value <= upper:
            raise ValueError(f"custom field {axis} must be between {lower:g} and {upper:g} metres")
    dx, dy = length / STADIUM.length, width / STADIUM.width
    uniform = min(dx, dy)
    return replace(
        STADIUM,
        type_name="custom",
        length=float(length),
        width=float(width),
        goal_width=max(1.2, min(FIFA.goal_width, STADIUM.goal_width * dy)),
        penalty_dist=STADIUM.penalty_dist * dx,
        penalty_area_length=STADIUM.penalty_area_length * dx,
        penalty_area_width=STADIUM.penalty_area_width * dy,
        goal_area_length=STADIUM.goal_area_length * dx,
        goal_area_width=STADIUM.goal_area_width * dy,
        circle_radius=STADIUM.circle_radius * uniform,
        corner_arc_radius=STADIUM.corner_arc_radius * uniform,
        full_stands=False,
    )


def demo_field_dimensions(
    length: float, width: float, goal_width: float, goal_height: float = WORKBENCH_GOAL_HEIGHT_M
) -> FieldDimensions:
    """Small pitch that keeps the real stadium look (turf, goals, stands)."""

    return replace(
        STADIUM,
        type_name="demo",
        length=float(length),
        width=float(width),
        goal_width=float(goal_width),
        goal_height=float(goal_height),
        penalty_dist=length * 0.22,
        penalty_area_length=length * 0.23,
        penalty_area_width=width * 0.60,
        goal_area_length=length * 0.12,
        goal_area_width=width * 0.45,
        circle_radius=length * 0.12,
        border_strip_width=length * 0.08,
        corner_arc_radius=length * 0.03,
        full_stands=False,
        line_width=max(0.02, length * 0.010),
        penalty_mark_size=max(0.04, length * 0.020),
    )
