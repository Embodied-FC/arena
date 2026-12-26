#!/usr/bin/env python3
"""Compare five virtual hardware robots, with and without their additive RGBD stream."""

import argparse
from collections import Counter
from contextlib import ExitStack, closing, nullcontext
import json
from pathlib import Path
import platform
import socket
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
from xml.etree import ElementTree as ET

import msgpack
import mujoco
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "launcher")]

from efc_arena.core.backends.mujoco import MujocoScene
from efc_arena.core.backends.mujoco.scene import MATCH_PHYSICS_OPTIONS
from efc_arena.core.contracts import WorldPose
from efc_arena.core.hardware.geometric import GeometricObserver
from efc_arena.core.hardware.transport import HEADER
from efc_arena.core.hardware.virtual import VirtualHardware, configure_virtual_hardware
from efc_arena.core.robot.appearance import tinted_robot_xml
from efc_arena.core.field import geometric_pitch_features, build_pitch_only_xml, demo_field_dimensions
from match_roster import LEGACY_BODY_ID, resolve_robot_bodies

STATE_HZ = 100
OBSERVATION_HZ = 15
RGBD_HZ = 0.3
MATCH_RATE_HZ = 50
MATCH_FRAMES = 250  # Cover a complete RGB-D period plus render and transport time.
ROBOTS_PER_TEAM = 5
PITCH_M = (14.0, 9.0)
GOAL_WIDTH_M = 2.6


def receive(peer, records):
    try:
        with peer.makefile("rb") as stream:
            while header := stream.read(HEADER.size):
                if len(header) != HEADER.size:
                    break
                (size,) = HEADER.unpack(header)
                data = stream.read(size)
                if len(data) != size:
                    break
                now = time.monotonic()
                record = msgpack.unpackb(data, raw=False)
                if record["sim_time_ns"] > 0:
                    kind = record["type"]
                    if kind == "camera":
                        pixels = record["width"] * record["height"]
                        if not (len(record["rgb"]) == pixels * 3 and len(record["depth"]) == pixels * 4):
                            kind = "invalid_camera"
                    records.append((kind, now, len(data) + len(header)))
    except OSError:
        pass


def run(scene, field, *, rgbd, stagger):
    mujoco.mj_resetData(scene.model, scene.data)
    scene.reset()
    features = geometric_pitch_features(field, model=scene.model)
    with ExitStack() as stack:
        names = [f"0_{i}" for i in range(ROBOTS_PER_TEAM)]
        startup = time.monotonic()
        renderer = None
        rgbd_capture_batch = nullcontext
        if rgbd:
            from efc_arena.server.rgbd import create_rgbd_renderer

            teams = {name: scene.team_of(name) for name in scene.plants}
            renderer = stack.enter_context(closing(create_rgbd_renderer(scene, field.to_payload(), teams)))
            rgbd_capture_batch = renderer.capture_batch
        robots = [
            stack.enter_context(closing(VirtualHardware(
                scene.plant(name), observer=GeometricObserver(scene, name, **features), rgbd=rgbd,
                state_hz=STATE_HZ, camera_hz=OBSERVATION_HZ,
                sensor_data=scene.forwarded_sensor_data,
                observation_phase_s=index / (len(names) * OBSERVATION_HZ) if stagger else 0,
                rgbd_hz=RGBD_HZ if rgbd else None,
                rgbd_renderer=renderer,
            )))
            for index, name in enumerate(names)
        ]
        recorded = [[] for _ in robots]
        peers = [stack.enter_context(socket.create_connection(robot.address)) for robot in robots]
        readers = [
            Thread(target=receive, args=(peer, records), daemon=True)
            for peer, records in zip(peers, recorded)
        ]
        for thread in readers:
            thread.start()
        connect_deadline = startup + (20 if rgbd else 5)
        while not all(robot.observation_count and (not rgbd or robot.camera_count) for robot in robots):
            tick = time.monotonic()
            with scene.sensor_batch(), rgbd_capture_batch(tick):
                for robot in robots:
                    robot.warmup(clock_s=tick - startup)
            if time.monotonic() >= connect_deadline:
                raise RuntimeError("virtual hardware startup did not deliver all requested streams")
            time.sleep(max(0, 1 / STATE_HZ - (time.monotonic() - tick)))
        for robot in robots:
            robot.finish_warmup()

        started = time.monotonic()
        camera_at_start = [robot.camera_count for robot in robots]
        steps_per_state = round(1 / (STATE_HZ * scene.model.opt.timestep))
        for _ in range(MATCH_FRAMES):
            frame_start = time.monotonic()
            for robot in robots:
                robot.before_step()
            for _ in range(STATE_HZ // MATCH_RATE_HZ):
                scene.step(steps_per_state)
                with scene.sensor_batch(), rgbd_capture_batch():
                    for robot in robots:
                        robot.after_step()
            time.sleep(max(0, 1 / MATCH_RATE_HZ - (time.monotonic() - frame_start)))
        wall_s = time.monotonic() - started
        sim_s = scene.sim_time
        # Drain final partial writes without rendering or stepping further.
        time.sleep(0.05)
        with scene.sensor_batch(), rgbd_capture_batch():
            for robot in robots:
                robot.poll_paused(refresh_on_connect=True)
        time.sleep(0.1)
        summary = []
        for name, robot, before, records in zip(names, robots, camera_at_start, recorded):
            totals = Counter()
            byte_totals = Counter()
            state_at = []
            for kind, when, nbytes in records:
                totals[kind] += 1
                byte_totals[kind] += nbytes
                if kind == "state":
                    state_at.append(when)
            if len(state_at) < 2 or not totals["observation"] or (rgbd and (not totals["camera"] or totals["invalid_camera"])):
                raise RuntimeError(f"{name}: invalid or missing timed samples")
            summary.append({
                "robot_id": name, "delivered": dict(totals), "bytes": dict(byte_totals),
                "prepared_rgbd": robot.camera_count - before,
                "state_gap_p50_p95_max_ms": (
                    np.percentile(np.diff(state_at), [50, 95, 100]) * 1000
                ).round(2).tolist(),
            })
        return {"rgbd": rgbd, "stagger": stagger, "startup_s": round(started - startup, 3), "sim_s": round(sim_s, 3),
                "wall_s": round(wall_s, 3), "robots": summary}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stagger", action="store_true", help="spread observations across each 15 Hz period")
    parser.add_argument("--off-only", action="store_true", help="skip the RGB-D run that needs host Chrome or Chromium")
    parser.add_argument("--body", default=LEGACY_BODY_ID, help="canonical body ID (default: %(default)s)")
    parser.add_argument("--output", type=Path, help="also save the JSON report here")
    args = parser.parse_args()
    try:
        asset = resolve_robot_bodies(ROOT, {"blue_1": args.body})["blue_1"]
    except ValueError as exc:
        parser.error(str(exc))
    field = demo_field_dimensions(*PITCH_M, GOAL_WIDTH_M)
    with TemporaryDirectory() as temp:
        temp = Path(temp)
        pitch = build_pitch_only_xml(field, temp, physics_options=ET.Element("option", MATCH_PHYSICS_OPTIONS))
        scene = MujocoScene(base_xml=pitch, configure_robot_spec=configure_virtual_hardware)
        models = {side: tinted_robot_xml(asset, side + 1, temp) for side in range(2)}
        for side in range(2):
            for player in range(ROBOTS_PER_TEAM):
                scene.add_robot(
                    asset, robot_id=f"{side}_{player}", team_id=side + 1,
                    pose=WorldPose(-2 if side == 0 else 2, player - 2, side * np.pi),
                    model_path=models[side],
                )
        scene.add_ball()
        scene.build()
        settings = {
            "timestep_s": float(scene.model.opt.timestep), "state_hz": STATE_HZ,
            "observation_hz": OBSERVATION_HZ, "rgbd_hz": RGBD_HZ, "wall_target_hz": MATCH_RATE_HZ,
            "match_frames": MATCH_FRAMES,
            "stagger": args.stagger, "robots_per_team": ROBOTS_PER_TEAM,
            "pitch_m": PITCH_M, "goal_width_m": GOAL_WIDTH_M,
            "asset": asset.key, "rgbd_size_px": asset.profile.camera.image_size,
        }
        results = [
            run(scene, field, rgbd=rgbd, stagger=args.stagger)
            for rgbd in ((False,) if args.off_only else (False, True))
        ]
    report = json.dumps({
        "platform": {
            "system": platform.system(), "architecture": platform.machine(),
            "python": platform.python_version(), "mujoco": mujoco.__version__,
            "msgpack": msgpack.__version__,
        },
        "settings": settings,
        "runs": results,
    }, indent=2, allow_nan=False)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report + "\n", encoding="utf-8")
    print(report)


if __name__ == "__main__":
    main()
