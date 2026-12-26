"""Set ARENA_VIDEO_TEST_REPLAY to exercise video export on a real 3D replay."""

import json
import os
from pathlib import Path
import subprocess

import pytest

from efc_arena.server.replay_export.video import export_video


@pytest.mark.parametrize("start,end,fps", [(1.0, 1.5, 12), (7.0, 7.3, 30)])
def test_renders_a_clip_at_the_requested_fps(tmp_path, start, end, fps):
    replay = os.environ.get("ARENA_VIDEO_TEST_REPLAY")
    if not replay:
        pytest.skip("Set ARENA_VIDEO_TEST_REPLAY to a 3D replay containing match seconds 1–8")

    output = tmp_path / "clip.mp4"
    export_video(Path(replay), output, start=start, end=end, fps=fps)
    probe = subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=codec_name,avg_frame_rate,duration,nb_frames",
        "-of", "json", output,
    ], text=True)
    stream, = json.loads(probe)["streams"]
    assert stream["codec_name"] == "h264"
    assert stream["avg_frame_rate"] == f"{fps}/1"
    assert float(stream["duration"]) == pytest.approx(end - start)
    assert int(stream["nb_frames"]) == round((end - start) * fps)


def test_invalid_clip_does_not_replace_existing_output(tmp_path):
    replay = tmp_path / "replay.html"
    replay.write_text("<html></html>")
    output = tmp_path / "existing.mp4"
    output.write_bytes(b"existing")

    with pytest.raises(ValueError, match="end after start"):
        export_video(replay, output, start=7, end=6)
    assert output.read_bytes() == b"existing"
