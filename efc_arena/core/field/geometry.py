"""Generate Arena pitch geometry and dressed MuJoCo scenes."""

from __future__ import annotations

from itertools import chain
import math
import os
from pathlib import Path
from typing import Sequence
import xml.etree.ElementTree as ET

import numpy as np

from .configuration import PITCH_ASSETS
from .dimensions import FieldDimensions


def build_field_line_refs(field: FieldDimensions) -> list[tuple[np.ndarray, np.ndarray]]:
    half_length = field.half_length
    half_width = field.half_width
    penalty_x = half_length - field.penalty_area_length
    goal_x = half_length - field.goal_area_length
    return [
        (np.array([-half_length, half_width], dtype=np.float32), np.array([half_length, half_width], dtype=np.float32)),
        (np.array([-half_length, -half_width], dtype=np.float32), np.array([half_length, -half_width], dtype=np.float32)),
        (np.array([-half_length, -half_width], dtype=np.float32), np.array([-half_length, half_width], dtype=np.float32)),
        (np.array([half_length, -half_width], dtype=np.float32), np.array([half_length, half_width], dtype=np.float32)),
        (np.array([0.0, -half_width], dtype=np.float32), np.array([0.0, half_width], dtype=np.float32)),
        (np.array([penalty_x, field.penalty_area_width / 2.0], dtype=np.float32), np.array([half_length, field.penalty_area_width / 2.0], dtype=np.float32)),
        (np.array([penalty_x, -field.penalty_area_width / 2.0], dtype=np.float32), np.array([half_length, -field.penalty_area_width / 2.0], dtype=np.float32)),
        (np.array([penalty_x, -field.penalty_area_width / 2.0], dtype=np.float32), np.array([penalty_x, field.penalty_area_width / 2.0], dtype=np.float32)),
        (np.array([-half_length, field.penalty_area_width / 2.0], dtype=np.float32), np.array([-penalty_x, field.penalty_area_width / 2.0], dtype=np.float32)),
        (np.array([-half_length, -field.penalty_area_width / 2.0], dtype=np.float32), np.array([-penalty_x, -field.penalty_area_width / 2.0], dtype=np.float32)),
        (np.array([-penalty_x, -field.penalty_area_width / 2.0], dtype=np.float32), np.array([-penalty_x, field.penalty_area_width / 2.0], dtype=np.float32)),
        (np.array([goal_x, field.goal_area_width / 2.0], dtype=np.float32), np.array([half_length, field.goal_area_width / 2.0], dtype=np.float32)),
        (np.array([goal_x, -field.goal_area_width / 2.0], dtype=np.float32), np.array([half_length, -field.goal_area_width / 2.0], dtype=np.float32)),
        (np.array([goal_x, -field.goal_area_width / 2.0], dtype=np.float32), np.array([goal_x, field.goal_area_width / 2.0], dtype=np.float32)),
        (np.array([-half_length, field.goal_area_width / 2.0], dtype=np.float32), np.array([-goal_x, field.goal_area_width / 2.0], dtype=np.float32)),
        (np.array([-half_length, -field.goal_area_width / 2.0], dtype=np.float32), np.array([-goal_x, -field.goal_area_width / 2.0], dtype=np.float32)),
        (np.array([-goal_x, -field.goal_area_width / 2.0], dtype=np.float32), np.array([-goal_x, field.goal_area_width / 2.0], dtype=np.float32)),
    ]


def field_center_circle_points(field: FieldDimensions, segments: int = 48) -> list[tuple[np.ndarray, np.ndarray]]:
    if field.circle_radius <= 0.0:
        return []
    refs: list[tuple[np.ndarray, np.ndarray]] = []
    count = max(8, int(segments))
    for index in range(count):
        theta0 = 2.0 * np.pi * float(index) / float(count)
        theta1 = 2.0 * np.pi * float(index + 1) / float(count)
        refs.append(
            (
                np.array([field.circle_radius * np.cos(theta0), field.circle_radius * np.sin(theta0)], dtype=np.float32),
                np.array([field.circle_radius * np.cos(theta1), field.circle_radius * np.sin(theta1)], dtype=np.float32),
            )
        )
    return refs


def field_corner_arc_points(field: FieldDimensions, segments: int = 12) -> list[tuple[np.ndarray, np.ndarray]]:
    if field.corner_arc_radius <= 0.0:
        return []
    count = max(4, int(segments))
    half_length = field.half_length
    half_width = field.half_width
    corners = (
        ((-half_length, half_width), (-np.pi / 2.0, 0.0)),
        ((half_length, half_width), (np.pi, 3.0 * np.pi / 2.0)),
        ((-half_length, -half_width), (0.0, np.pi / 2.0)),
        ((half_length, -half_width), (np.pi / 2.0, np.pi)),
    )
    refs: list[tuple[np.ndarray, np.ndarray]] = []
    for (cx, cy), (theta_start, theta_end) in corners:
        for index in range(count):
            theta0 = theta_start + (theta_end - theta_start) * float(index) / float(count)
            theta1 = theta_start + (theta_end - theta_start) * float(index + 1) / float(count)
            refs.append(
                (
                    np.array([cx + field.corner_arc_radius * np.cos(theta0), cy + field.corner_arc_radius * np.sin(theta0)], dtype=np.float32),
                    np.array([cx + field.corner_arc_radius * np.cos(theta1), cy + field.corner_arc_radius * np.sin(theta1)], dtype=np.float32),
                )
            )
    return refs


def field_penalty_mark_positions(field: FieldDimensions) -> Sequence[tuple[float, float]]:
    x = field.half_length - field.penalty_dist
    return ((0.0, 0.0), (x, 0.0), (-x, 0.0))


def field_penalty_arc_points(field: FieldDimensions, segments: int = 32):
    radius = field.penalty_arc_radius
    if not radius:
        return
    angle = math.acos((field.penalty_area_length - field.penalty_dist) / radius)
    for sign in (-1, 1):
        x = field.half_length - field.penalty_dist
        points = [(sign * (x - radius * math.cos(t)), radius * math.sin(t))
                  for t in np.linspace(-angle, angle, segments + 1)]
        yield from zip(points, points[1:])


FIELD_LINE_Z = 0.003
_PAINT_HALF_THICKNESS = 0.0005
FIELD_LINE_RGBA = "0.90 0.95 0.91 1.0"
FIELD_MARK_RGBA = "0.90 0.95 0.91 1.0"
# Default-visible MuJoCo group reserved for paint, so one ray mask can skip it.
FIELD_PAINT_GROUP = 2


def _append_paint_line(worldbody: ET.Element, start, end, half_width: float) -> None:
    ax, ay = map(float, start)
    bx, by = map(float, end)
    dx, dy = bx - ax, by - ay
    length = math.hypot(dx, dy)
    if not length:
        return
    # The paint lies just above the turf. Extend each strip by half its width
    # at both ends so adjacent strips meet cleanly at corners and arc joins.
    ET.SubElement(
        worldbody,
        "geom",
        {
            "type": "box",
            "pos": f"{(ax + bx) / 2} {(ay + by) / 2} {FIELD_LINE_Z}",
            "euler": f"0 0 {math.atan2(dy, dx)}",
            "size": f"{length / 2 + half_width} {half_width} {_PAINT_HALF_THICKNESS}",
            "contype": "0",
            "conaffinity": "0",
            "group": str(FIELD_PAINT_GROUP),
            "rgba": FIELD_LINE_RGBA,
            "castshadow": "false",
        },
    )


def _append_marker(worldbody: ET.Element, pos: tuple[float, float], radius: float, rgba: str) -> None:
    ET.SubElement(
        worldbody,
        "geom",
        {
            "type": "cylinder",
            "size": f"{radius} {_PAINT_HALF_THICKNESS}",
            "pos": f"{pos[0]} {pos[1]} {FIELD_LINE_Z}",
            "contype": "0",
            "conaffinity": "0",
            "group": str(FIELD_PAINT_GROUP),
            "rgba": rgba,
            "castshadow": "false",
        },
    )


def _append_box(worldbody: ET.Element, size: tuple[float, float, float], pos: tuple[float, float, float], *, visible: bool) -> None:
    attrs = {
        "type": "box",
        "size": f"{size[0]} {size[1]} {size[2]}",
        "pos": f"{pos[0]} {pos[1]} {pos[2]}",
        "rgba": "1.0 1.0 1.0 1.0" if visible else "1.0 1.0 1.0 0.0",
    }
    if visible:
        attrs.update({"contype": "0", "conaffinity": "0", "group": "1"})
    else:
        attrs["castshadow"] = "false"
    ET.SubElement(worldbody, "geom", attrs)


def _append_goal_bar(
    worldbody: ET.Element,
    start: tuple[float, float, float],
    end: tuple[float, float, float],
    radius: float,
) -> None:
    ET.SubElement(
        worldbody,
        "geom",
        {
            "type": "capsule",
            "fromto": " ".join(str(value) for value in (*start, *end)),
            "size": str(radius),
            "rgba": "1.0 1.0 1.0 1.0",
            "material": "enamel",
            "group": "1",
        },
    )


def _paint_segments(field: FieldDimensions):
    return chain(
        build_field_line_refs(field), field_center_circle_points(field),
        field_corner_arc_points(field), field_penalty_arc_points(field),
    )


def _append_field_lines(worldbody: ET.Element, field: FieldDimensions) -> None:
    for start, end in _paint_segments(field):
        _append_paint_line(worldbody, start, end, field.line_width / 2.0)
    if field.corner_flags:
        for x in (-field.half_length, field.half_length):
            for y in (-field.half_width, field.half_width):
                decor = dict(contype="0", conaffinity="0", group="1")
                ET.SubElement(worldbody, "geom", type="capsule", size=".018",
                              fromto=f"{x} {y} 0 {x} {y} 1.55", rgba="1 1 1 1", **decor)
                ET.SubElement(worldbody, "geom", type="box", size=".2 .008 .13",
                              pos=f"{x + math.copysign(.2, x)} {y} 1.42", rgba="1 .57 .05 1", **decor)

def _append_field_marks(worldbody: ET.Element, field: FieldDimensions) -> None:
    radius = field.penalty_mark_size / 2.0
    for x, y in field_penalty_mark_positions(field):
        _append_marker(worldbody, (x, y), radius, FIELD_MARK_RGBA)


def _append_goal_frames(worldbody: ET.Element, field: FieldDimensions) -> None:
    half_length = field.length / 2.0
    radius = field.goal_post_radius
    post_y = field.goal_width / 2.0 + radius
    crossbar_z = field.goal_height + radius

    for sign in (-1.0, 1.0):
        front_x = sign * half_length
        back_x = sign * (half_length + field.goal_depth)
        for y in (-post_y, post_y):
            _append_goal_bar(worldbody, (front_x, y, radius), (front_x, y, crossbar_z), radius)
            _append_goal_bar(worldbody, (back_x, y, radius), (back_x, y, crossbar_z), radius)
            _append_goal_bar(worldbody, (front_x, y, crossbar_z), (back_x, y, crossbar_z), radius)
        _append_goal_bar(worldbody, (front_x, -post_y, crossbar_z), (front_x, post_y, crossbar_z), radius)
        _append_goal_bar(worldbody, (back_x, -post_y, crossbar_z), (back_x, post_y, crossbar_z), radius)

        # Invisible side/back net collision surfaces keep the ball inside the goal while leaving its mouth open.
        net_center_x = (front_x + back_x) / 2.0
        for y in (-post_y, post_y):
            _append_box(
                worldbody,
                (field.goal_depth / 2.0, 0.01, crossbar_z / 2.0),
                (net_center_x, y, crossbar_z / 2.0),
                visible=False,
            )
        _append_box(
            worldbody,
            (0.01, post_y, crossbar_z / 2.0),
            (back_x, 0.0, crossbar_z / 2.0),
            visible=False,
        )


def _asset_path(path: Path, base: Path) -> str:
    try:
        return os.path.relpath(path, base)
    except ValueError:  # Windows paths on different drives cannot be relative.
        return str(path.resolve())


def dress_pitch(root: ET.Element, field: FieldDimensions, art_dir: Path, output_dir: Path) -> None:
    asset = root.find("asset")
    world = root.find("worldbody")
    compiler = root.find("compiler")
    assert asset is not None and world is not None and compiler is not None
    for tag in ("texture", "material"):
        for item in asset.findall(tag):
            if item.get("name") in {"texplane", "matplane", "groundplane"}:
                asset.remove(item)
    for item in list(world):
        if item.tag == "light" or (item.tag == "geom" and item.get("name") in {"ground", "floor"}):
            world.remove(item)

    compiler.set("texturedir", _asset_path(art_dir, output_dir))
    for name in ("turf", "surround", "football", "seating"):
        ET.SubElement(asset, "texture", name=name, type="2d", file=f"{name}.png")
    pitch_x = max(field.outer_length / 2, field.half_length + field.goal_depth + field.goal_post_radius)
    pitch_y = field.outer_width / 2
    tile = field.length / 5
    ET.SubElement(asset, "material", name="turf", texture="turf", metallic="0", roughness=".98",
                  texrepeat=f"{2*pitch_x/tile:g} {2*pitch_y/tile:g}")
    ET.SubElement(asset, "material", name="surround", texture="surround", metallic="0", roughness=".91")
    ET.SubElement(asset, "material", name="football", texture="football", metallic="0", roughness=".46")
    ET.SubElement(asset, "material", name="seating", texture="seating", roughness=".82")
    ET.SubElement(asset, "material", name="enamel", metallic=".03", roughness=".54")

    sky = asset.find("texture[@type='skybox']")
    if sky is not None:
        sky.attrib.update(rgb1=".31 .53 .69", rgb2=".76 .82 .81")
    ET.SubElement(asset, "texture", name="arena", type="cube", file="arena.png",
                  gridsize="1 6", gridlayout="RLUDFB", colorspace="linear")
    ET.SubElement(world, "light", name="arena", type="image", texture="arena", intensity="68000")
    ET.SubElement(world, "light", name="daylight", type="directional", pos="-7 -6 10",
                  dir=".58 .61 -1", diffuse="1 .98 .94", intensity="105000", castshadow="true")
    # Plane half-sizes bound only the rendered carpet. MuJoCo still collides
    # with an infinite plane at z=0, with the original ground contact settings.
    ET.SubElement(world, "geom", name="ground", type="plane", pos="0 0 0",
                  size=f"{pitch_x:g} {pitch_y:g} 1", material="turf", condim="1")
    decor = dict(type="plane", group="1", contype="0", conaffinity="0", castshadow="false")
    ET.SubElement(world, "geom", name="track", pos="0 0 -.055", size=f"{pitch_x/.72:g} {pitch_y/.70:g} 1",
                  material="surround", **decor)
    ET.SubElement(world, "geom", name="concourse", pos="0 0 -.12", size="0 0 1",
                  rgba=".12 .17 .20 1", **decor)

    depth, width, height = field.goal_depth, field.goal_width/2 + field.goal_post_radius, field.goal_height
    mesh_dir = output_dir / compiler.get("meshdir", "")
    ET.SubElement(asset, "mesh", name="goal_net", file=_asset_path(art_dir / "net.obj", mesh_dir),
                  scale=f"{depth:g} {width:g} {height:g}", inertia="shell")
    for side, quat in ((1, "1 0 0 0"), (-1, "0 0 0 1")):
        ET.SubElement(world, "geom", type="mesh", mesh="goal_net", pos=f"{side*field.half_length:g} 0 0",
                      quat=quat, group="1", contype="0", conaffinity="0", castshadow="false",
                      rgba=".71 .78 .73 1")
    # Seat banks face inwards. Keep the near touchline open on the compact field.
    stadium = field.full_stands
    # Fit four 8.56 m sections between the two end banks (two on a small pitch).
    scale = min(1, pitch_x / .72 / (8.56 * (2 if stadium else 1)))
    ET.SubElement(asset, "mesh", name="terrace", file=_asset_path(art_dir / "stand.obj", mesh_dir),
                  scale=f"{scale:g} {scale:g} {scale:g}", inertia="shell")
    banks = [(0, pitch_y/.70, 2)]
    if stadium:
        banks = [(0, pitch_y/.70, 4), (math.pi, pitch_y/.70, 4),
                 (math.pi/2, pitch_x/.72, 3), (-math.pi/2, pitch_x/.72, 3)]
    for angle, distance, count in banks:
        if stadium:
            # Back wall closes the gaps between perpendicular banks.
            pos = f"{-(distance+3.5)*math.sin(angle):g} {(distance+3.5)*math.cos(angle):g} 1.4"
            ET.SubElement(world, "geom", type="box", size=f"{20 if count == 4 else 15} .1 1.4",
                          pos=pos, euler=f"0 0 {angle}", rgba=".10 .16 .2 1",
                          group="1", contype="0", conaffinity="0", castshadow="false")
        for i in range(count):
            offset = (i - (count-1)/2) * 8.56 * scale
            x = offset * math.cos(angle) - (distance + .45 * scale) * math.sin(angle)
            y = offset * math.sin(angle) + (distance + .45 * scale) * math.cos(angle)
            ET.SubElement(world, "geom", type="mesh", mesh="terrace", material="seating", group="1",
                          contype="0", conaffinity="0", pos=f"{x:g} {y:g} 0", euler=f"0 0 {angle}")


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
    dress_pitch(root, field, PITCH_ASSETS / "materials", output_dir)
    _append_field_lines(worldbody, field)
    _append_field_marks(worldbody, field)
    _append_goal_frames(worldbody, field)

    # Geometric camera rays and offscreen RGBD use the same layered pitch.
    # Separate visible turf from the fixed collision plane at z=0; the
    # field paint is at 3 mm and stays visible above the turf.
    ground = next(
        (child for child in worldbody if child.tag == "geom" and child.get("name") == "ground"),
        None,
    )
    if ground is not None:
        visual = ET.Element("geom", dict(ground.attrib))
        visual.attrib.update(name="turf_visual", pos="0 0 0.002", contype="0",
                             conaffinity="0", group="1", castshadow="false")
        worldbody.insert(list(worldbody).index(ground) + 1, visual)
    for name, z in (("track", "0.001"), ("concourse", "0.0005")):
        for child in worldbody:
            if child.tag == "geom" and child.get("name") == name:
                child.set("pos", f"0 0 {z}")
    pitch_only = output_dir / "pitch_only.xml"
    ET.ElementTree(root).write(pitch_only, encoding="utf-8", xml_declaration=False)
    return pitch_only


def geometric_pitch_features(field: FieldDimensions, *, model=None) -> dict:
    """Return exactly the field lines and landmarks visible to virtual cameras."""
    lines = _paint_segments(field)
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
