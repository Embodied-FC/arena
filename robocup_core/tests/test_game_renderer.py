"""Three.js client contract against the physical scene and referee."""
import gzip
import json
import math
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np
import pytest
from websockets.sync.client import connect

mujoco = pytest.importorskip("mujoco")
pytest.importorskip("torch")

from robocup_core.contracts import WorldPose
from robocup_core.tests.test_pilot_ws import recv_frame, send_frame
from workbench import Workbench, WorkbenchConfig
from workbench.app import SeatSetup


def test_three_first_snapshot_and_scoped_poses(t2_asset):
    seats = (
        SeatSetup("blue_1", 1, WorldPose(-1, 0, math.pi)),
        SeatSetup("red_1", 2, WorldPose(1, 0, 0)),
    )
    app = Workbench(t2_asset, WorkbenchConfig(seats=seats))
    app.enable_player_3d("three")
    url = app.start()
    try:
        with urllib.request.urlopen(url + "api/match/state", timeout=3) as response:
            state = json.load(response)
        assert state["game"]["kind"] == "three" and state["stats"]["highlights"] == []
        assert state["half"] == 1
        assert {seat: robot["can_act"] for seat, robot in state["robots"].items()} == {
            seat.seat: app.engine.can_act(seat.seat) for seat in seats
        }
        with connect(app.console.ws_url, open_timeout=2) as human, connect(app.console.ws_url, open_timeout=2) as agent:
            send_frame(human, type="claim", seat="blue_1", pilot_id="test", kind="human")
            human_token = recv_frame(human, "hello")["token"]
            send_frame(agent, type="claim", seat="red_1", pilot_id="other")
            agent_token = recv_frame(agent, "hello")["token"]
            app.tick()
            with urllib.request.urlopen(url + "api/game/watch", timeout=3) as response:
                watch = json.loads(response.readline())
            assert set(watch["poses"]) == {"blue_1", "red_1"} and watch["ball"]
            assert watch["half"] == 1
            assert watch["can_act"] == {seat.seat: app.engine.can_act(seat.seat) for seat in seats}

            def request(token):
                return urllib.request.Request(url + "api/game/player",
                                              headers={"Authorization": f"Bearer {token}"})

            player = request(human_token)
            with urllib.request.urlopen(player, timeout=3) as response:
                frame = json.loads(response.readline())
                assert list(frame["poses"]) == ["blue_1"] and frame["ball"] is None
                assert "can_act" not in frame and "half" not in frame
                assert len(frame["poses"]["blue_1"]) == 38
                send_frame(human, type="release", id=1)
                assert recv_frame(human, "result")["data"]["released"]
                assert response.readline() == b""
            for req in (url + "api/game/player", request(agent_token), player):
                with pytest.raises(urllib.error.HTTPError) as denied:
                    urllib.request.urlopen(req, timeout=3)
                assert denied.value.code == 403
    finally:
        app.stop()


def test_goal_clip_precedes_reposition_and_new_match_clears_stats(t2_asset):
    app = Workbench(t2_asset, WorkbenchConfig(duration_s=.16))
    app.enable_player_3d("three")
    url = app.start()
    try:
        app.tick()
        for at in (0., .02, .1, .25):
            app.game.contact(("blue_1", at))
        assert app.game.touches["blue_1"] == 2
        app.scene.place_ball((app.field_length / 2 + .2, 0., .11))
        assert app.tick().referee_call.kind == "goal"
        highlight, = app.game.stats()["highlights"]
        assert highlight["score"] == [1, 0]
        with urllib.request.urlopen(url + "api/game/clip/" + highlight["id"], timeout=3) as response:
            frames = json.load(response)["frames"]
        assert frames[0]["score"] == [0, 0] and frames[-1]["score"] == [1, 0]
        assert frames[-1]["ball"][0] > app.field_length / 2
        assert app.game.spectator["ball"][0] == 0
        for _ in range(10):
            app.tick()
        assert app.engine.phase.value == "finished" and app.game.stats()["highlights"]
        assert app._referee_action("new_match", None).accepted
        assert not app.game.clips and not any(app.game.touches.values())
    finally:
        app.stop()


def test_both_t2_mesh_rigs_match_simulated_link_poses(t2_asset):
    app = Workbench(t2_asset, WorkbenchConfig())
    app.enable_player_3d("three")
    try:
        for _ in range(5):
            app.tick()
        data = app.scene.data
        mujoco.mj_forward(app.scene.model, data)
        prefix = app.scene.plant("blue_1").binding.prefix
        q = app.game.spectator["poses"]["blue_1"]
        for lod in ("lite", "full"):
            asset = Path(__file__).resolve().parents[2] / "assets" / "t2" / f"game-{lod}.json.gz"
            links = json.loads(gzip.decompress(asset.read_bytes()))
            assert sorted(link["joint"] for link in links[1:]) == list(range(31))
            poses = []
            for link in links:
                xyz = np.array(link["xyz"], dtype=np.int64).reshape(-1, 3)
                normals = np.array(link["normal"]).reshape(-1, 3)
                assert normals.shape == xyz.shape
                np.testing.assert_allclose(np.linalg.norm(normals, axis=1), 127, atol=1)
                a, b, c = xyz[np.array(link["index"]).reshape(-1, 3)].transpose(1, 0, 2)
                assert np.all(np.any(np.cross(b - a, c - a), axis=1))
                if link["parent"] < 0:
                    pos, rotation = np.array(q[:3]), np.array(q[3:7])
                else:
                    parent_pos, parent_rot = poses[link["parent"]]
                    offset, delta, local = np.empty(3), np.empty(4), np.empty(4)
                    mujoco.mju_rotVecQuat(offset, np.array(link["pos"]), parent_rot)
                    mujoco.mju_axisAngle2Quat(delta, np.array(link["axis"]), q[7 + link["joint"]])
                    mujoco.mju_mulQuat(local, np.array(link["quat"]), delta)
                    pos, rotation = parent_pos + offset, np.empty(4)
                    mujoco.mju_mulQuat(rotation, parent_rot, local)
                rotation /= np.linalg.norm(rotation)
                poses.append((pos, rotation))
                body = data.body(prefix + link["name"])
                np.testing.assert_allclose(pos, body.xpos, atol=1e-5)
                assert abs(rotation @ body.xquat) == pytest.approx(1., abs=1e-7)
    finally:
        app.stop()
