"""Restore a real Workbench recording and roll forward with a fresh match."""

import json
from dataclasses import replace

import numpy as np
import pytest

pytest.importorskip("mujoco")
pytest.importorskip("torch")

from robocup_core.arena.replay import ReplayError, load_bundle
from workbench import Workbench, WorkbenchConfig
from workbench.playtest_replay import restore_replay_scene


def test_rerun_from_recorded_physics_and_guard_against_mismatched_sources(t2_asset, tmp_path):
    config = WorkbenchConfig(record=tmp_path / "match")
    source = Workbench(t2_asset, config)
    try:
        source.scene.place_ball((0.0, 0.0, 0.12), velocity=(0.6, 0.0, 0.0))
        source.run_for(0.12, realtime=False)
        source.scene.place_ball((source.field_length / 2 + 0.3, 0.0, 0.11))
        assert source.tick().referee_call.kind == "goal"
    finally:
        source.stop()

    recording = load_bundle(config.record)
    goal = recording.events_of("referee")[0]
    frame = recording.frames[-3]
    destination = Workbench(t2_asset, replace(config, record=None))
    try:
        initial_pose = destination.scene.data.qpos.copy()
        with pytest.raises(ReplayError, match="outside the recorded span"):
            restore_replay_scene(destination, config.record, 60)
        np.testing.assert_array_equal(initial_pose, destination.scene.data.qpos)

        metadata = config.record / "scene.json"
        scene = {"robot": t2_asset.key, "pitch": config.pitch, "field": dict(config.field)}
        metadata.write_text(json.dumps({**scene, "pitch": "fifa"}))
        with pytest.raises(ReplayError, match="robot model or pitch"):
            restore_replay_scene(destination, config.record, frame.sim_time)
        metadata.write_text(json.dumps(scene))

        first = restore_replay_scene(destination, config.record, 0)
        assert (first["frameIndex"], first["velocity"]) == (0, "zero")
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
        destination.tick()
        assert destination.scene.sim_time > 0
        assert destination.scene.ball_position()[0] > x
        with pytest.raises(ReplayError, match="before starting physics"):
            restore_replay_scene(destination, config.record, frame.sim_time)
    finally:
        destination.stop()
