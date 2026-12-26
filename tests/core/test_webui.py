"""The match console serves the spectator surfaces and no player menu."""

import gzip
from hashlib import sha256
import json
import urllib.error
import urllib.request

import pytest

from efc_arena.server.console import MatchConsole
from efc_arena.server.match_view import MatchView
from efc_arena.core.robot.assets.appearance import load_appearance
from efc_arena.web.robot_assets import PublishedRig, replay_asset_route


def test_match_console_serves_watch_for_root():
    console = MatchConsole(match_view=MatchView())
    url = console.start()
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            page = response.read().decode()
            assert response.url == url + "watch"
        assert 'id="watch-link"' in page
        assert 'id="referee-link"' in page
        assert 'src="/match.js"' in page
        assert 'id="player-link"' not in page
        for route in ("nope", "api/config", "app.js", "browser/", "menu.js", "obs/gamepad"):
            with pytest.raises(urllib.error.HTTPError) as missing:
                urllib.request.urlopen(url + route, timeout=3)
            assert missing.value.code == 404
    finally:
        console.stop()


def test_published_appearance_only_uses_pinned_local_textures(repo_root, tmp_path):
    directory = tmp_path / "appearance"
    directory.mkdir()
    full, lite, texture = (directory / name for name in ("full.json.gz", "lite.json.gz", "visor.png"))
    parts = [{"name": "base", "parent": -1, "pos": [0, 0, 0], "quat": [1, 0, 0, 0],
              "axis": [0, 0, 1], "material": {"texture": "visor.png"}}]
    full.write_bytes(gzip.compress(json.dumps(parts).encode()))
    lite.write_bytes(full.read_bytes())
    texture.write_bytes((repo_root / "efc_arena/assets/pitch/materials/football.png").read_bytes())
    pins = {path: sha256(path.read_bytes()).hexdigest() for path in (full, lite, texture)}
    manifest = {level: f"appearance/{level}.json.gz" for level in ("full", "lite")}
    manifest.update(textures=["appearance/visor.png"], legacy_id="example")
    rig = PublishedRig(load_appearance(manifest, tmp_path, pins))
    assert list(rig.texture_assets()) == [f"/rig-textures/{rig.rig_id}/visor.png"]
    assert json.loads(gzip.decompress(rig.model("full", alias="example")))[0]["material"]["texture"] == (
        "/rig-textures/example/visor.png")
    assert replay_asset_route(f"/rig-textures/{rig.rig_id}/visor.png") == (rig.rig_id, "visor.png")
    assert replay_asset_route("/rig-textures/example/../secret.png") is None
    assert replay_asset_route("/rig-textures/example/%2E%2E/secret.png") is None

    with pytest.raises(ValueError, match="invalid appearance path"):
        load_appearance(dict(manifest, textures=["../visor.png"]), tmp_path, pins)
    with pytest.raises(ValueError, match="must name a declared PNG"):
        load_appearance(dict(manifest, textures=[]), tmp_path, pins)
    with pytest.raises(ValueError, match="must be a pinned local file"):
        load_appearance(manifest, tmp_path, {full: pins[full], lite: pins[lite]})
    with pytest.raises(ValueError, match="sha256 mismatch"):
        load_appearance(manifest, tmp_path, {**pins, texture: "0" * 64})
    outside = tmp_path / "private.png"
    texture.rename(outside)
    texture.symlink_to(outside)
    with pytest.raises(ValueError, match="symbolic links"):
        load_appearance(manifest, tmp_path, pins)


def test_appearance_validates_browser_geometry_before_publication(tmp_path):
    root = {"name": "base", "parent": -1, "pos": [0, 0, 0], "quat": [1, 0, 0, 0], "axis": [0, 0, 1]}
    mesh = {
        "xyz": [0, 0, 0, 10000, 0, 0, 0, 10000, 0], "normal": [0, 0, 127] * 3,
        "index": [0, 1, 2], "uv": [9800, 0, 10100, 0, 9800, 10000],
        "material": {"rgba": [.2, .3, .4, 1], "team_color": True},
    }
    primitive = {
        "kind": "sphere", "size": [.1, 0, 0], "pos": [.1, 0, 0], "quat": [1, 0, 0, 0],
    }
    manifest = {level: f"{level}.json.gz" for level in ("full", "lite")}
    pins = {}

    def write(level, part):
        data = gzip.compress(json.dumps([part]).encode())
        path = tmp_path / manifest[level]
        path.write_bytes(data)
        pins[path] = sha256(data).hexdigest()

    write("full", root | mesh)
    write("lite", root | {"primitive": primitive})
    assert load_appearance(manifest, tmp_path, pins).parts[0].name == "base"

    for patch, reason in [
        ({"xyz": [0, 0]}, "xyz"),
        ({"xyz": [0, 0, 2**31]}, "xyz"),
        ({"normal": [0, 0, 127]}, "normal"),
        ({"normal": [0, 0, 128] * 3}, "normal"),
        ({"index": [0, 1]}, "index"),
        ({"index": [0, 1, 3]}, "index"),
        ({"index": [0, 1, True]}, "index"),
        ({"uv": [0, 0]}, "uv"),
        ({"uv": [0, 0, 2**31, 0, 0, 0]}, "uv"),
        ({"material": {"rgba": [1, 1, 1, 2]}}, "rgba"),
        ({"material": {"metalness": -1}}, "metalness"),
        ({"alternate_material": {"team_color": "blue"}}, "team_color"),
        ({"material": []}, "material object"),
        ({"roughness": float("nan")}, "non-finite"),
        ({"contact": "ground"}, "contact"),
        ({"role": {}}, "role"),
        ({"geometry": {}}, "link object"),
        ({"primitive": primitive}, "cannot also contain an indexed mesh"),
    ]:
        write("full", root | mesh | patch)
        with pytest.raises(ValueError, match=reason):
            load_appearance(manifest, tmp_path, pins)

    for patch, reason in [
        ({"kind": "square"}, "primitive kind"),
        ({"size": [0, 0, 0]}, "primitive size"),
        ({"pos": [0, 0]}, "appearance pos"),
        ({"quat": [0, 0, 0, 0]}, "primitive rotation"),
    ]:
        write("full", root | {"primitive": primitive | patch})
        with pytest.raises(ValueError, match=reason):
            load_appearance(manifest, tmp_path, pins)
