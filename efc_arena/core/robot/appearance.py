"""Apply team colours to a match-local copy of a robot's model."""

from pathlib import Path
import xml.etree.ElementTree as ET


TEAM_COLORS = {
    1: (0.10, 0.28, 0.78, 1.0),
    2: (0.78, 0.12, 0.16, 1.0),
}


def tinted_robot_xml(asset, team_id: int, output_dir: Path) -> Path:
    """Tint the visual geoms without changing the installed MJCF."""

    rgba = TEAM_COLORS.get(team_id, (0.75, 0.75, 0.75, 1.0))
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / f"robot_{asset.family}_team{team_id}.xml"
    tree = ET.parse(asset.model_path)
    root = tree.getroot()
    compiler = root.find("compiler")
    if compiler is None:
        compiler = ET.SubElement(root, "compiler")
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
    for geom in robot_body.findall("geom"):
        if "visual" in geom.attrib.get("class", ""):
            geom.attrib["rgba"] = tint
    tree.write(target, encoding="utf-8", xml_declaration=False)
    return target
