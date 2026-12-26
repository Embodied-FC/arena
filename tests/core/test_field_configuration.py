"""Pitch presets drive both the rule dimensions and the generated world."""

import xml.etree.ElementTree as ET

import pytest

from efc_arena.core.field import (
    BEIJING,
    FIFA,
    FIELD_PAINT_GROUP,
    STADIUM,
    build_pitch_only_xml,
    field_for_mode,
    pitch_modes,
)
from efc_arena.core.field import configuration


def test_new_preset_is_discovered_by_filename(tmp_path, monkeypatch):
    monkeypatch.setattr(configuration, "PRESET_DIR", tmp_path)
    assert pitch_modes() == ("none", "compact", "custom")
    (tmp_path / "training-east.yaml").write_text(
        """\
type_name: training_east
length: 18
width: 12
penalty_dist: 3
goal_width: 2.5
circle_radius: 2
penalty_area_length: 4
penalty_area_width: 7
goal_area_length: 2
goal_area_width: 4
line_width: 0.08
""",
        encoding="utf-8",
    )
    (tmp_path / "compact.yaml").write_text("invalid!", encoding="utf-8")
    (tmp_path / "linked.yaml").symlink_to(tmp_path / "training-east.yaml")

    assert pitch_modes() == ("none", "compact", "custom", "training-east")
    field = field_for_mode("training-east", 1, 1, 1)
    assert (field.type_name, field.half_length, field.half_width, field.goal_width) == (
        "training_east", 9, 6, 2.5,
    )
    world = ET.parse(build_pitch_only_xml(field, tmp_path)).find("worldbody")
    assert world.find("geom[@name='ground']").get("size") == "10 7 1"
    spots = world.findall("geom[@type='cylinder']")
    assert {float(spot.get("pos").split()[0]) for spot in spots} == {-6, 0, 6}
    assert field_for_mode("compact", 3, 2.4, 1).length == 3
    for name in ("../training-east", "compact.yaml", "linked"):
        with pytest.raises(ValueError, match="unknown pitch mode"):
            field_for_mode(name, 1, 1, 1)


@pytest.mark.parametrize(("contents", "message"), [
    ("length: 25\nlength: 22\n", "duplicate key 'length'"),
    ("lines_mesh: ../../private.stl\n", "unknown fields: lines_mesh"),
    ("length: [22]\n", "must be a scalar"),
    ("!!python/name:os.getcwd ''\n", "could not determine a constructor"),
    ("length: .nan\n", "length must be a finite number"),
    ("length: true\n", "length must be a finite number"),
    ("penalty_arc_radius: 0.4\n", "penalty arc must intersect"),
])
def test_invalid_preset_has_a_named_error(tmp_path, monkeypatch, contents, message):
    baseline = (configuration.PRESET_DIR / "stadium.yaml").read_text(encoding="utf-8")
    monkeypatch.setattr(configuration, "PRESET_DIR", tmp_path)
    if contents.startswith(("length: .nan", "length: true")):
        contents = baseline.replace("length: 22.0\n", contents, 1)
    elif contents.startswith("penalty_arc_radius"):
        contents = baseline + contents
    (tmp_path / "broken.yaml").write_text(contents, encoding="utf-8")

    with pytest.raises(ValueError, match=rf"invalid pitch preset broken\.yaml: .*{message}"):
        field_for_mode("broken", 1, 1, 1)


@pytest.mark.parametrize(("mode", "field", "goal_width"), [
    ("stadium", STADIUM, 2.6),
    ("beijing2026", BEIJING, 3.0),
    ("fifa", FIFA, 7.32),
])
def test_builtin_presets_generate_flat_paint_and_match_goal_dimensions(tmp_path, mode, field, goal_width):
    assert mode in pitch_modes()
    assert field_for_mode(mode, 1, 1, 1) == field
    assert field.goal_width == goal_width
    xml = build_pitch_only_xml(field, tmp_path)
    root = ET.parse(xml).getroot()
    assert all(not mesh.get("file", "").endswith(".stl") for mesh in root.findall("asset/mesh"))
    paint = root.findall(f"worldbody/geom[@group='{FIELD_PAINT_GROUP}']")
    assert paint
    assert all(mark.get("contype") == mark.get("conaffinity") == "0" for mark in paint)
    assert all(mark.get("type") in {"box", "cylinder"} for mark in paint)
    assert all(float(mark.get("size").split()[-1]) <= .001 for mark in paint)

    mujoco = pytest.importorskip("mujoco")
    model = mujoco.MjModel.from_xml_path(str(xml))
    posts = [
        abs(model.geom_pos[i, 1])
        for i in range(model.ngeom)
        if model.geom_type[i] == mujoco.mjtGeom.mjGEOM_CAPSULE
        and model.geom_contype[i]
        and abs(model.geom_pos[i, 0]) == pytest.approx(field.half_length)
        and model.geom_pos[i, 1] != 0
    ]
    assert posts == pytest.approx([goal_width / 2 + field.goal_post_radius] * 4)


def test_extra_yaml_drives_match_physics_camera_and_referee(tmp_path, monkeypatch, fixture_robot_asset):
    from efc_arena.core.field import geometric_pitch_features
    from efc_arena.server.app import MatchHost, MatchConfig

    baseline = (configuration.PRESET_DIR / "stadium.yaml").read_text(encoding="utf-8")
    (tmp_path / "campus.yaml").write_text(
        baseline.replace("2025_5v5", "campus").replace("length: 22.0", "length: 18.0")
        .replace("width: 14.0", "width: 12.0").replace("goal_width: 2.6", "goal_width: 2.8"),
        encoding="utf-8",
    )
    (tmp_path / "broken.yaml").write_text("length: []", encoding="utf-8")
    monkeypatch.setattr(configuration, "PRESET_DIR", tmp_path)
    config = MatchConfig(
        pitch="campus", hardware_only=True, external_robots=frozenset({"blue_1", "red_1"}),
    )
    app = MatchHost(fixture_robot_asset, config)
    try:
        assert app.view_dimensions is config.dimensions
        assert app.match_view.state["field"]["goal_width"] == app._referee.field.goal_width == 2.8
        assert app.scene.model.geom("ground").size[:2] == pytest.approx([10, 7])
        camera = geometric_pitch_features(app.view_dimensions, model=app.scene.model)
        assert {x for x, *_ in camera["goal_posts"]} == {-9, 9}
        assert camera["paint_geom_ids"]
    finally:
        app.stop()


def test_pitch_assets_use_absolute_paths_when_relative_paths_are_unavailable(tmp_path, monkeypatch):
    from pathlib import Path
    from efc_arena.core.field import geometry

    def cross_drive(*args):
        raise ValueError("paths are on different drives")

    with monkeypatch.context() as patch:
        patch.setattr(geometry.os.path, "relpath", cross_drive)
        xml = build_pitch_only_xml(STADIUM, tmp_path)
    root = ET.parse(xml).getroot()
    assert Path(root.find("compiler").get("texturedir")).is_absolute()
    assert all(Path(mesh.get("file")).is_absolute() for mesh in root.findall("asset/mesh"))
    mujoco = pytest.importorskip("mujoco")
    assert mujoco.MjModel.from_xml_path(str(xml)).ngeom > 0
