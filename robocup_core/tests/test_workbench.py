"""Workbench composition tests (the outer layer, not the kernel)."""

from __future__ import annotations

import json
import os
import struct
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

import pytest
from websockets.sync.client import connect

os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

pytest.importorskip("mujoco", reason="workbench builds a MuJoCo scene")
pytest.importorskip("torch", reason="seats run released policies")

from robocup_core.contracts import WorldPose
from robocup_core.tests.test_pilot_ws import recv_frame, send_command, send_frame
from workbench import Workbench, WorkbenchConfig
from workbench.app import SeatSetup, seats_for_match


class FakeRenderer:
    def __init__(self, scene) -> None:
        self.scene = scene
        self.published = 0
        self.closed = False

    def publish(self, data) -> None:
        self.published += 1

    def close(self) -> None:
        self.closed = True


def test_workbench_builds_and_runs_a_match(t2_asset):
    workbench = Workbench(t2_asset, WorkbenchConfig(record=None))
    url = workbench.start()
    try:
        assert url.startswith("http://127.0.0.1:")
        assert workbench.engine.phase.value == "play"
        for _ in range(3):
            report = workbench.tick()
        assert report.phase.value == "play"
        assert workbench.runner.frame_count == 3
        assert workbench.scene.sim_time == pytest.approx(3 * workbench.config.dt_s)
        assert workbench.engine.clock_s == pytest.approx(workbench.scene.sim_time)
        assert workbench.console.url == url
        assert set(workbench.gateways) == {"blue_1", "red_1"}
        assert workbench.runner.capture is not None if hasattr(workbench.runner, "capture") else True
    finally:
        workbench.stop()


def test_renderer_hook_receives_state_and_closes(t2_asset):
    workbench = Workbench(t2_asset, WorkbenchConfig(record=None))
    renderer = workbench.attach_renderer(FakeRenderer)
    workbench.start()
    try:
        for _ in range(2):
            workbench.tick()
        assert renderer.published == 2
        assert renderer.scene is workbench.scene
    finally:
        workbench.stop()
    assert renderer.closed is True
    assert workbench.renderer is None


def test_spectator_streams_global_truth_separately(t2_asset):
    workbench = Workbench(t2_asset, WorkbenchConfig(record=None))
    pilot_url = workbench.start()
    spectator_url = workbench.start_spectator()
    try:
        assert spectator_url != pilot_url
        workbench.tick()
        with urllib.request.urlopen(spectator_url + "api/spectator/state", timeout=5.0) as response:
            state = json.loads(response.read().decode("utf-8"))
        assert state["schema_version"] == 1
        assert state["phase"] == "play"
        assert state["score"] == [0, 0]
        assert state["ball"] is not None and len(state["ball"]) == 3
        assert set(state["robots"]) == {"blue_1", "red_1"}
        assert {"x", "y", "yaw", "upright_cos"} <= set(state["robots"]["blue_1"])
        with urllib.request.urlopen(pilot_url + "api/match/state", timeout=5.0) as response:
            assert json.load(response)["filament_url"] is None
        with pytest.raises(urllib.error.HTTPError) as unavailable:
            urllib.request.urlopen(pilot_url + "render/spectator/", timeout=5.0)
        assert unavailable.value.code == 404

        # The pilot endpoint must not serve the spectator route.
        request = urllib.request.Request(pilot_url + "api/spectator/state")
        try:
            urllib.request.urlopen(request, timeout=5.0)
            raise AssertionError("pilot endpoint served a spectator route")
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
    finally:
        workbench.stop()
    assert workbench.spectator is None


def test_filament_spectator_is_read_only_and_uses_a_separate_stream(t2_asset):
    from urllib.parse import urlsplit

    pytest.importorskip("mujoco.studio")
    pytest.importorskip("mujoco_studio_wasm")
    # "spectator" is also a valid custom player seat name.
    seats = (SeatSetup("spectator", 1, WorldPose(-0.9, 0.0, 0.0)),)
    app = Workbench(t2_asset, WorkbenchConfig(seats=seats))
    try:
        app.enable_player_3d()
        url = app.start()
        app.tick()
        assert app._player_renderer.ports["spectator"] != app._player_renderer.spectator_port
        with urllib.request.urlopen(url + "api/match/state", timeout=5) as response:
            payload = json.load(response)
            assert payload["camera_distance"] == app._player_renderer.distance
            mount = payload["filament_url"]
        assert mount == "/render/spectator/"
        with urllib.request.urlopen(url.rstrip("/") + mount, timeout=5) as response:
            assert response.headers["Cross-Origin-Embedder-Policy"] == "require-corp"
            assert b"studio-frame" in response.read()
        with pytest.raises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(url + "render/player/no-token/", timeout=5)
        assert denied.value.code == 403
        with pytest.raises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(url.rstrip("/") + mount + "drop", timeout=5)
        assert denied.value.code == 404

        # Read one actual geometry packet from the unclaimed match.
        authority = urlsplit(url).netloc
        with connect(f"ws://{authority}{mount}state?sid=regression", origin=f"http://{authority}") as ws:
            packet = ws.recv(timeout=3)
            if isinstance(packet, str):
                packet = ws.recv(timeout=3)
            magic, version, count, _ = struct.unpack_from("<4sHHI", packet)
            assert (magic, version) == (b"MJWS", 1)
            pos = 12
            hud = None
            for _ in range(count):
                tag, size = struct.unpack_from("<4sI", packet, pos)
                pos += 8
                if tag == b"HUD1":
                    hud = json.loads(packet[pos:pos + size])
                    break
                pos += size
        assert hud is not None and hud["ball"] is not None
        assert set(hud["robots"]) == {"spectator"}
        assert app.gateways["spectator"].active_pilot is None
    finally:
        app.stop()


def test_seats_for_match_builds_a_symmetric_roster():
    seats = seats_for_match(5, ai="red")
    assert len(seats) == 10
    assert len({seat.seat for seat in seats}) == 10
    blue = [seat for seat in seats if seat.team_id == 1]
    red = [seat for seat in seats if seat.team_id == 2]
    assert len(blue) == len(red) == 5
    assert all(seat.pose.x < 0 for seat in blue)
    assert all(seat.pose.x > 0 for seat in red)
    assert all(seat.auto == "chase" for seat in red)
    assert all(seat.auto == "none" for seat in blue)


def test_workbench_supports_multiple_seats_and_autopilots(t2_asset):
    seats = seats_for_match(2, ai="red")
    workbench = Workbench(t2_asset, WorkbenchConfig(seats=seats, record=None))
    url = workbench.start()
    spectator_url = workbench.start_spectator()
    try:
        for _ in range(2):
            workbench.tick()
        assert len(workbench.seats) == 4
        with urllib.request.urlopen(spectator_url + "api/spectator/state", timeout=5.0) as response:
            state = json.loads(response.read().decode("utf-8"))
        assert set(state["robots"]) == {"blue_1", "blue_2", "red_1", "red_2"}

        red = workbench.gateways["red_1"]
        assert red.active_pilot is not None
        assert red.active_pilot.pilot_id == "scripted:red_1"
        assert red.active_skill == "chase"
        assert workbench.gateways["blue_1"].active_pilot is None
        assert url.startswith("http://127.0.0.1:")
    finally:
        workbench.stop()


def test_kicks_off_on_first_external_claim_and_yields_autopilot_seat(t2_asset):
    seats = seats_for_match(1, ai="red")
    workbench = Workbench(t2_asset, WorkbenchConfig(seats=seats, wait_for_pilot=True))
    workbench.start()
    try:
        workbench.tick()
        assert workbench.engine.phase.value == "initial"
        assert workbench.engine.clock_s == 0
        red = workbench.match_view.snapshot[1]["red_1"]
        assert red["pilot"]["source"] == "autopilot"
        assert workbench.console.config()["seats"][1]["autopilot"]
        assert red["frame"].requested is None
        with connect(workbench.console.ws_url, open_timeout=2) as socket:
            send_frame(socket, type="claim", seat="red_1", pilot_id="human:sub", kind="human", force=True)
            recv_frame(socket, "hello")
            workbench.tick()
            assert not workbench.console.config()["seats"][1]["autopilot"]
            assert workbench.engine.phase.value == "play"
            assert workbench.gateways["red_1"].active_pilot.pilot_id == "human:sub"
            send_frame(socket, type="release", id=1)
            assert recv_frame(socket, "result")["data"]["released"]
            workbench.tick()
            assert workbench.gateways["red_1"].active_pilot.pilot_id == "scripted:red_1"
    finally:
        workbench.stop()


def test_t2_appearance_preserves_physics(t2_asset, tmp_path):
    import mujoco
    import numpy as np
    from workbench.pitch import tinted_robot_xml

    original = mujoco.MjModel.from_xml_path(str(t2_asset.model_path))
    dressed = mujoco.MjModel.from_xml_path(str(tinted_robot_xml(t2_asset, 1, tmp_path)))
    for attr in ("body_mass", "body_inertia", "jnt_range", "dof_damping", "geom_contype", "geom_conaffinity"):
        np.testing.assert_array_equal(getattr(original, attr), getattr(dressed, attr))
    colliding = (original.geom_contype | original.geom_conaffinity) != 0
    for attr in ("geom_pos", "geom_quat", "geom_size", "geom_friction"):
        np.testing.assert_array_equal(getattr(original, attr)[colliding], getattr(dressed, attr)[colliding])


def test_workbench_pitch_reuses_the_football_assets(t2_asset):
    import mujoco

    workbench = Workbench(t2_asset, WorkbenchConfig(record=None, pitch="stadium"))
    try:
        # The dressed pitch adds goals/stands/turf on top of the robot bodies.
        model = workbench.scene.model
        assert model.ngeom > 100
        assert model.mat("r1_kit").rgba[2] > model.mat("r2_kit").rgba[2]
        roles = mujoco.mjtTextureRole
        for part, finish in (("trunk", "torso"), ("head_pitch_link", "head")):
            mesh = model.mesh("r1_" + part).id
            assert model.mesh_texcoordadr[mesh] >= 0
            visuals = model.geom_dataid == mesh
            assert not model.geom_contype[visuals].any()
            assert not model.geom_conaffinity[visuals].any()
            assert set(model.geom_matid[visuals]) == {model.mat(f"r{i}_{finish}").id for i in (1, 2)}
            for role in (roles.mjTEXROLE_RGB, roles.mjTEXROLE_ORM):
                tex = model.mat_texid[model.mat(f"r1_{finish}").id, role]
                assert tex >= 0
                assert model.mat_texid[model.mat(f"r2_{finish}").id, role] == tex
        terrace = model.geom_matid == model.mat("seating").id
        assert terrace.any() and not model.geom_contype[terrace].any() and not model.geom_conaffinity[terrace].any()
        goal_height = workbench._referee.field.goal_height
        assert goal_height == pytest.approx(1.6)
        enamel_id = model.mat("enamel").id
        front_bars = [
            i for i in range(model.ngeom)
            if model.geom_matid[i] == enamel_id
            and abs(model.geom_pos[i, 0]) == pytest.approx(workbench.field_length / 2)
            and model.geom_pos[i, 1] == pytest.approx(0.0)
        ]
        assert len(front_bars) == 2
        for i in front_bars:
            assert model.geom_pos[i, 2] - model.geom_size[i, 0] == pytest.approx(goal_height)
        workbench.start()
        workbench.tick()
        assert workbench.engine.phase.value == "play"
        cache = Path(workbench._scene_dir.name)
        assert (cache / "pitch_only.xml").is_file()
    finally:
        workbench.stop()
    assert not cache.exists()


@pytest.mark.parametrize("pitch", ["none", "compact"])
def test_match_has_one_ball_and_ground_with_bundled_robot_scene(t1_asset, pitch):
    app = Workbench(t1_asset, WorkbenchConfig(pitch=pitch))
    try:
        app.tick()
        model = app.scene.model
        names = [model.body(i).name for i in range(model.nbody)]
        assert [name for name in names if name.endswith("ball")] == ["ball"]
        assert sum(
            model.geom_type[i] == 0 and model.geom_contype[i] != 0 for i in range(model.ngeom)
        ) == 1
    finally:
        app.stop()


def test_two_workbenches_can_start_together_with_custom_seats(t2_asset):
    def start(pitch):
        config = WorkbenchConfig(
            pitch=pitch, seats=(SeatSetup("keeper", 1, WorldPose(-0.9, 0.0, 0.0)),)
        )
        app = Workbench(t2_asset, config)
        app.start()
        return app

    with ThreadPoolExecutor(max_workers=2) as pool:
        apps = list(pool.map(start, ("compact", "stadium")))
    try:
        paths = [Path(app._scene_dir.name) / "pitch_only.xml" for app in apps]
        assert paths[0] != paths[1]
        assert paths[0].read_bytes() != paths[1].read_bytes()
        assert apps[0].console.url != apps[1].console.url
        for app in apps:
            app.tick()
            assert app.engine.phase.value == "play"
            assert app.player_numbers["keeper"] == 1
        apps[0].stop()
        assert not paths[0].exists() and paths[1].is_file()
    finally:
        for app in apps:
            app.stop()


@pytest.mark.parametrize("pitch, expected_x, expected_y", [("compact", 1.14, 0.54), ("stadium", 9, 2.5)])
def test_goal_kick_repositions_ball_and_only_defender_can_act(t2_asset, pitch, expected_x, expected_y):
    app = Workbench(t2_asset, WorkbenchConfig(pitch=pitch))

    try:
        with ExitStack() as connections:
            app.start()
            app.tick()
            sockets = []
            for seat in ("blue_1", "red_1"):
                socket = connections.enter_context(connect(app.console.ws_url, open_timeout=2))
                sockets.append(socket)
                send_frame(socket, type="claim", seat=seat, pilot_id=f"human:{seat}", kind="human")
                initial = recv_frame(socket, "hello")["observation"]
                assert initial["match"]["can_act"]

            app.scene.place_ball((app.field_length / 2 + 0.2, -app.field_width / 2 + 0.05, 0.11))
            call = app.tick().referee_call
            assert call.restart == "goal_kick"
            assert app.scene.ball_position() == pytest.approx((expected_x, -expected_y, 0.11))
            assert not app.engine.public_state("blue_1").can_act
            assert app.engine.public_state("red_1").can_act
            # Run the real timeout branch without simulating ten seconds of play.
            app._restart_release_at = app.scene.sim_time
            app.tick()  # samples the goal kick before the engine clears it
            for index, socket in enumerate(sockets):
                awarded = recv_frame(
                    socket, "observation", matches=lambda frame: frame["data"]["match"]["set_play"] == "goal_kick",
                )["data"]["match"]
                assert awarded["phase"] == "play"
                assert awarded["set_play_team"] == 1
                assert awarded["can_act"] == (index == 1)

            app.tick()  # samples the return to open play
            for socket in sockets:
                cleared = recv_frame(
                    socket, "observation", matches=lambda frame: frame["data"]["match"]["set_play"] == "none",
                )["data"]["match"]
                assert cleared["set_play_team"] is None
                assert cleared["can_act"]
    finally:
        app.stop()


def test_referee_auth_acknowledges_freeze_and_manual_restart(t2_asset):
    app = Workbench(t2_asset, WorkbenchConfig(wait_for_pilot=True))
    url = app.start()

    def post(action, token, seat=None, generation=None):
        req = urllib.request.Request(
            url + "api/referee/action",
            data=json.dumps({"action": action, "seat": seat, "generation": generation}).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(req, timeout=4) as response:
            return json.load(response)["state"]

    def apply(pool, action, seat=None, *, generation=None):
        future = pool.submit(post, action, app.match_view.token, seat, generation)
        deadline = time.monotonic() + 4.0
        while not future.done() and time.monotonic() < deadline:
            app.tick()
            time.sleep(0.01)
        return future.result(timeout=1)

    try:
        with pytest.raises(urllib.error.HTTPError) as blocked:
            post("pause", "not-a-referee")
        assert blocked.value.code == 403
        app.tick()
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert app.match_view.state["phase"] == "initial"
            started = apply(pool, "start")
            assert started["phase"] == "play" and started["generation"] == 1
            with pytest.raises(urllib.error.HTTPError) as invalid:
                apply(pool, "penalize", "unknown")
            assert invalid.value.code == 409
            penalized = apply(pool, "penalize", "blue_1")
            assert penalized["penalties"] == {"blue_1": "manual"}
            assert not penalized["inspection"]["blue_1"]["frame"]["observation"]["match"]["can_act"]
            assert penalized["inspection"]["red_1"]["can_act"]
            assert penalized["events"][-1]["seat"] == "blue_1"
            assert apply(pool, "unpenalize", "blue_1")["penalties"] == {}
            app.engine.score = (0, 1)
            paused = apply(pool, "pause")
            qpos = app.scene.data.qpos.copy()
            frame = app.runner.frame_count
            app.tick()
            assert paused["paused"]
            assert (app.scene.data.qpos == qpos).all()
            assert app.runner.frame_count == frame
            restarted = apply(pool, "restart")
            assert restarted["phase"] == "set" and restarted["paused"]
            assert restarted["clock_s"] == paused["clock_s"]
            assert restarted["score"] == [0, 1]
            assert restarted["ball"] == [0, 0, 0.11]
            resumed = apply(pool, "resume")
            assert resumed["phase"] == "play" and not resumed["paused"]

            app.engine.tick(app.engine.config.half_duration_s)
            app.scene.place_ball((1, -1, 0.11))
            app.engine.penalties["blue_1"] = "manual"
            app.tick()
            finished = app.match_view.state
            assert finished["phase"] == "finished"
            with pytest.raises(urllib.error.HTTPError) as denied:
                post("new_match", "not-a-referee")
            assert denied.value.code == 403
            with pytest.raises(urllib.error.HTTPError) as invalid:
                apply(pool, "restart")
            assert invalid.value.code == 409
            new_match = apply(pool, "new_match", generation=finished["generation"])
            assert new_match["phase"] == "set" and new_match["paused"]
            assert new_match["generation"] == finished["generation"] + 1
            assert new_match["score"] == [0, 0] and new_match["clock_s"] == 0
            assert new_match["penalties"] == {}
            assert new_match["set_play"] == "kickoff" and new_match["set_play_team"] is None
            assert new_match["ball"] == [0, 0, 0.11]
            for seat in app.seats:
                robot = new_match["robots"][seat.seat]
                assert (robot["x"], robot["y"]) == pytest.approx((seat.pose.x, seat.pose.y))
            assert new_match["events"][-1]["previous_score"] == [0, 1]
            assert new_match["sim_time_s"] >= finished["sim_time_s"]
            with pytest.raises(urllib.error.HTTPError) as duplicate:
                apply(pool, "new_match")
            assert duplicate.value.code == 409
            next_kickoff = apply(pool, "resume")
            assert next_kickoff["phase"] == "play" and not next_kickoff["paused"]
            with pytest.raises(urllib.error.HTTPError) as stale:
                apply(pool, "restart", generation=finished["generation"])
            assert stale.value.code == 409
            assert json.load(stale.value)["reason"] == "stale_generation"
    finally:
        app.stop()


def test_referee_inspection_keeps_requests_execution_and_pilot_observation_distinct(t2_asset):
    from workbench._player_payloads import observation_payload

    seats = seats_for_match(1, ai="red")
    app = Workbench(t2_asset, WorkbenchConfig(seats=seats))
    url = app.start()

    def get_state(token=None):
        req = urllib.request.Request(url + "api/match/state")
        if token is not None:
            req.add_header("Authorization", f"Bearer {token}")
        with urllib.request.urlopen(req, timeout=4) as response:
            return json.load(response)

    try:
        app.scene.place_ball((-1.3, 0.7, 0.11))
        with connect(app.console.ws_url, open_timeout=2) as socket:
            send_frame(socket, type="claim", seat="blue_1", pilot_id="test:inspected", kind="human")
            recv_frame(socket, "hello")
            app.tick()
            send_command(socket, "walk", 11, params={"vx": 0.25})
            assert recv_frame(socket, "result")["data"]["accepted"]
            app.tick()
            public = get_state()
            assert "inspection" not in public and public["ball"] is not None
            assert "inspection" not in get_state("wrong")
            assert "inspection" not in app.match_view.state
            private = get_state(app.match_view.token)["inspection"]
            assert private["red_1"]["pilot"]["source"] == "autopilot"
            blue = private["blue_1"]
            assert blue["pilot"]["pilot_id"] == "test:inspected"
            assert blue["frame"]["observation"] == observation_payload(app.gateways["blue_1"].observation)
            assert blue["frame"]["observation"]["ball"]["x"] is None
            assert blue["frame"]["requested"]["params"] == {"vx": 0.25}
            assert blue["frame"]["executing"]["skill"] == "walk"
            assert blue["frame"]["gait"] == {"skill": "walk", "seq": 11, "vx": .25, "vy": 0, "vtheta": 0}
            assert app._referee_action("penalize", "blue_1").accepted
            send_command(socket, "walk", 12, params={"vx": 0.3})
            assert recv_frame(socket, "result")["data"]["accepted"]
            app.tick()
            blue = get_state(app.match_view.token)["inspection"]["blue_1"]
            assert blue["frame"]["requested"]["seq"] == 12
            assert blue["frame"]["executing"]["skill"] == "hold"
            assert blue["frame"]["executing"]["issuer"] == "rule_gate"
            assert blue["frame"]["gait"] == {"skill": "hold", "seq": 12}
            assert blue["frame"]["receipt"]["phase"] == "rejected"
            send_frame(socket, type="release", id=13)
            assert recv_frame(socket, "result")["data"]["released"]
            app.tick()
            blue = get_state(app.match_view.token)["inspection"]["blue_1"]
            assert blue["pilot"] is None and blue["frame"]["requested"] is None
    finally:
        app.stop()
