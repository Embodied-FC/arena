"""Validate the mounted Workshop release and its per-seat capability bindings."""

from hashlib import sha256
import json
from math import pi
from pathlib import Path
import sys
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import pytest

from efc_arena.server.analysis_assets import load_analysis_plugin, load_analysis_project

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "launcher"))
from match import MatchRunner, load_config, match_options, validate
from hardware_match import _match_parser


ASSET = "football-analytics"
PROFILE = "kite-arrival"
MODEL = b"function createModel() { return {value: () => 0, reason: () => ''}; }\n"
BODY = "t2/v1p2-games-2026"


def install(library, kind, asset, document, *, model=None, content=None):
    folder = library / asset
    source = folder / "source" / "provider" / asset
    source.mkdir(parents=True)
    if content is None:
        content = json.dumps(document, ensure_ascii=False).encode()
    (source / f"{kind}.json").write_bytes(content)
    (folder / "install.json").write_text(json.dumps({
        "kind": kind, "id": asset, "name": document["name"], "version": document["version"],
        "repository": "local", "revision": "local", "license": "MIT", "path": f"provider/{asset}",
        "sha256": sha256(content).hexdigest(),
    }), encoding="utf-8")
    if model is not None:
        (source / "model.js").write_bytes(model)
    return source


def manifest(default=1.55):
    return {
        "schema_version": 1, "id": ASSET, "version": "1.0.0", "name": "Football Analytics",
        "model_sha256": sha256(MODEL).hexdigest(),
        "layers": [{
            "id": "control", "label": "场控时间差", "unit": "秒", "side": False, "min": -1.33, "max": 1.33,
            "palette": "signed", "explanation": "比较蓝红双方到达时间。",
        }],
        "parameters": {"pace": {"label": "参考跑速", "min": .1, "max": 10, "default": default}},
    }


def arrival(body):
    return {
        "schema_version": 1, "id": PROFILE, "version": "1.0.0", "name": "Kite Walk", "body_id": body,
        "model_sha256": "ab" * 32, "distance_m": [0, 1, 2], "turn_rad": [0, pi],
        "arrival_s": [[0, .5], [1, 1.5], [2, 2.5]],
    }


@pytest.mark.parametrize("version, lineup", [
    (1, {"preset": "t2-5v5"}),
    (2, {"preset": "t2", "roster": {"blue": 1, "red": 1}}),
    (3, {"roster": {"blue_1": BODY}}),
])
def test_analysis_yaml_and_native_argument_share_one_selection(version, lineup):
    config = {
        "version": version, "duration_s": 30, "field": "stadium", "referee_balance": False, **lineup,
        "analysis": {"asset": ASSET, "parameters": {"pace": 1.7}, "profiles": {"blue_1": PROFILE}},
    }
    config = load_config(MatchRunner.export(config))
    args = _match_parser().parse_args(match_options(config))
    assert json.loads(args.analysis) == config["analysis"]
    for selection in (
        None, {"asset": "../plugin"}, {"asset": ASSET + "/1"}, {"asset": ASSET, "path": "source"},
        {"asset": ASSET, "parameters": {"pace": True}},
        {"asset": ASSET, "parameters": {"_pace": .6}},
        {"asset": ASSET, "parameters": {"pace": float("inf")}},
        {"asset": ASSET, "profiles": {"blue_6": PROFILE}},
        {"asset": ASSET, "profiles": {"blue_1": "/tmp/private"}},
    ):
        with pytest.raises(ValueError, match="analysis"):
            validate(config | {"analysis": selection})


def test_mount_only_selected_assets_with_project_precedence(tmp_path, monkeypatch):
    project, shared = tmp_path / "project", tmp_path / "shared"
    monkeypatch.setenv("EFC_PROJECT_ANALYSIS_ASSETS", str(project))
    monkeypatch.setenv("EFC_ANALYSIS_ASSETS", str(shared))
    install(project, "analysis", ASSET, manifest(), model=MODEL)
    install(shared, "analysis", ASSET, manifest(default=2), model=MODEL)
    install(shared, "profile", PROFILE, arrival(BODY))
    plugin = load_analysis_plugin(tmp_path, {"asset": ASSET, "profiles": {"blue_1": PROFILE}},
                                  {"blue_1": BODY})
    assert plugin.asset == ASSET
    assert json.loads(plugin.payload) == {
        "manifest": manifest(), "source": MODEL.decode(), "parameters": {"pace": 1.55},
        "profiles": {"blue_1": arrival(BODY)},
    }
    assert str(tmp_path).encode() not in plugin.payload and b"repository" not in plugin.payload
    monkeypatch.delenv("EFC_PROJECT_ANALYSIS_ASSETS")
    assert json.loads(load_analysis_plugin(tmp_path, {"asset": ASSET}, {}).payload)["parameters"] == {"pace": 2}
    monkeypatch.delenv("EFC_ANALYSIS_ASSETS")
    install(tmp_path / ".efc/assets", "analysis", ASSET, manifest(default=3), model=MODEL)
    assert json.loads(load_analysis_plugin(tmp_path, {"asset": ASSET}, {}).payload)["parameters"] == {"pace": 3}


@pytest.mark.parametrize("fault, error", [
    ("digest", "model.js sha256 mismatch"), ("large", "regular file up to 128 KiB"),
    ("manifest", "analysis.json sha256 mismatch"), ("link", "symbolic links"),
    ("source_link", "symbolic links"), ("traversal", "source-relative"),
    ("duplicate_layer", "duplicate analysis layer"),
])
def test_invalid_installation_cannot_fall_through_or_expose_private_paths(tmp_path, monkeypatch, fault, error):
    project, shared = tmp_path / "project", tmp_path / "shared"
    monkeypatch.setenv("EFC_PROJECT_ANALYSIS_ASSETS", str(project))
    monkeypatch.setenv("EFC_ANALYSIS_ASSETS", str(shared))
    data = manifest()
    if fault == "duplicate_layer":
        data["layers"] *= 2
    source = install(project, "analysis", ASSET, data, model=MODEL)
    valid = install(shared, "analysis", ASSET, manifest(), model=MODEL)
    if fault in ("digest", "large"):
        (source / "model.js").write_bytes(b"x" * (129 * 1024 if fault == "large" else 1))
    if fault == "manifest":
        (source / "analysis.json").write_text("{}", encoding="utf-8")
    if fault == "link":
        (source / "model.js").unlink()
        (source / "model.js").symlink_to(valid / "model.js")
    if fault == "source_link":
        source.rename(source.with_name("moved"))
        source.symlink_to(valid, target_is_directory=True)
    if fault == "traversal":
        receipt = project / ASSET / "install.json"
        receipt.write_text(json.dumps(json.loads(receipt.read_text()) | {"path": "../outside"}))
    with pytest.raises(ValueError, match=error) as failure:
        load_analysis_plugin(tmp_path, {"asset": ASSET}, {})
    assert str(tmp_path) not in str(failure.value)


def test_capability_alignment_and_parameter_ranges(tmp_path, monkeypatch):
    monkeypatch.setenv("EFC_PROJECT_ANALYSIS_ASSETS", str(tmp_path))
    install(tmp_path, "analysis", ASSET, manifest(), model=MODEL)
    install(tmp_path, "profile", PROFILE, arrival(BODY))
    selection = {"asset": ASSET, "profiles": {"blue_1": PROFILE}, "parameters": {"pace": 2.2}}
    data = json.loads(load_analysis_plugin(tmp_path, selection, {"blue_1": BODY}).payload)
    assert data["parameters"] == {"pace": 2.2}
    with pytest.raises(ValueError, match="body_id does not match robot blue_1"):
        load_analysis_plugin(tmp_path, selection, {"blue_1": "t1/v1"})
    with pytest.raises(ValueError, match="outside its range"):
        load_analysis_plugin(tmp_path, selection | {"parameters": {"pace": 25}}, {"blue_1": BODY})
    with pytest.raises(ValueError, match="unknown parameter"):
        load_analysis_plugin(tmp_path, selection | {"parameters": {"speed": 2}}, {"blue_1": BODY})


def test_analysis_package_mounts_opaque_profile_and_input_output_layers(tmp_path, monkeypatch):
    monkeypatch.setenv("EFC_PROJECT_ANALYSIS_ASSETS", str(tmp_path))
    data = manifest()
    data["layers"][0].pop("side")
    data["layers"] += [
        {"id": "seen", "label": "所见线段", "explanation": "", "input": "observation", "output": "draw"},
        {"id": "path", "label": "计划轨迹", "explanation": "", "input": "telemetry", "output": "draw"},
    ]
    profile = arrival(BODY)
    for field in ("distance_m", "turn_rad", "arrival_s"):
        profile.pop(field)
    profile["measurements"] = {"flavors": ["toe", None], "samples": [1.2, -2.3, False]}
    install(tmp_path, "analysis", ASSET, data, model=MODEL)
    install(tmp_path, "profile", PROFILE, profile)
    selection = {"asset": ASSET, "profiles": {"blue_1": PROFILE}}
    package = json.loads(load_analysis_plugin(tmp_path, selection, {"blue_1": BODY}).payload)
    assert package["manifest"] == data
    assert package["profiles"]["blue_1"] == profile


@pytest.mark.parametrize("field,value", [
    ("input", "hardware"), ("output", "html"), ("side", 0), ("id", "constructor"),
    ("palette", None), ("min", -2), ("unit", ""), ("extra", None),
])
def test_invalid_draw_layer_metadata_is_rejected(tmp_path, monkeypatch, field, value):
    monkeypatch.setenv("EFC_PROJECT_ANALYSIS_ASSETS", str(tmp_path))
    data = manifest()
    layer = {"id": "path", "label": "计划轨迹", "explanation": "", "input": "telemetry",
             "output": "draw", "palette": "linear"}
    data["layers"] = [layer | {field: value}]
    install(tmp_path, "analysis", ASSET, data, model=MODEL)
    with pytest.raises(ValueError, match="Invalid or duplicate analysis layer"):
        load_analysis_plugin(tmp_path, {"asset": ASSET}, {})


@pytest.mark.parametrize("data,error", [
    (b'{"value":NaN}', "Invalid analysis JSON"),
    (b'{"value":1e999}', "Invalid analysis JSON"),
    (b'{"value":1,"value":2}', "Invalid analysis JSON"),
    (b'{"object":[{"__proto__":{}}]}', "Invalid analysis JSON"),
    (b'{"object":[{"constructor":{}}]}', "Invalid analysis JSON"),
    (b'{"object":[{"prototype":{}}]}', "Invalid analysis JSON"),
    (b'{"value":"\\ud800"}', "Invalid analysis JSON"),
    (b'[' * 33 + b'null' + b']' * 33, "Invalid analysis JSON"),
    (b'"' + b'x' * (64 * 1024) + b'"', "regular file up to 64 KiB"),
])
def test_opaque_profile_json_remains_bounded_and_safe(tmp_path, monkeypatch, data, error):
    monkeypatch.setenv("EFC_PROJECT_ANALYSIS_ASSETS", str(tmp_path))
    install(tmp_path, "analysis", ASSET, manifest(), model=MODEL)
    profile = arrival(BODY)
    content = json.dumps(profile).encode()[:-1] + b',"payload":' + data + b'}'
    install(tmp_path, "profile", PROFILE, profile, content=content)
    with pytest.raises(ValueError, match=error):
        load_analysis_plugin(tmp_path, {"asset": ASSET, "profiles": {"blue_1": PROFILE}}, {"blue_1": BODY})


def test_analysis_project_preview_reads_author_files_without_installing(tmp_path, monkeypatch):
    monkeypatch.setenv("EFC_PROJECT_ANALYSIS_ASSETS", str(tmp_path / "unused"))
    entry = tmp_path / ".efc" / "workshop" / ASSET / "asset.json"
    entry.parent.mkdir(parents=True)
    listing = {"kind": "analysis", "id": ASSET, "version": "1.0.0", "name": "Example",
               "license": "UNLICENSED", "path": "src/plugin"}
    entry.write_text(json.dumps(listing))
    package = tmp_path / listing["path"]
    package.mkdir(parents=True)
    model = b"throw new Error('The Python host must not execute the model');"
    data = manifest() | {"model_sha256": sha256(model).hexdigest()}
    (package / "analysis.json").write_text(json.dumps(data))
    script = package / "model.js"
    script.write_bytes(model)
    sibling = entry.parent.parent / "another-asset" / "asset.json"
    sibling.parent.mkdir()
    sibling.write_text(json.dumps(listing | {"kind": "profile", "id": "another-asset"}))
    plugin = load_analysis_project(tmp_path)
    assert plugin.asset == ASSET
    assert json.loads(plugin.payload) == {
        "manifest": data, "source": model.decode(), "parameters": {"pace": 1.55}, "profiles": {},
    }
    assert not (tmp_path / ".efc" / "assets").exists()
    sibling.write_text(json.dumps(listing | {"id": "another-asset"}))
    with pytest.raises(ValueError, match="Expected one analysis entry"):
        load_analysis_project(tmp_path)
    sibling.unlink()
    sibling.parent.rmdir()

    script.write_bytes(MODEL)
    with pytest.raises(ValueError, match="model.js sha256 mismatch"):
        load_analysis_project(tmp_path)
    script.unlink()
    (tmp_path / "other.js").write_bytes(model)
    script.symlink_to(tmp_path / "other.js")
    with pytest.raises(ValueError, match="without symbolic links"):
        load_analysis_project(tmp_path)
    entry.write_text(json.dumps(listing | {"path": "../outside"}))
    with pytest.raises(ValueError, match="source-relative"):
        load_analysis_project(tmp_path)


def test_no_analysis_selection_keeps_watch_state_and_route_empty():
    from efc_arena.server.console import MatchConsole
    from efc_arena.server.match_view import MatchView

    match = MatchView()
    console = MatchConsole(match_view=match)
    console.start()
    try:
        watch_token = urlsplit(console.watch_access_url).fragment
        for token in (watch_token, match.token):
            headers = {"Authorization": f"Bearer {token}"}
            with urlopen(Request(console.url + "api/match/state", headers=headers), timeout=4) as response:
                assert "analysis_asset" not in json.load(response)
            with pytest.raises(HTTPError) as unavailable:
                urlopen(Request(console.url + "api/match/analysis-plugin", headers=headers), timeout=4)
            assert unavailable.value.code == 404
    finally:
        console.stop()
