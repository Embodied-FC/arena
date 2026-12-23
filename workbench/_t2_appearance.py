"""Adapt Arena's Silver/Graphite v3 materials to the T2 workbench visuals."""

from pathlib import Path
import xml.etree.ElementTree as ET

import numpy as np


ART = Path(__file__).resolve().parents[1] / "assets" / "t2"
# T2MaterialTools.MaterialForPart: sRGB, metallic, 1 - smoothness.
PALETTE = {
    "titanium": ("0.4 0.405 0.41", ".78", ".52"),
    "graphite": (".085 .09 .10", ".48", ".64"),
    "rubber": (".022 .025 .028", "0", ".78"),
    "steel": (".34 .35 .37", ".9", ".35"),
}
SURFACES = {"head_pitch_link": "head", "trunk": "torso"}


def _finish(part: str) -> str:
    if part in SURFACES:
        return SURFACES[part]
    if "shoulder" in part:
        return "kit"
    if "ankle_roll" in part or "wrist_yaw" in part:
        return "rubber"
    if part == "waist_pitch_link" or "wrist_roll" in part:
        return "steel"
    if part in ("head_yaw_link", "waist_roll_link") or any(
        joint in part for joint in ("elbow_yaw", "hip_pitch", "ankle_pitch", "wrist_pitch")
    ):
        return "graphite"
    return "titanium"


def _surface_mesh(source: Path, target: Path, surface: str) -> None:
    # The binary STLs have no UVs. Keep the original triangles and give only
    # the visual copy a MuJoCo MSH stream with Arena's local-space projection.
    triangle = np.dtype([("normal", "<3f4"), ("corners", "<f4", (3, 3)), ("attr", "<u2")])
    corners = np.fromfile(source, dtype=triangle, offset=84)["corners"]
    x, y, z = corners.transpose(2, 0, 1)
    if surface == "head":
        u = .5 + np.arctan2(-y, x - .02) / (2 * np.pi)
        # Unwrap only triangles crossing the back of the helmet.
        u[(np.ptp(u, axis=1, keepdims=True) > .5) & (u < .5)] += 1
        v = (z + .06) / .22
    else:
        u = np.full_like(z, .5)
        v = (z + .10) / .37
    xyzuv = np.dstack((corners, u, 1 - np.clip(v, 0, 1)))
    vertices, indices = np.unique(xyzuv.reshape(-1, 5), axis=0, return_inverse=True)
    with target.open("wb") as out:
        np.array([len(vertices), 0, len(vertices), len(corners)], dtype="<i4").tofile(out)
        vertices[:, :3].astype("<f4").tofile(out)
        vertices[:, 3:].astype("<f4").tofile(out)
        indices.astype("<i4").tofile(out)


def dress_t2(root: ET.Element, body: ET.Element, mesh_dir: Path, cache: Path, tint: str) -> None:
    assets = root.find("asset")
    for name, (rgb, metallic, roughness) in PALETTE.items():
        ET.SubElement(assets, "material", name=name, rgba=f"{rgb} 1",
                      metallic=metallic, roughness=roughness)
    ET.SubElement(assets, "material", name="kit", rgba=tint, metallic=".16", roughness=".38")
    for part, name in SURFACES.items():
        mesh = assets.find(f"mesh[@name='{part}']")
        path = cache / f"{part}.msh"
        if not path.exists():
            _surface_mesh(mesh_dir / mesh.get("file"), path, name)
        mesh.attrib.pop("content_type", None)
        mesh.set("file", str(path.resolve()))
        mat = ET.SubElement(assets, "material", name=name, metallic="1", roughness="1")
        for role, suffix, space in (("rgb", "", "sRGB"), ("orm", "_orm", "linear")):
            texture = name + suffix
            ET.SubElement(assets, "texture", name=texture, type="2d", colorspace=space,
                          file=str(ART / f"{texture}.png"))
            ET.SubElement(mat, "layer", texture=texture, role=role)
    for geom in body.iter("geom"):
        if geom.get("class") == "visual":
            # Default MJCF grey allows the material to supply its own base colour.
            geom.set("rgba", ".5 .5 .5 1")
            geom.set("material", _finish(geom.get("mesh")))
