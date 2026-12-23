"""Offline playback uses the same template and modules as the referee console."""

import base64
import gzip
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def run_export(archive, output):
    return subprocess.run(
        [sys.executable, ROOT / "scripts/export_ai_replay.py", archive, "--output", output],
        cwd=archive.parent, capture_output=True, text=True,
    )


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
    encoded = re.search(r'window\.analysisArchive = "([^"]+)";', page).group(1)
    assert base64.b64decode(encoded) == compressed == archive.read_bytes()
    assert "Content-Security-Policy" in page and "default-src 'none'" in page
    assert '<option value="auto">电视导播</option>' in page
    refs = re.findall(r'(?:src|href)="([^"]+)"', page)
    assert all(ref == "#" or ref.startswith("data:") for ref in refs)
    assert any(ref.startswith("data:image/png;") for ref in refs)
    assert sum(ref.startswith("data:text/css;") for ref in refs) == 2
    module, = [ref for ref in refs if ref.startswith("data:text/javascript;")]
    source = base64.b64decode(module.split(",", 1)[1]).decode()
    assert 'from "analysis-field.js"' in source
    assert 'import("analysis-3d.js")' in source
    imports = json.loads(re.search(r'<script type="importmap">(.*?)</script>', page).group(1))["imports"]
    assert {"analysis-3d.js", "analysis-heat.js", "arena.js", "three.module.js", "three.core.js"} <= imports.keys()
    assert {"analysis-field.js", "control.js", "model.js", "tactical-turf.js"} <= imports.keys()
    assert 'from "analysis-heat.js"' in source
    assert 'id="heat-mode"' in page and 'value="opportunity"' in page
    for url in imports.values():
        module_text = base64.b64decode(url.split(",", 1)[1]).decode()
        for dep in re.findall(r"""from ["']([^"']+\.js)["']""", module_text):
            assert dep in imports
    assert "window.analysisAssets=" in page
    for icon in ("play", "pause"):
        svg = (ROOT / "workbench/match/vendor/lucide/icons" / f"{icon}.svg").read_bytes()
        assert base64.b64encode(svg).decode() in page


def test_touch_study_cannot_be_attached_to_the_wrong_archive(tmp_path):
    archive = tmp_path / "analysis.json.gz"
    archive.write_bytes(gzip.compress(b"{}"))
    study = tmp_path / "study.json"
    study.write_text('{"archive_sha256":"another-match"}')
    result = subprocess.run([sys.executable, ROOT / "scripts/export_ai_replay.py", archive,
                             "--output", tmp_path / "index.html", "--touch-study", study],
                            capture_output=True, text=True)
    assert result.returncode and "different replay" in result.stderr
    assert not (tmp_path / "index.html").exists()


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
