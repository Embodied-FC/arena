"""Offline playback uses the same template and modules as the referee console."""

import base64
import gzip
import hashlib
import json
import random
import re
import struct
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def run_export(archive, output, *options):
    return subprocess.run(
        [sys.executable, "-I", ROOT / "launcher/export_replay.py", archive.name,
         "--html", output.relative_to(archive.parent), *options],
        cwd=archive.parent, capture_output=True, text=True,
    )


def embedded(page, name):
    tag = re.search(rf'<script type="application/octet-stream" id="offline-{name}"([^>]*)>'
                    r'([A-Za-z0-9+/=]+)</script>', page)
    return tag[1], base64.b64decode(tag[2], validate=True)


def test_export_is_self_contained_and_treats_archive_as_data(tmp_path):
    archive = tmp_path / "analysis.json.gz"
    output = tmp_path / "offline" / "index.html"
    untrusted = '</script><img src="https://invalid.example/unsafe">'
    player = {"pilot": untrusted, "pose": [5, 0, 3.14], "vision": [], "visible": [],
              "upright": True, "can_act": True, "decision": None}
    data = {"version": 1, "teams": {"red_1": 2}, "numbers": {"red_1": 1},
            "field": {"length": 22, "width": 14, "penalty_dist": 3.5, "circle_radius": 2,
                      "line_width": .12, "goal_width": 2.6, "goal_depth": .65,
                      "penalty_area_length": 5, "penalty_area_width": 8,
                      "goal_area_length": 2, "goal_area_width": 5},
            "frames": [{"t": 0, "generation": 0, "ball": [0, 0], "score": [0, 0],
                        "players": {"red_1": player}}]}
    compressed = gzip.compress(json.dumps(data).encode())
    archive.write_bytes(compressed)
    run_export(archive, output).check_returncode()
    page = output.read_text(encoding="utf-8")
    assert untrusted not in page
    attrs, packed = embedded(page, "archive")
    assert attrs == ' data-stride="0"'
    exported = json.loads(gzip.decompress(packed))
    assert exported["frames"][0]["players"]["red_1"] == {
        "pose": [5, 0, 3.14], "upright": True, "can_act": True}
    assert archive.read_bytes() == compressed
    assert "Content-Security-Policy" in page and "default-src 'none'" in page
    policy = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', page)[1]
    scripts = re.findall(r'<script>(.*?)</script>', page, flags=re.S)
    assert len(scripts) == 2 and "script-src blob:" in policy and "'unsafe-eval'" not in policy
    for script in scripts:
        digest = hashlib.sha256(script.encode()).digest()
        assert f"'sha256-{base64.b64encode(digest).decode()}'" in policy
    assert '<option value="auto">电视导播</option>' in page
    refs = re.findall(r'(?:src|href)="([^"]+)"', page)
    assert all(ref == "#" or ref.startswith("data:") for ref in refs)
    assert any(ref.startswith("data:image/png;") for ref in refs)
    assert sum(ref.startswith("data:text/css;") for ref in refs) == 3
    _, packed_modules = embedded(page, "modules")
    modules = dict(json.loads(gzip.decompress(packed_modules)))
    imports = {Path(key).name for key in modules}
    assert {"analysis-3d.js", "layer-panel.js", "analysis-telemetry.js", "arena.js",
            "field-layers.js", "three.module.js", "three.core.js"} <= imports
    assert {"analysis-field.js", "client.js", "facts.js", "field-markings.js", "tactical-turf.js"} <= imports
    assert {"model.js", "potential.js", "control.js", "analysis-heat.js"}.isdisjoint(imports)
    assert 'value="opportunity"' not in page
    seen = set()
    for name, parts in modules.items():
        assert len(parts) % 2 == 1
        assert set(parts[1::2]) <= seen
        seen.add(name)
    assert len(packed_modules) < sum(len(part.encode()) for parts in modules.values() for part in parts) / 2
    assert "window.analysisAssets=" in page
    for icon in ("play", "pause"):
        svg = (ROOT / "efc_arena/web/match/vendor/lucide/icons" / f"{icon}.svg").read_bytes()
        assert base64.b64encode(svg).decode() in page


def test_export_only_includes_team_debug_annotations_when_requested(tmp_path):
    archive = tmp_path / "analysis.json.gz"
    output = tmp_path / "replay.html"
    debug = {"team/debug": {"type": "text", "value": '</script><img src="https://invalid.example/private">'}}
    player = {"pose": [0, 1, 2], "upright": True, "can_act": True,
              "vision": [1], "visible": ["red_1"], "observation": {"secret": "sensor"},
              "exposure": {"motion": "private"}, "sees_ball": True, "telemetry": debug,
              "telemetry_sim_time": 0.0, "decision": {"secret": "legacy"},
              "future_private": {"secret": "future"}}
    data = {"version": 1, "teams": {"red_1": 2}, "numbers": {"red_1": 1},
            "field": {"length": 22, "width": 14},
            "analysis_plugin": {"source": "authorized match plugin", "profiles": {"red_1": {"id": "chosen"}}},
            "future_top_level": {"secret": "future"},
            "frames": [{"t": 0, "generation": 0, "score": [1, 2], "players": {"red_1": player},
                        "decision": {"secret": "frame legacy"}, "future_frame": "private"}]}
    compressed = gzip.compress(json.dumps(data).encode())
    archive.write_bytes(compressed)

    def unpack():
        page = output.read_text(encoding="utf-8")
        assert debug["team/debug"]["value"] not in page
        _, packed = embedded(page, "archive")
        return json.loads(gzip.decompress(packed))

    run_export(archive, output).check_returncode()
    public = unpack()
    assert public["frames"][0] == {"t": 0, "generation": 0, "score": [1, 2],
                                   "players": {"red_1": {"pose": [0, 1, 2],
                                                          "upright": True, "can_act": True}}}
    assert "future_top_level" not in public
    assert public["analysis_plugin"] == data["analysis_plugin"]
    assert archive.read_bytes() == compressed
    output.chmod(0o644)
    run_export(archive, output, "--replace-html", "--include-debug-telemetry").check_returncode()
    if sys.platform != "win32":
        assert output.stat().st_mode & 0o777 == 0o600
    assert unpack() == data


def test_export_compacts_motion_without_changing_ticks_or_observations(tmp_path):
    archive = tmp_path / "analysis.json.gz"
    output = tmp_path / "replay.html"
    seats = ["red_1", "blue_1"]
    scene = {"robot_ids": seats, "dt": .02,
             "rigs": {"red_1": "authored-example", "blue_1": "generated-t1"},
             "pose_widths": {"blue_1": 30, "red_1": 38}}
    width = 75
    stride = width * 4
    player = {"pose": [0, 0, 0]}
    randomizer = random.Random(42)
    floats = [randomizer.uniform(-3.1, 3.1) for _ in range(width)]
    frames = []
    for i, n in enumerate([1, 6, 2, 3, 4] * 7):
        motion = b"".join(struct.pack(f"<{width}f", *(v + randomizer.uniform(-.001, .001) for v in floats))
                          for _ in range(n))
        frames.append({"t": i / 10, "generation": 2, "score": [1, 2],
                       "players": dict.fromkeys(seats, player),
                       "motion": base64.b64encode(motion).decode()})
    data = {"version": 1, "field": {"length": 22, "width": 14},
            "teams": {seat: i + 1 for i, seat in enumerate(seats)}, "numbers": dict.fromkeys(seats, 1),
            "scene": scene, "frames": frames}
    rig = base64.b64encode(gzip.compress(b'[{"name":"base","parent":-1}]')).decode()
    image = base64.b64encode((ROOT / "efc_arena/assets/pitch/materials/football.png").read_bytes()).decode()
    recorded = dict(data, rig_assets={"generated-t1": rig, "authored-example": rig, "not-in-scene": "unused"},
                    rig_textures={"/rig-textures/authored-example/head.png": image})
    original = gzip.compress(json.dumps(recorded).encode(), compresslevel=1)
    archive.write_bytes(original)
    run_export(archive, output).check_returncode()
    page = output.read_text(encoding="utf-8")
    attrs, packed = embedded(page, "archive")
    assert attrs == f' data-stride="{stride}"'
    assert len(packed) < len(original)
    encoded = re.search(r'window\.analysisAssets=JSON\.parse\((".*?")\);', page)[1]
    assets = json.loads(json.loads(encoded))
    assert "/rig-textures/authored-example/head.png" in assets["images"]
    assert not assets.get("rig")
    assert assets["rigs"]["generated-t1"] == rig
    assert set(assets["rigs"]) == {"generated-t1", "authored-example"}
    authored = assets["rigs"]["authored-example"]
    assert gzip.decompress(base64.b64decode(authored)).startswith(b"[")
    payload = gzip.decompress(packed)
    length = int.from_bytes(payload[:4], "little")
    decoded = json.loads(payload[4:4 + length])
    positions = payload[4 + length:]
    ticks = sum(frame["motion"] for frame in decoded["frames"]) // stride
    columns = (positions[i:i + ticks] for i in range(0, len(positions), ticks))
    poses = b"".join(bytes(row) for row in zip(*columns, strict=True))
    offset = 0
    for frame in decoded["frames"]:
        end = offset + frame["motion"]
        frame["motion"] = base64.b64encode(poses[offset:end]).decode()
        offset = end
    assert decoded == data
    assert archive.read_bytes() == original
    source = tmp_path / "analysis_without_models.json.gz"
    source.write_bytes(gzip.compress(json.dumps(data).encode()))
    missing = tmp_path / "missing.html"
    result = run_export(source, missing)
    assert result.returncode == 2 and "Missing model for recorded rig 'authored-example'" in result.stderr
    assert not missing.exists()


def test_non_published_match_does_not_bundle_other_robot_assets(monkeypatch):
    from efc_arena.server.replay_export import html

    def not_needed(*_, **__):
        pytest.fail("self-contained replay should not open the installed body library")

    monkeypatch.setattr(html, "published_rigs", not_needed)
    rig = base64.b64encode(gzip.compress(b'[{"name":"base","parent":-1}]')).decode()
    scene = {"rigs": {"blue_1": "generated-t1"}}
    assets = html.scene_assets(scene, {"generated-t1": rig})
    assert assets == {
        "rigs": {"generated-t1": rig},
        "images": {key: assets["images"][key] for key in ("/arena.png", "/football.png")},
    }


def test_embedded_replay_textures_are_self_contained_and_validated(monkeypatch):
    from efc_arena.server.replay_export import html

    monkeypatch.setattr(html, "published_rigs", lambda *_: pytest.fail("no library needed"))
    rig_id = "authored-example"
    url = f"/rig-textures/{rig_id}/visor.png"
    rig = base64.b64encode(gzip.compress(b'[{"name":"base","parent":-1}]')).decode()
    png = base64.b64encode((ROOT / "efc_arena/assets/pitch/materials/football.png").read_bytes()).decode()
    scene = {"rigs": {"blue_1": rig_id}}
    assets = html.scene_assets(scene, {rig_id: rig}, {url: png, "/rig-textures/other/unused.png": "ignored"})
    assert assets["rigs"] == {rig_id: rig}
    assert assets["images"][url] == 'data:image/png;base64,' + png
    assert "/rig-textures/other/unused.png" not in assets["images"]
    with pytest.raises(ValueError, match="Invalid recorded texture"):
        html.scene_assets(scene, {rig_id: rig}, {url: base64.b64encode(b"<script>").decode()})


def test_analysis_project_replaces_snapshot_without_inheriting_parameters_or_profiles(tmp_path):
    archive = tmp_path / "analysis.json.gz"
    output = tmp_path / "replay.html"
    old_plugin = {"source": "old", "parameters": {"pace": 9},
                  "profiles": {"red_1": {"secret": "private profile"}}}
    data = {"version": 1, "teams": {"red_1": 2}, "numbers": {"red_1": 1},
            "field": {"length": 22, "width": 14}, "analysis_plugin": old_plugin,
            "frames": [{"t": 0, "generation": 0, "score": [0, 0],
                        "players": {"red_1": {"pose": [0, 0, 0]}}}]}
    original = gzip.compress(json.dumps(data).encode())
    archive.write_bytes(original)
    project = tmp_path / "project"
    entry = project / ".efc/workshop/new-analysis/asset.json"
    entry.parent.mkdir(parents=True)
    entry.write_text(json.dumps({"kind": "analysis", "id": "new-analysis", "version": "1.0.0",
                                 "name": "New", "license": "MIT", "path": "src"}))
    package = project / "src"
    package.mkdir()
    model = b"export function calculate() {}"
    manifest = {"schema_version": 1, "id": "new-analysis", "version": "1.0.0", "name": "New",
                "model_sha256": hashlib.sha256(model).hexdigest(),
                "layers": [{"id": "view", "label": "View", "explanation": "", "output": "draw"}],
                "parameters": {"pace": {"label": "Pace", "min": 0, "max": 10, "default": 2}}}
    (package / "analysis.json").write_text(json.dumps(manifest))
    (package / "model.js").write_bytes(model)
    run_export(archive, output, "--analysis-project", project).check_returncode()
    _, packed = embedded(output.read_text(), "archive")
    plugin = json.loads(gzip.decompress(packed))["analysis_plugin"]
    assert plugin == {"manifest": manifest, "source": model.decode(), "parameters": {"pace": 2}, "profiles": {}}
    assert archive.read_bytes() == original


def test_export_rejects_empty_match_and_in_place_output(tmp_path):
    archive = tmp_path / "analysis.json.gz"
    archive.write_bytes(gzip.compress(b'{"version":1,"frames":[]}'))
    result = run_export(archive, tmp_path / "index.html")
    assert result.returncode and "non-empty" in result.stderr
    result = run_export(archive, archive)
    assert result.returncode and "separate" in result.stderr
    archive.write_bytes(gzip.compress(b'{"version":1,"frames":[{"players":{}}]}'))
    result = run_export(archive, tmp_path / "index.html")
    assert result.returncode and "roster" in result.stderr
    assert not (tmp_path / "index.html").exists()
