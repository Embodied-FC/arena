"""Real offscreen smoke for copied state and generation-safe RGB-D delivery."""

from contextlib import closing
import os
import time

import mujoco
import numpy as np
import pytest

from robocup_core.hardware.rgbd import SharedRgbdRenderer


@pytest.mark.skipif(os.environ.get("T2_TEST_RGBD") != "1", reason="requires an offscreen GL context")
def test_cameras_render_captured_state_and_discard_expired_results():
    model = mujoco.MjModel.from_xml_string("""
        <mujoco>
            <worldbody>
                <camera name="left" pos="-1 0 2" fovy="45"/>
                <camera name="right" pos="1 0 2" fovy="45"/>
                <light pos="0 0 3" dir="0 0 -1" directional="true"/>
                <body pos="-1 0 0">
                    <freejoint/>
                    <geom type="sphere" size=".3" rgba="1 0 0 1"/>
                </body>
            </worldbody>
        </mujoco>
    """)
    data = mujoco.MjData(model)
    left, right = model.camera("left").id, model.camera("right").id
    initial_session = 0, 1

    def wait_for(renderer, camera, capture_clock):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            frame = renderer.take(camera, initial_session, capture_clock)
            if frame is not None:
                return frame
            time.sleep(0.005)
        pytest.fail(f"camera {camera} did not render")

    def assert_sphere(frame, stamp):
        assert frame["stamp_ns"] == stamp
        color = np.frombuffer(frame["rgb"], np.uint8).reshape(60, 80, 3)
        red, green, _ = map(int, color[30, 40])
        assert red > green + 80
        depth = np.frombuffer(frame["depth"], "<f4").reshape(60, 80)
        assert depth[30, 40] == pytest.approx(1.7, abs=0.01)

    with closing(SharedRgbdRenderer(model, (80, 60))) as renderer:
        renderer.submit(left, data, {"stamp_ns": 100}, initial_session, 1)
        data.qpos[0] = 1
        renderer.submit(right, data, {"stamp_ns": 200}, initial_session, 1)
        assert_sphere(wait_for(renderer, left, 1), 100)
        assert_sphere(wait_for(renderer, right, 1), 200)

        renderer.submit(left, data, {"stamp_ns": 300}, initial_session, 2)
        renderer.submit(right, data, {"stamp_ns": 400}, initial_session, 2)
        assert_sphere(wait_for(renderer, right, 2), 400)
        assert renderer.take(left, (1, 1), 2) is None

        renderer.submit(left, data, {"stamp_ns": 500}, initial_session, 3)
        renderer.submit(right, data, {"stamp_ns": 600}, initial_session, 6)
        assert_sphere(wait_for(renderer, right, 6), 600)
        assert renderer.take(left, initial_session, 6) is None
