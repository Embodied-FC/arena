import base64
import csv
import gzip
import json
import struct

import pytest

from efc_arena.server.replay_export.trajectory import export_trajectory


def test_csv_and_json_export_only_trajectory_and_motion_heights(tmp_path):
    motion = [0.0] * (38 + 7)
    motion[2], motion[40] = 0.75, 0.12
    archive = tmp_path / "analysis.json.gz"
    data = {"version": 1, "scene": {"seats": ["blue_1"]}, "frames": [
        {"t": 1.25, "ball": [1, 2], "players": {"blue_1": {
            "pose": [3, 4, 1.5], "decision": {"secret": "private"},
            "telemetry": "secret"}}, "motion": base64.b64encode(struct.pack("<45f", *motion)).decode()},
        {"t": 2, "ball": [5, 6, 0.3], "players": {"blue_1": {"pose": [7, 8, 0]}}},
    ]}
    with gzip.open(archive, "wt") as f:
        json.dump(data, f)
    out = tmp_path / "trajectory.json"
    export_trajectory(archive, out)
    rows = json.loads(out.read_text())
    assert len(rows) == 4
    assert rows[0]["z_m"] == pytest.approx(0.12)
    assert rows[1]["z_m"] == 0.75 and rows[1]["yaw_rad"] == 1.5
    assert rows[2]["z_m"] == 0.3 and rows[3]["z_m"] is None
    assert "secret" not in out.read_text()
    csv_path = tmp_path / "trajectory.csv"
    export_trajectory(archive, csv_path)
    with csv_path.open(newline="") as f:
        csv_rows = list(csv.DictReader(f))
    assert len(csv_rows) == 4 and csv_rows[3]["z_m"] == ""
    assert set(csv_rows[0]) == set(rows[0])


def test_invalid_motion_does_not_create_output(tmp_path):
    archive = tmp_path / "analysis.json.gz"
    with gzip.open(archive, "wt") as f:
        json.dump({"version": 1, "scene": {"seats": []}, "frames": [
            {"t": 0, "ball": [0, 0], "players": {}, "motion": "bad!"}]}, f)
    output = tmp_path / "out.json"
    with pytest.raises(ValueError, match="motion"):
        export_trajectory(archive, output)
    assert not output.exists()


def test_trajectory_reads_mixed_rig_heights_from_the_final_sample(tmp_path):
    seats = ["red_1", "blue_1"]
    widths = {"blue_1": 9, "red_1": 7}
    motion = [0.0] * (sum(widths.values()) + 7)
    motion[2], motion[7 + 2], motion[7 + 9 + 2] = 0.5, 0.75, 0.25
    packed = struct.pack(f"<{len(motion) * 2}f", *([0.0] * len(motion)), *motion)
    archive = tmp_path / "analysis.json.gz"
    with gzip.open(archive, "wt") as stream:
        json.dump({
            "version": 1, "scene": {"seats": seats, "pose_widths": widths},
            "frames": [{"t": 0.1, "ball": [1, 2], "motion": base64.b64encode(packed).decode(),
                        "players": {seat: {"pose": [0, 0, 0]} for seat in widths}}],
        }, stream)

    output = tmp_path / "trajectory.json"
    export_trajectory(archive, output)
    assert {row["entity"]: row["z_m"] for row in json.loads(output.read_text())} == {
        "red_1": 0.5, "blue_1": 0.75, "ball": 0.25,
    }
