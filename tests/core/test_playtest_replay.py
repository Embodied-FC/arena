"""Restore a real MatchHost recording and roll forward with a fresh match."""

import json
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest

pytest.importorskip("mujoco")

from efc_arena.core.arena.recording import MatchRecorder
from efc_arena.core.arena.replay import ReplayError, load_bundle
from efc_arena.core.robot.assets import discover
from efc_arena.server import MatchHost, MatchConfig
from efc_arena.server.app import CompiledMatch
from efc_arena.server.playtest_replay import restore_replay_scene
from tests.core.match_helpers import bind_ready_hardware
from tests.robot_fixture import install_body


def test_rerun_rejects_same_key_and_nq_with_reordered_compiled_joints(tmp_path):
    config = MatchConfig()
    libraries = tmp_path / "original", tmp_path / "reordered"
    matches = []
    for library, order in zip(libraries, (("lift", "swing"), ("swing", "lift"))):
        key = install_body(library, joint_names=order)
        matches.append(CompiledMatch(discover(tmp_path, assets_dir=library).get(key), config))
    source, destination = matches
    assert source.asset.key == destination.asset.key
    original, reordered = source.scene.model, destination.scene.model
    assert original.nq == reordered.nq
    assert original.jnt_qposadr[original.joint("lift").id] != reordered.jnt_qposadr[reordered.joint("lift").id]

    record_path = tmp_path / "match"
    roster = [
        {field: getattr(robot, field) for field in ("robot_id", "team_id", "player_id")}
        for robot in source.robots
    ]
    qpos = source.scene.data.qpos.copy()
    qpos[original.jnt_qposadr[original.joint("lift").id]] = 0.5
    with MatchRecorder(record_path, nq=original.nq, robots=roster, dt_s=source.dt_s) as recorder:
        recorder.frame(qpos, 0.0, ball=source.scene.ball_position())
    metadata = record_path / "scene.json"
    scene = {
        "robots": {name: plant.asset.key for name, plant in source.scene.plants.items()},
        "pitch": config.pitch, "field": dict(config.field),
        "qpos_layout": source.scene.qpos_layout(),
    }
    metadata.write_text(json.dumps(scene), encoding="utf-8")

    # Restore against real compiled scenes without starting a match or a referee.
    published = []
    app = SimpleNamespace(
        scene=destination.scene, config=config, runner=SimpleNamespace(frame_count=0),
        engine=SimpleNamespace(robots=destination.robots), _publish_match=lambda: published.append(True),
    )
    initial_pose = destination.scene.data.qpos.copy()
    with pytest.raises(ReplayError, match="recorded joint layout"):
        restore_replay_scene(app, record_path, 0.0)
    np.testing.assert_array_equal(destination.scene.data.qpos, initial_pose)
    assert not published

    app.scene = source.scene
    assert restore_replay_scene(app, record_path, 0.0)["frameIndex"] == 0
    np.testing.assert_allclose(source.scene.data.qpos, qpos, atol=1e-7)
    del scene["qpos_layout"]
    metadata.write_text(json.dumps(scene), encoding="utf-8")
    assert restore_replay_scene(app, record_path, 0.0)["frameIndex"] == 0


def test_rerun_from_recorded_physics_and_guard_against_mismatched_sources(fixture_robot_asset, tmp_path):
    config = MatchConfig(
        record=tmp_path / "match", hardware_only=True, external_robots=frozenset({"blue_1", "red_1"}),
    )
    source = MatchHost(fixture_robot_asset, config)
    try:
        bind_ready_hardware(source)
        source.start_hardware_match()
        source.scene.place_ball((0.0, 0.0, 0.12), velocity=(0.6, 0.0, 0.0))
        source.run_for(0.12, realtime=False)
        source.scene.place_ball((source.field_length / 2 + 0.3, 0.0, 0.11))
        assert source.tick().referee_call.kind == "goal"
    finally:
        source.stop()

    recording = load_bundle(config.record)
    metadata = config.record / "scene.json"
    layout = json.loads(metadata.read_text())["qpos_layout"]
    assert layout == source.scene.qpos_layout()
    goal = recording.events_of("referee")[0]
    crossing = recording.events_of("ball_crossing")[0]
    assert crossing["sim_time_s"] == goal["data"]["sim_time_s"] < goal["sim_time_s"]
    assert goal["sim_time_s"] == recording.frames[-1].sim_time
    frame = recording.frames[-3]
    destination = MatchHost(fixture_robot_asset, replace(config, record=None))
    try:
        bind_ready_hardware(destination)
        initial_pose = destination.scene.data.qpos.copy()
        with pytest.raises(ReplayError, match="outside the recorded span"):
            restore_replay_scene(destination, config.record, 60)
        np.testing.assert_array_equal(initial_pose, destination.scene.data.qpos)

        # The same joint addresses and axes can describe a different skeleton.
        model = destination.scene.model
        link = next(i for i in range(model.nbody) if model.body_parentid[i] != 0)
        original_position = model.body_pos[link].copy()
        model.body_pos[link, 2] += 0.1
        assert destination.scene.qpos_layout() == layout
        with pytest.raises(ReplayError, match="recorded body layout"):
            restore_replay_scene(destination, config.record, frame.sim_time)
        np.testing.assert_array_equal(initial_pose, destination.scene.data.qpos)
        model.body_pos[link] = original_position

        changed = json.loads(metadata.read_text())
        joint = next(row for row in changed["qpos_layout"] if "axis" in row)
        joint["axis"] = [-value for value in joint["axis"]]
        metadata.write_text(json.dumps(changed))
        with pytest.raises(ReplayError, match="recorded joint layout"):
            restore_replay_scene(destination, config.record, frame.sim_time)
        np.testing.assert_array_equal(initial_pose, destination.scene.data.qpos)
        scene = {"robot": fixture_robot_asset.key, "pitch": config.pitch, "field": dict(config.field)}
        metadata.write_text(json.dumps({**scene, "pitch": "fifa"}))
        with pytest.raises(ReplayError, match="robot model or pitch"):
            restore_replay_scene(destination, config.record, frame.sim_time)
        metadata.write_text(json.dumps(scene))

        first = restore_replay_scene(destination, config.record, 0)
        assert (first["frameIndex"], first["velocity"]) == (0, "zero")
        bodies = {name: plant.asset.key for name, plant in destination.scene.plants.items()}
        scene = {"robots": bodies, "pitch": config.pitch, "field": dict(config.field)}
        metadata.write_text(json.dumps({**scene, "robots": {**bodies, "red_1": "wrong-body"}}))
        with pytest.raises(ReplayError, match="robot model or pitch"):
            restore_replay_scene(destination, config.record, frame.sim_time)
        metadata.write_text(json.dumps(scene))
        restart = restore_replay_scene(destination, config.record, round(goal["sim_time_s"], 5))
        assert (restart["frameIndex"], restart["velocity"]) == (recording.frames[-1].index, "zero")
        np.testing.assert_array_equal(destination.scene.data.qvel, 0)
        rerun = restore_replay_scene(destination, config.record, round(frame.sim_time, 5))
        assert (rerun["frameIndex"], rerun["velocity"]) == (frame.index, "estimated")
        assert destination.scene.sim_time == destination.engine.clock_s == 0
        assert destination.engine.score == (0, 0)
        np.testing.assert_allclose(destination.scene.data.qpos, frame.qpos, atol=1e-7)
        x, _, _ = destination.scene.ball_position()
        assert destination.scene.ball_velocity()[0] > 0.2
        destination.start_hardware_match()
        np.testing.assert_allclose(destination.scene.data.qpos, frame.qpos, atol=1e-7)
        destination.tick()
        assert destination.scene.sim_time > 0
        assert destination.scene.ball_position()[0] > x
        with pytest.raises(ReplayError, match="before starting physics"):
            restore_replay_scene(destination, config.record, frame.sim_time)
    finally:
        destination.stop()
