"""Coverage for asynchronous chunk ownership, backpressure and finalization."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from efc_arena.core.arena import MatchRecorder, load_bundle


@pytest.mark.parametrize("async_recording", ["0", "1"])
def test_recording_modes_preserve_frames_and_terminal_logs(tmp_path, monkeypatch, async_recording):
    monkeypatch.setenv("ROBOCUP_ASYNC_RECORDING", async_recording)
    recorder = MatchRecorder(tmp_path, nq=2, robots=[], chunk_frames=2)
    qpos = np.zeros(2, dtype=np.float32)
    ball = np.zeros(3, dtype=np.float32)
    for frame in range(5):
        qpos[:] = (frame, -frame)
        ball[:] = (frame, 1, 2)
        assert recorder.frame(qpos, frame * 0.02, ball=ball) == frame
    qpos[:] = -9
    ball[:] = -10
    recorder.event("phase", sim_time=0.08, data={"phase": "finished"})
    recorder.command(robot_id="blue_1", skill="walk", seq=5, sim_time=0.08)
    assert not (tmp_path / "manifest.json").exists()

    assert recorder.close() == recorder.close() == tmp_path
    bundle = load_bundle(tmp_path)
    assert bundle.manifest["frames"] == len(bundle.frames) == 5
    assert bundle.manifest["chunks"] == [f"chunk_{index:06d}.npz" for index in range(3)]
    assert [frame.sim_time for frame in bundle.frames] == pytest.approx(np.arange(5) * 0.02)
    np.testing.assert_array_equal([frame.qpos for frame in bundle.frames], [(f, -f) for f in range(5)])
    np.testing.assert_array_equal([frame.ball for frame in bundle.frames], [(f, 1, 2) for f in range(5)])
    assert bundle.events[-1]["data"] == {"phase": "finished"}
    assert bundle.commands[-1]["seq"] == 5
    with pytest.raises(RuntimeError, match="recorder is closed"):
        recorder.event("phase")


def test_slow_writer_backpressures_and_close_waits_for_tail(tmp_path, monkeypatch):
    started, release_head, tail_started, release_tail = Event(), Event(), Event(), Event()
    caller_ready, close_started = Event(), Event()
    original = np.savez_compressed

    def blocked_save(path, **payload):
        if path.name == "chunk_000000.npz":
            started.set()
            assert release_head.wait(5)
        if path.name == "chunk_000002.npz":
            tail_started.set()
            assert release_tail.wait(5)
        original(path, **payload)

    monkeypatch.setattr(np, "savez_compressed", blocked_save)
    recorder = MatchRecorder(tmp_path, nq=1, robots=[], chunk_frames=2, async_write=True)

    def add_another_chunk():
        recorder.frame([4], 4)
        caller_ready.set()
        return recorder.frame([5], 5)

    def finish():
        close_started.set()
        return recorder.close()

    with ThreadPoolExecutor(max_workers=1) as caller:
        try:
            for f in range(4):
                assert recorder.frame([f], f) == f
            assert started.wait(5)
            third = caller.submit(add_another_chunk)
            assert caller_ready.wait(5)
            with pytest.raises(TimeoutError):
                third.result(timeout=0.05)
            release_head.set()
            assert third.result(timeout=5) == 5
            assert tail_started.wait(5)
            recorder.frame([6], 6)
            closed = caller.submit(finish)
            assert close_started.wait(5)
            with pytest.raises(TimeoutError):
                closed.result(timeout=0.05)
            assert not (tmp_path / "manifest.json").exists()
            release_tail.set()
            assert closed.result(timeout=5) == tmp_path
        finally:
            release_head.set()
            release_tail.set()
    assert [frame.qpos.item() for frame in load_bundle(tmp_path).frames] == list(range(7))


@pytest.mark.parametrize("async_write", [False, True])
def test_recording_write_error_never_publishes_manifest(tmp_path, monkeypatch, async_write):
    stale = tmp_path / "manifest.json"
    stale.write_text("old recording", encoding="utf-8")
    recorder = MatchRecorder(tmp_path, nq=1, robots=[], chunk_frames=3, async_write=async_write)

    def failed_save(*args, **kwargs):
        raise OSError("out of space")

    monkeypatch.setattr(np, "savez_compressed", failed_save)
    assert recorder.frame([1], 1) == 0  # close flushes the partial chunk
    with pytest.raises(OSError, match="out of space"):
        recorder.close()
    with pytest.raises(OSError, match="out of space"):
        recorder.close()
    assert not stale.exists()
    assert recorder._events.closed and recorder._commands.closed


def test_rerecording_without_scene_does_not_inherit_old_pose_layout(tmp_path):
    with MatchRecorder(tmp_path, nq=1, robots=[], scene={"qpos_layout": [{"joint": "old"}]}) as recorder:
        recorder.frame([1], 1)
    assert (tmp_path / "scene.json").is_file()
    with MatchRecorder(tmp_path, nq=1, robots=[]) as recorder:
        recorder.frame([2], 1)
    assert load_bundle(tmp_path).frames[0].qpos.item() == 2
    assert not (tmp_path / "scene.json").exists()


def test_partial_jsonl_failure_never_publishes_manifest(tmp_path, monkeypatch):
    recorder = MatchRecorder(tmp_path, nq=1, robots=[])
    original = recorder._events.write

    def write_truncated(line):
        original(line[:8])
        raise OSError("events disk full")

    monkeypatch.setattr(recorder._events, "write", write_truncated)
    recorder.frame([1], 1)
    with pytest.raises(OSError, match="events disk full"):
        recorder.event("phase")
    with pytest.raises(OSError, match="events disk full"):
        recorder.close()
    assert not (tmp_path / "manifest.json").exists()


def test_match_host_stop_releases_resources_when_recording_fails(tmp_path):
    from efc_arena.server import MatchHost

    app = SimpleNamespace(
        console=Mock(), runner=Mock(), engine=Mock(), official_gc=Mock(),
        config=SimpleNamespace(record=tmp_path),
        match_view=SimpleNamespace(analysis=Mock()),
        _scene_dir=Mock(), game=Mock(),
    )
    app.close_scene = MatchHost.close_scene.__get__(app)
    app.runner.close.side_effect = OSError("out of space")
    game, scene_dir = app.game, app._scene_dir
    with pytest.raises(OSError, match="out of space"):
        MatchHost.stop(app)
    app.console.stop.assert_called_once()
    app.official_gc.close.assert_called_once()
    app.engine.close.assert_called_once()
    game.close.assert_called_once()
    scene_dir.cleanup.assert_called_once()
    app.match_view.analysis.save.assert_not_called()
    assert app._scene_dir is None
    assert app.game is app.console.game is None
