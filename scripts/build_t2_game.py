"""Build the two browser LODs from T2's visual STLs. No runtime mesh processing."""
import gzip
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import fast_simplification
import numpy as np
import trimesh

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from robots.t2.profile import T2_PROFILE
from workbench._t2_appearance import ART, _finish


def geometry(mesh, surface, lite):
    # Spending the same fraction on screw threads and the visor collapses the shell.
    shell = surface in ("head", "torso", "rubber")
    ratio = (.055 if shell else .011) if lite else (.26 if shell else .10)
    target = max(160, int(len(mesh.faces) * ratio))
    if lite:
        # Weld sub-millimetre CAD seams before simplifying the distant LOD.
        mesh = mesh.copy()
        mesh.merge_vertices(digits_vertex=3)
        mesh.update_faces(mesh.nondegenerate_faces())
        mesh.update_faces(mesh.unique_faces())
    # The simplifier uses absolute error thresholds. Work in mm, then restore metres.
    vertices, faces = fast_simplification.simplify(
        np.array(mesh.vertices) * 1000, np.array(mesh.faces), target_count=target, agg=7,
    )
    # Reject triangles collapsed by the 10-micron position quantization before shading.
    packed = np.rint(vertices * 100).astype(np.int64)
    a, b, c = packed[faces].transpose(1, 0, 2)
    faces = faces[np.any(np.cross(b - a, c - a), axis=1)]
    reduced = trimesh.Trimesh(packed / 100_000, faces, process=False)
    smooth = trimesh.graph.smooth_shade(reduced, angle=np.radians(32), facet_minarea=None)
    vertices, faces = smooth.vertices, smooth.faces
    # Deduplicate only after splitting hard edges and the helmet UV seam.
    v = np.rint(vertices * 100_000).astype(int)
    weighted = smooth.face_normals[:, None, :] * smooth.face_angles[:, :, None]
    summed = np.zeros_like(vertices)
    np.add.at(summed, faces, weighted)
    normals = np.rint(trimesh.util.unitize(summed) * 127).astype(int)
    corners = np.column_stack((v, normals))[faces]
    if surface in ("head", "torso"):
        x, y, z = vertices[faces].transpose(2, 0, 1)
        if surface == "head":
            u = .5 + np.arctan2(-y, x - .02) / (2 * np.pi)
            u[(np.ptp(u, axis=1, keepdims=True) > .5) & (u < .5)] += 1
            t = (z + .06) / .22
        else:
            u, t = np.full_like(z, .5), (z + .10) / .37
        uv = np.rint(np.dstack((u, np.clip(t, 0, 1))) * 10000).astype(int)
        corners = np.dstack((corners, uv))
    data, faces = np.unique(corners.reshape(-1, corners.shape[-1]), axis=0, return_inverse=True)
    result = dict(xyz=data[:, :3].ravel().tolist(), normal=data[:, 3:6].ravel().tolist(),
                  index=faces.ravel().tolist())
    if data.shape[1] == 8:
        result["uv"] = data[:, 6:].ravel().tolist()
    return result


def build():
    root = ET.parse(T2_PROFILE.model_path(ROOT))
    meshes = {m.get("name"): m.get("file") for m in root.findall("asset/mesh")}
    links = []

    def visit(body, parent):
        joint = body.find("joint")
        name = body.find("geom[@class='visual']").get("mesh")
        assert joint.get("pos", "0 0 0") == "0 0 0"
        index = len(links)
        links.append(dict(
            parent=parent, name=name, surface=_finish(name),
            joint=None if parent < 0 else T2_PROFILE.actuator_names.index(joint.get("name")),
            pos=list(map(float, body.get("pos", "0 0 0").split())),
            quat=list(map(float, body.get("quat", "1 0 0 0").split())),
            axis=list(map(float, joint.get("axis", "0 0 1").split())),
        ))
        for child in body.findall("body"):
            visit(child, index)

    visit(root.find("worldbody/body[@name='trunk']"), -1)
    models = [trimesh.load_mesh(T2_PROFILE.mesh_dir(ROOT) / meshes[link["name"]]) for link in links]
    for level in ("full", "lite"):
        parts = [{**link, **geometry(mesh, link["surface"], level == "lite")}
                 for link, mesh in zip(links, models)]
        data = json.dumps(parts, separators=(",", ":"), allow_nan=False).encode()
        target = ART / f"game-{level}.json.gz"
        target.write_bytes(gzip.compress(data, mtime=0))
        print(level, sum(len(p["index"]) // 3 for p in parts), "triangles", target.stat().st_size, "bytes")


if __name__ == "__main__":
    build()
