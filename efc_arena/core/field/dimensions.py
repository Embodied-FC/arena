"""Dimensions shared by Arena physics, rendering, and perception."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from numbers import Real


@dataclass(frozen=True)
class FieldDimensions:
    type_name: str
    length: float
    width: float
    penalty_dist: float
    goal_width: float
    circle_radius: float
    penalty_area_length: float
    penalty_area_width: float
    goal_area_length: float
    goal_area_width: float
    goal_depth: float = 0.65
    goal_height: float = 1.0
    goal_post_radius: float = 0.05
    border_strip_width: float = 1.0
    corner_arc_radius: float = 0.0
    line_width: float = 0.05
    penalty_mark_size: float = 0.10
    penalty_arc_radius: float = 0.0
    full_stands: bool = field(default=False, kw_only=True)
    corner_flags: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        if not isinstance(self.type_name, str) or not self.type_name.strip():
            raise ValueError("field type_name must be a non-empty string")
        if type(self.full_stands) is not bool or type(self.corner_flags) is not bool:
            raise ValueError("field full_stands and corner_flags must be booleans")
        values = {
            "length": self.length,
            "width": self.width,
            "penalty_dist": self.penalty_dist,
            "goal_width": self.goal_width,
            "circle_radius": self.circle_radius,
            "penalty_area_length": self.penalty_area_length,
            "penalty_area_width": self.penalty_area_width,
            "goal_area_length": self.goal_area_length,
            "goal_area_width": self.goal_area_width,
            "goal_depth": self.goal_depth,
            "goal_height": self.goal_height,
            "goal_post_radius": self.goal_post_radius,
            "border_strip_width": self.border_strip_width,
            "corner_arc_radius": self.corner_arc_radius,
            "line_width": self.line_width,
            "penalty_mark_size": self.penalty_mark_size,
            "penalty_arc_radius": self.penalty_arc_radius,
        }
        for key, value in values.items():
            try:
                valid = isinstance(value, Real) and not isinstance(value, bool) and math.isfinite(value)
            except OverflowError:
                valid = False
            if not valid:
                raise ValueError(f"field {key} must be a finite number")
        for key in ("length", "width", "goal_width", "goal_depth", "goal_height", "goal_post_radius", "line_width", "penalty_mark_size"):
            if float(values[key]) <= 0.0:
                raise ValueError(f"field {key} must be positive")
        for key in (
            "penalty_dist", "circle_radius", "penalty_area_length", "penalty_area_width",
            "goal_area_length", "goal_area_width", "border_strip_width", "corner_arc_radius", "penalty_arc_radius",
        ):
            if float(values[key]) < 0.0:
                raise ValueError(f"field {key} must be non-negative")
        if self.goal_width > self.width or self.penalty_area_width > self.width or self.goal_area_width > self.width:
            raise ValueError("goal and area widths must fit inside the field width")
        if self.penalty_dist > self.length * 0.5:
            raise ValueError("penalty_dist must fit inside one field half")
        if self.penalty_area_length > self.length * 0.5 or self.goal_area_length > self.length * 0.5:
            raise ValueError("penalty and goal area lengths must fit inside one field half")
        if self.goal_area_length > self.penalty_area_length or self.goal_area_width > self.penalty_area_width:
            raise ValueError("goal area must fit inside the penalty area")
        half_span = min(self.half_length, self.half_width)
        if self.circle_radius > half_span:
            raise ValueError("centre-circle radius must fit inside the field")
        if self.corner_arc_radius > half_span:
            raise ValueError("corner-arc radius must fit inside the field")
        if self.penalty_arc_radius:
            if abs(self.penalty_area_length - self.penalty_dist) >= self.penalty_arc_radius:
                raise ValueError("penalty arc must intersect the front of the penalty area")
            if (self.penalty_arc_radius > self.half_width
                    or self.penalty_dist + self.penalty_arc_radius > self.half_length):
                raise ValueError("penalty arc must fit inside one field half")
        if max(self.line_width, self.penalty_mark_size) > min(self.length, self.width):
            raise ValueError("line width and penalty mark size must fit inside the field")
        if not math.isfinite(self.outer_length) or not math.isfinite(self.outer_width):
            raise ValueError("outer field dimensions must be finite")

    @property
    def outer_length(self) -> float:
        return self.length + self.border_strip_width * 2.0

    @property
    def outer_width(self) -> float:
        return self.width + self.border_strip_width * 2.0

    @property
    def half_length(self) -> float:
        return self.length / 2.0

    @property
    def half_width(self) -> float:
        return self.width / 2.0

    def to_payload(self) -> dict[str, float | str | bool]:
        return {
            "type": self.type_name,
            "length": self.length,
            "width": self.width,
            "penalty_dist": self.penalty_dist,
            "goal_width": self.goal_width,
            "circle_radius": self.circle_radius,
            "penalty_area_length": self.penalty_area_length,
            "penalty_area_width": self.penalty_area_width,
            "goal_area_length": self.goal_area_length,
            "goal_area_width": self.goal_area_width,
            "goal_depth": self.goal_depth,
            "goal_height": self.goal_height,
            "goal_post_radius": self.goal_post_radius,
            "border_strip_width": self.border_strip_width,
            "corner_arc_radius": self.corner_arc_radius,
            "line_width": self.line_width,
            "penalty_mark_size": self.penalty_mark_size,
            "penalty_arc_radius": self.penalty_arc_radius,
            "full_stands": self.full_stands,
            "corner_flags": self.corner_flags,
            "outer_length": self.outer_length,
            "outer_width": self.outer_width,
        }
