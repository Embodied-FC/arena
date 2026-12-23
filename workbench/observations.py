"""Supply the virtual camera with the same field features drawn by the pitch."""

from __future__ import annotations

import numpy as np

from ._pitch_geometry import (
    FIELD_LINE_RGBA,
    FIELD_PAINT_GROUP,
    FieldDimensions,
    build_field_line_refs,
    field_center_circle_points,
    field_corner_arc_points,
    field_penalty_arc_points,
    field_penalty_mark_positions,
)


def geometric_pitch_features(field: FieldDimensions, *, model=None) -> dict:
    lines = build_field_line_refs(field)
    if field.circle_radius > 0.0:
        lines.extend(field_center_circle_points(field))
    lines.extend(field_corner_arc_points(field))
    lines.extend(field_penalty_arc_points(field))
    radius = field.goal_post_radius
    y = field.goal_width / 2.0 + radius
    paint = []
    if model is not None:
        color = np.fromstring(FIELD_LINE_RGBA, sep=" ")
        paint = np.flatnonzero(
            (model.geom_bodyid == 0) & (model.geom_group == FIELD_PAINT_GROUP)
            & np.all(np.isclose(model.geom_rgba, color), axis=1)
        ).tolist()
    return {
        "field_lines": tuple(((*a, 0.0), (*b, 0.0)) for a, b in lines if not np.array_equal(a, b)),
        "goal_posts": tuple(
            (x, yy, radius, field.goal_height + radius, radius)
            for x in (-field.half_length, field.half_length) for yy in (-y, y)
        ),
        "field_marks": tuple(
            (x, y, field.penalty_mark_size / 2.0)
            for x, y in field_penalty_mark_positions(field) if x != 0.0
        ),
        "paint_geom_ids": paint,
    }
