"""Generate standalone dressed pitch MJCF for the Workbench."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path

from ._t2_appearance import dress_t2
from ._pitch_geometry import (
    FIELD_LINE_RGBA,
    FIELD_LINE_Z,
    FIELD_PAINT_GROUP,
    FieldDimensions,
    _append_field_lines,
    _append_field_marks,
    _append_goal_frames,
    dress_pitch,
)


WORKBENCH_GOAL_HEIGHT_M = 1.6
PITCH_ASSETS = Path(__file__).resolve().parents[1] / "assets" / "pitch"
STADIUM = FieldDimensions(
    "2025_5v5", 22.0, 14.0, 3.5, 2.6, 2.0, 5.0, 8.0, 2.0, 5.0,
    goal_height=WORKBENCH_GOAL_HEIGHT_M, corner_arc_radius=1.0, line_width=0.12,
    penalty_mark_size=0.15, lines_mesh="2025_5v5_Lines.stl",
)
BEIJING = FieldDimensions(
    "2026_beijing_5v5", 22., 14., 3.5, 3., 2., 5., 8., 2., 5.,
    goal_depth=1., goal_height=1.5, goal_post_radius=.05, border_strip_width=1.,
    corner_arc_radius=.7, line_width=.08, penalty_mark_size=.15,
    lines_mesh="2026_beijing_5v5_Lines.stl",
)
FIFA = FieldDimensions(
    "fifa_11v11", length=105.0, width=68.0, penalty_dist=11.0, goal_width=7.32,
    circle_radius=9.15, penalty_area_length=16.5, penalty_area_width=40.32,
    goal_area_length=5.5, goal_area_width=18.32, goal_height=2.44, goal_depth=2.0,
    goal_post_radius=0.06, border_strip_width=4.0, corner_arc_radius=1.0,
    line_width=0.12, penalty_mark_size=0.22, penalty_arc_radius=9.15,
)
CUSTOM_FIELD_LIMITS = {"length": (8.0, 105.0), "width": (5.0, 68.0)}


def stadium_field_dimensions():
    return STADIUM


def field_for_mode(mode: str, length: float, width: float, goal_width: float):
    if mode == "fifa":
        return FIFA
    if mode == "stadium":
        return stadium_field_dimensions()
    if mode == "beijing2026":
        return BEIJING
    if mode == "compact":
        return demo_field_dimensions(length, width, goal_width)
    if mode == "custom":
        return custom_field_dimensions(length, width)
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
        lines_mesh=None,
    )


TEAM_COLORS = {
    1: (0.10, 0.28, 0.78, 1.0),
    2: (0.78, 0.12, 0.16, 1.0),
}


def tinted_robot_xml(asset, team_id: int, output_dir: Path) -> Path:
    """Dress a workbench copy, leaving the robot plugin's MJCF untouched."""

    rgba = TEAM_COLORS.get(team_id, (0.75, 0.75, 0.75, 1.0))
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / f"robot_{asset.family}_team{team_id}.xml"
    tree = ET.parse(asset.model_path)
    root = tree.getroot()
    compiler = root.find("compiler")
    if compiler is not None:
        compiler.set("meshdir", str(asset.mesh_dir))
    worldbody = root.find("worldbody")
    if worldbody is None:
        raise RuntimeError("robot model has no worldbody")
    robot_body = None
    for child in worldbody:
        if child.tag == "body" and child.attrib.get("name") == asset.profile.root_body_name:
            robot_body = child
            break
    if robot_body is None:
        raise RuntimeError(f"robot body {asset.profile.root_body_name!r} not found")
    tint = " ".join(f"{value:.3f}" for value in rgba)
    if asset.family == "t2":
        dress_t2(root, robot_body, asset.mesh_dir, output_dir, tint)
    else:
        for geom in robot_body.findall("geom"):
            if "visual" in geom.attrib.get("class", ""):
                geom.attrib["rgba"] = tint
    tree.write(target, encoding="utf-8", xml_declaration=False)
    return target


def demo_field_dimensions(
    length: float, width: float, goal_width: float, goal_height: float = WORKBENCH_GOAL_HEIGHT_M
):
    """Small pitch that keeps the real stadium look (turf, goals, stands)."""

    return replace(
        STADIUM,
        type_name="workbench_demo",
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
        lines_mesh=None,
        line_width=max(0.02, length * 0.010),
        penalty_mark_size=max(0.04, length * 0.020),
    )


def build_pitch_only_xml(
    field: FieldDimensions,
    output_dir: Path,
    *,
    physics_options: ET.Element | None = None,
) -> Path:
    """Generate a dressed pitch without robots/ball and return its path."""

    output_dir.mkdir(parents=True, exist_ok=True)
    root = ET.Element("mujoco", model="football_pitch")
    ET.SubElement(root, "compiler", angle="radian")
    if physics_options is not None:
        root.append(physics_options)
    assets = ET.SubElement(root, "asset")
    ET.SubElement(assets, "texture", type="skybox", builtin="gradient", width="512", height="512")
    worldbody = ET.SubElement(root, "worldbody")
    dress_pitch(root, field, PITCH_ASSETS, output_dir)
    if field.lines_mesh:
        ET.SubElement(assets, "mesh", name="pitch_lines", file=str(PITCH_ASSETS / field.lines_mesh))
        ET.SubElement(
            worldbody, "geom", type="mesh", mesh="pitch_lines", pos=f"0 0 {FIELD_LINE_Z}",
            contype="0", conaffinity="0", group=str(FIELD_PAINT_GROUP), rgba=FIELD_LINE_RGBA,
            castshadow="false",
        )
    else:
        _append_field_lines(worldbody, field)
        _append_field_marks(worldbody, field)
    _append_goal_frames(worldbody, field)

    # MuJoCo Studio paints its ground grid at z=0; a coplanar turf plane
    # z-fights with it (white grid swallowing the near field).  Keep the
    # collision plane where it is and add a visual turf quad a few millimetres
    # above it.
    ground = next(
        (child for child in worldbody if child.tag == "geom" and child.attrib.get("name") == "ground"),
        None,
    )
    if ground is not None:
        # Visual turf sits just above the collision plane (and above Studio's
        # z=0 grid), while the field lines stay at 3 mm so they remain visible.
        visual = ET.Element("geom", dict(ground.attrib))
        visual.set("name", "turf_visual")
        visual.set("pos", "0 0 0.002")
        visual.set("contype", "0")
        visual.set("conaffinity", "0")
        visual.set("group", "1")
        visual.set("castshadow", "false")
        worldbody.insert(list(worldbody).index(ground) + 1, visual)
    # Lift the surrounding track/concourse visuals above the grid as well;
    # they are decoration only (contype=0) so physics is unchanged.
    for name, z in (("track", "0.001"), ("concourse", "0.0005")):
        for child in worldbody:
            if child.tag == "geom" and child.attrib.get("name") == name:
                child.set("pos", f"0 0 {z}")
    pitch_only = output_dir / "pitch_only.xml"
    ET.ElementTree(root).write(pitch_only, encoding="utf-8", xml_declaration=False)
    return pitch_only
