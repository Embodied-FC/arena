"""Basic replay bundle validation and physical scene reconstruction."""

import json

import numpy as np
import pytest

from efc_arena.core.arena import MatchRecorder, apply_frame, load_bundle, summary


def test_bundle_rejects_missing_manifest(tmp_path):
    with pytest.raises(Exception):
        load_bundle(tmp_path / "nope")


def test_bundle_normalizes_legacy_robot_keys(tmp_path):
    (tmp_path / "manifest.json").write_text(json.dumps({
        "schema_version": 1,
        "nq": 2,
        "chunks": ["chunk_000000.npz"],
        "seats": [{"seat": "atlas", "robot_id": "atlas", "team_id": 2}],
    }), encoding="utf-8")
    np.savez(tmp_path / "chunk_000000.npz", qpos=np.zeros((1, 2)), sim_time=[0.0])
    (tmp_path / "commands.jsonl").write_text(
        '{"seat":"atlas","skill":"hold","seq":1}\n', encoding="utf-8",
    )

    bundle = load_bundle(tmp_path)

    assert bundle.manifest["robots"] == [{"robot_id": "atlas", "team_id": 2}]
    assert "seats" not in bundle.manifest
    assert bundle.commands == ({"robot_id": "atlas", "skill": "hold", "seq": 1},)
    assert summary(bundle)["robots"] == ["atlas"]


def test_recording_real_mujoco_scene_replays_back(fixture_robot_asset, tmp_path):
    pytest.importorskip("mujoco", reason="real scene recording requires mujoco")
    from efc_arena.core.backends.mujoco import MujocoScene
    from efc_arena.core.contracts import WorldPose

    def build() -> MujocoScene:
        scene = MujocoScene()
        scene.add_robot(fixture_robot_asset, robot_id="blue_1", team_id=1, pose=WorldPose(0.0, 0.0, 0.0))
        scene.add_ball(position=(1.0, 0.0, 0.11))
        return scene.build()

    scene = build()
    recorder = MatchRecorder(
        tmp_path / "bundle",
        nq=scene.model.nq,
        robots=[{"robot_id": "blue_1", "team_id": 1, "player_id": 1}],
        decimation=10,
    )
    for _ in range(10):
        scene.step(10)
        recorder.frame(scene.data.qpos, scene.sim_time, ball=scene.ball_position())
    recorder.close()

    bundle = load_bundle(tmp_path / "bundle")
    assert len(bundle.frames) == 10
    replay_scene = build()
    apply_frame(replay_scene, bundle.frames[-1])
    assert np.allclose(replay_scene.data.qpos, bundle.frames[-1].qpos)
    assert replay_scene.ball_position() == pytest.approx(bundle.frames[-1].ball, abs=1e-5)
