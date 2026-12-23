#!/usr/bin/env python3
"""Compare five virtual hardware seats, with and without their additive RGBD stream."""

import argparse
from collections import Counter
from contextlib import ExitStack, closing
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
sys.path.insert(0, str(ROOT))

from robocup_core.backends.mujoco import MujocoScene
from robocup_core.contracts import WorldPose
from robocup_core.hardware import T2HardwareSeat, configure_t2_hardware
from robocup_core.hardware.geometric import GeometricObserver
from robocup_core.hardware.transport import HEADER
from robots.t2 import hardware_asset
from robots.t2.profile import T2_PROFILE
from workbench.observations import geometric_pitch_features
from workbench.pitch import build_pitch_only_xml, demo_field_dimensions, tinted_robot_xml

STATE_HZ = 100
OBSERVATION_HZ = 15
WORKBENCH_RATE_HZ = 50
WORKBENCH_FRAMES = 60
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
                    records.append((record["type"], now, len(data) + len(header)))
    except OSError:
        pass


def run(scene, field, *, rgbd, stagger):
    mujoco.mj_resetData(scene.model, scene.data)
    scene.reset()
    features = geometric_pitch_features(field, model=scene.model)
    with ExitStack() as stack:
        names = [f"0_{i}" for i in range(ROBOTS_PER_TEAM)]
        seats = [
            stack.enter_context(closing(T2HardwareSeat(
                scene.plant(name), observer=GeometricObserver(scene, name, **features), rgbd=rgbd,
                state_hz=STATE_HZ, camera_hz=OBSERVATION_HZ,
                observation_phase_s=index / (len(names) * OBSERVATION_HZ) if stagger else 0,
            )))
            for index, name in enumerate(names)
        ]
        recorded = [[] for _ in seats]
        peers = [stack.enter_context(socket.create_connection(seat.address)) for seat in seats]
        readers = [
            Thread(target=receive, args=(peer, records), daemon=True)
            for peer, records in zip(peers, recorded)
        ]
        for thread in readers:
            thread.start()
        connect_deadline = time.monotonic() + 5
        elapsed = 0.0
        while not all(seat.observation_count for seat in seats):
            elapsed += 1 / STATE_HZ
            for seat in seats:
                seat.warmup(clock_s=elapsed)
            if time.monotonic() > connect_deadline:
                raise RuntimeError("virtual hardware startup exceeded five seconds")

        started = time.monotonic()
        camera_at_start = [seat.camera_count for seat in seats]
        steps_per_state = round(1 / (STATE_HZ * scene.model.opt.timestep))
        for _ in range(WORKBENCH_FRAMES):
            frame_start = time.monotonic()
            for seat in seats:
                seat.before_step()
            for _ in range(STATE_HZ // WORKBENCH_RATE_HZ):
                scene.step(steps_per_state)
                for seat in seats:
                    seat.after_step()
            time.sleep(max(0, 1 / WORKBENCH_RATE_HZ - (time.monotonic() - frame_start)))
        wall_s = time.monotonic() - started
        sim_s = scene.sim_time
        # Drain final partial writes without rendering or stepping further.
        time.sleep(0.05)
        for seat in seats:
            seat.after_step()
        time.sleep(0.1)
        summary = []
        for name, seat, before, records in zip(names, seats, camera_at_start, recorded):
            totals = Counter()
            byte_totals = Counter()
            state_at = []
            for kind, when, nbytes in records:
                totals[kind] += 1
                byte_totals[kind] += nbytes
                if kind == "state":
                    state_at.append(when)
            if len(state_at) < 2 or not totals["observation"] or (rgbd and not totals["camera"]):
                raise RuntimeError(f"{name}: no usable timed sample for every requested stream")
            summary.append({
                "seat": name, "delivered": dict(totals), "bytes": dict(byte_totals),
                "prepared_rgbd": seat.camera_count - before,
                "state_gap_p50_p95_max_ms": (
                    np.percentile(np.diff(state_at), [50, 95, 100]) * 1000
                ).round(2).tolist(),
            })
        return {"rgbd": rgbd, "stagger": stagger, "sim_s": round(sim_s, 3),
                "wall_s": round(wall_s, 3), "seats": summary}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stagger", action="store_true", help="spread observations across each 15 Hz period")
    parser.add_argument("--off-only", action="store_true", help="skip the test that needs an offscreen GL context")
    parser.add_argument("--output", type=Path, help="also save the JSON report here")
    args = parser.parse_args()
    asset = hardware_asset(ROOT)
    field = demo_field_dimensions(*PITCH_M, GOAL_WIDTH_M)
    with TemporaryDirectory() as temp:
        temp = Path(temp)
        pitch = build_pitch_only_xml(field, temp, physics_options=ET.parse(asset.model_path).find("option"))
        scene = MujocoScene(base_xml=pitch, configure_robot_spec=configure_t2_hardware)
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
            "observation_hz": OBSERVATION_HZ, "wall_target_hz": WORKBENCH_RATE_HZ,
            "workbench_frames": WORKBENCH_FRAMES,
            "stagger": args.stagger, "robots_per_team": ROBOTS_PER_TEAM,
            "pitch_m": PITCH_M, "goal_width_m": GOAL_WIDTH_M,
            "asset": T2_PROFILE.key, "rgbd_size_px": T2_PROFILE.camera.image_size,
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
