"""Export sampled world trajectories from an Arena analysis.json.gz replay.

CSV and JSON contain the same rows: time in seconds, world coordinates in
metres, and player yaw in radians. Missing heights and ball yaw are null/empty.
The optional packed motion supplies heights at the frame's final motion sample.
No decisions, observations, or debug telemetry are exported.
"""
from __future__ import annotations

import base64
import csv
import gzip
import json
import math
import struct
from pathlib import Path

FIELDS = ("time_s", "entity", "x_m", "y_m", "z_m", "yaw_rad")


def _number(value, context):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"Invalid {context}")
    return value


def _heights(frame, scene):
    motion = frame.get("motion")
    if not motion:
        return {}
    seats = scene.get("robot_ids", scene.get("seats"))
    if not isinstance(seats, list) or not all(isinstance(s, str) for s in seats) or len(set(seats)) != len(seats):
        raise ValueError("Packed motion requires an ordered scene.robot_ids list")
    widths = scene.get("pose_widths") if "pose_widths" in scene else dict.fromkeys(seats, 38)
    if not isinstance(widths, dict) or any(type(widths.get(seat)) is not int or widths[seat] < 7 for seat in seats):
        raise ValueError("Invalid packed motion pose widths")
    offsets = {}
    ball_offset = 0
    for seat in seats:
        offsets[seat] = ball_offset
        ball_offset += widths[seat]
    stride = ball_offset + 7
    try:
        raw = base64.b64decode(motion, validate=True)
        if not raw or len(raw) % (stride * 4):
            raise ValueError("Incomplete packed motion")
        sample = struct.unpack_from(f"<{stride}f", raw, len(raw) - stride * 4)
    except (TypeError, ValueError, struct.error) as exc:
        raise ValueError("Invalid packed motion") from exc
    heights = {seat: _number(sample[offset + 2], "player height") for seat, offset in offsets.items()}
    heights["ball"] = _number(sample[ball_offset + 2], "ball height")
    return heights


def export_trajectory(archive: Path, output: Path) -> None:
    archive, output = Path(archive), Path(output)
    if archive.resolve() == output.resolve():
        raise ValueError("Output must be separate from the source archive")
    if output.suffix.lower() not in (".csv", ".json"):
        raise ValueError("Output must have a .csv or .json suffix")
    with gzip.open(archive, "rt", encoding="utf-8") as stream:
        data = json.load(stream)
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("frames"), list):
        raise ValueError("Expected a version 1 analysis replay")
    scene = data.get("scene") or {}
    if not isinstance(scene, dict):
        raise ValueError("Invalid replay scene")
    rows = []
    for index, frame in enumerate(data["frames"]):
        if not isinstance(frame, dict) or not isinstance(frame.get("players"), dict):
            raise ValueError(f"Invalid frame {index}")
        t = _number(frame.get("t"), f"time in frame {index}")
        heights = _heights(frame, scene)
        ball = frame.get("ball")
        if not isinstance(ball, (list, tuple)) or len(ball) not in (2, 3):
            raise ValueError(f"Invalid ball in frame {index}")
        rows.append(dict(time_s=t, entity="ball", x_m=_number(ball[0], "ball x"),
                         y_m=_number(ball[1], "ball y"),
                         z_m=_number(ball[2], "ball z") if len(ball) == 3 else heights.get("ball"), yaw_rad=None))
        for seat, player in frame["players"].items():
            if not isinstance(seat, str) or not isinstance(player, dict):
                raise ValueError(f"Invalid player in frame {index}")
            pose = player.get("pose")
            if not isinstance(pose, (list, tuple)) or len(pose) != 3:
                raise ValueError(f"Invalid pose for {seat} in frame {index}")
            rows.append(dict(time_s=t, entity=seat, x_m=_number(pose[0], "player x"),
                             y_m=_number(pose[1], "player y"), z_m=heights.get(seat),
                             yaw_rad=_number(pose[2], "player yaw")))
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8", newline="") as stream:
        if output.suffix.lower() == ".csv":
            writer = csv.DictWriter(stream, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(rows)
        else:
            json.dump(rows, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            stream.write("\n")
