"""Exercise the local game through its browser HTTP and player WS contracts."""

import json
import math
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import contextmanager

import pytest
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

pytest.importorskip("mujoco")
pytest.importorskip("torch")

from robocup_core.tests.test_pilot_ws import recv_frame, send_command, send_frame
from workbench import Workbench, WorkbenchConfig
from workbench.app import QUICK_GAME_SEATS


@contextmanager
def serve(t2_asset, *, quick_game):
    config = (WorkbenchConfig(
        quick_game=True, pitch="stadium", seats=QUICK_GAME_SEATS,
        ball_position=(0.0, 0.0, 0.11), duration_s=1.5,
    ) if quick_game else WorkbenchConfig())
    app = Workbench(t2_asset, config)
    app.enable_player_3d("three")
    try:
        yield app, app.start()
    finally:
        app.stop()


def get(url):
    with urllib.request.urlopen(url, timeout=3) as response:
        return json.load(response)


def post(url, endpoint, body, *, token="", origin=None):
    request = urllib.request.Request(
        url + endpoint, data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "Origin": url.rstrip("/") if origin is None else origin,
        },
    )
    try:
        response = urllib.request.urlopen(request, timeout=3)
    except urllib.error.HTTPError as exc:
        response = exc
    with response:
        return response.status, json.load(response)


def play(app, pool, url, token, generation):
    response = pool.submit(post, url, "api/game/play", {"generation": generation}, token=token)
    # The production server likewise applies actions only when the sim ticks.
    for _ in range(50):
        try:
            return response.result(timeout=0.01)
        except TimeoutError:
            app.tick()
    pytest.fail("simulator did not acknowledge the match request")


def test_local_game_waits_plays_and_restarts(t2_asset):
    with serve(t2_asset, quick_game=True) as (app, url), ThreadPoolExecutor() as pool:
        config = get(url + "api/config")
        assert config["quick_game"]["seat"] == "blue_1"
        assert config["quick_game"]["duration_s"] == 1.5
        assert config["quick_game"]["session_id"]
        assert config["player_3d"]["kind"] == "three"
        assert {seat["seat"] for seat in config["seats"] if seat["autopilot"]} == {"blue_2", "red_1", "red_2"}
        for _ in range(3):
            app.tick()
        initial = get(url + "api/match/state")
        assert initial["phase"] == "initial" and initial["quick_game_round"] == 0
        assert initial["clock_s"] == initial["sim_time_s"] == 0
        with urllib.request.urlopen(url + "api/game/watch", timeout=3) as stream:
            preview = json.loads(stream.readline())
        assert set(preview["poses"]) == {"blue_1", "blue_2", "red_1", "red_2"}
        assert preview["ball"][:2] == [0, 0]

        with connect(app.console.ws_url, origin=url.rstrip("/"), open_timeout=3) as ws:
            send_frame(ws, type="claim", seat="blue_1", pilot_id="human:web:smoke", kind="human")
            token = recv_frame(ws, "hello")["token"]
            assert post(url, "api/player-ready", {}, token=token)[0] == 200
            app.tick()
            assert get(url + "api/match/state")["clock_s"] == 0
            status, result = play(app, pool, url, token, initial["generation"])
            started = result["state"]
            assert status == 200 and started["phase"] == "play" and started["quick_game_round"] == 1
            assert 0 < started["clock_s"] < 0.1
            observation = recv_frame(ws, "observation", matches=lambda f: f["data"]["match"]["can_act"])
            assert observation["data"]["generation"] == started["generation"]
            send_command(ws, "walk", 1, params={"vx": 0.4})
            assert recv_frame(ws, "result")["data"]["accepted"]
            for _ in range(8):
                app.tick()
            assert app.gateways["blue_1"].active_skill == "walk"
            assert all(app.gateways[seat].last_command.skill == "chase"
                       for seat in ("blue_2", "red_1", "red_2"))

            # Exercise the real referee and clip path without relying on a bot
            # to kick a goal within the deliberately short test match.
            elapsed = app.engine.clock_s
            resets = {seat: plant.reset_count for seat, plant in app.scene.plants.items()}
            app.scene.place_ball((app.field_length / 2 + 0.2, 0.0, 0.11))
            assert app.tick().referee_call.kind == "goal"
            assert app.engine.generation == started["generation"] + 1
            assert app.engine.clock_s == pytest.approx(elapsed + app.dt_s)
            assert app.engine.set_play == "kickoff" and app.engine.set_play_team == 1
            assert app.engine.can_act("red_1") and not app.engine.can_act("blue_1")
            assert app.scene.ball_position() == pytest.approx((0.0, 0.0, 0.11))
            assert app.scene.ball_velocity() == (0.0, 0.0, 0.0)
            assert app.gateways["blue_1"].active_skill is None
            for seat, (x, y, yaw) in {
                "blue_1": (-3.0, -0.6, 0.0),
                "blue_2": (-4.0, -2.1, 0.0),
                "red_1": (1.8, 0.0, math.pi),
                "red_2": (4.0, 2.1, math.pi),
            }.items():
                pose = app.scene.robot_pose(seat)
                assert (pose.x, pose.y, pose.yaw) == pytest.approx((x, y, yaw))
                assert app.scene.plant(seat).reset_count == resets[seat] + 1
            status, result = play(app, pool, url, token, started["generation"])
            assert status == 200 and result["reason"] == "already_playing"
            assert result["state"]["score"] == [1, 0] and result["state"]["quick_game_round"] == 1
            for _ in range(100):
                if app.tick().phase.value == "finished":
                    break
            finished = get(url + "api/match/state")
            assert finished["phase"] == "finished" and finished["score"] == [1, 0]
            assert finished["clock_s"] == pytest.approx(1.5, abs=app.dt_s)
            app.tick()
            assert get(url + "api/match/state")["sim_time_s"] == finished["sim_time_s"]
            highlight, = finished["stats"]["highlights"]
            clip_route = "api/game/clip/" + highlight["id"]
            final_shot = get(url + clip_route)["frames"][-1]
            assert final_shot["score"] == [1, 0]
            assert final_shot["ball"][0] > app.field_length / 2

            status, conflict = play(app, pool, url, token, started["generation"])
            assert status == 409 and conflict["reason"] == "stale_generation"
            status, result = play(app, pool, url, token, finished["generation"])
            restarted = result["state"]
            assert status == 200 and restarted["phase"] == "play"
            assert restarted["quick_game_round"] == 2 and restarted["generation"] > finished["generation"]
            assert restarted["clock_s"] < 0.1 and restarted["score"] == [0, 0]
            assert restarted["stats"] == {"highlights": [], "touches": dict.fromkeys(preview["poses"], 0), "outs": 0}
            assert restarted["referee_calls"] == []
            with pytest.raises(urllib.error.HTTPError) as exc:
                get(url + clip_route)
            assert exc.value.code == 404
            send_frame(ws, type="release", id=2)
            assert recv_frame(ws, "result")["data"]["released"]
            assert post(url, "api/game/play", {"generation": restarted["generation"]}, token=token)[0] == 403


def test_quick_game_does_not_grant_extra_control(t2_asset):
    with serve(t2_asset, quick_game=True) as (app, url):
        body = {"generation": 0}
        assert post(url, "api/game/play", body, origin="https://other.example")[0] == 403
        assert post(url, "api/game/play", body)[0] == 403
        assert post(url, "api/referee/action", {"action": "start"}, token=app.match_view.token) == (
            403, {"error": "referee_read_only"},
        )
        with pytest.raises(InvalidStatus):
            connect(app.console.ws_url, origin="https://other.example", open_timeout=3)
        for seat, kind, code in (("blue_2", "human", "unknown_seat"),
                                 ("red_1", "human", "unknown_seat"),
                                 ("blue_1", "llm_agent", "human_only")):
            with connect(app.console.ws_url, origin=url.rstrip("/"), open_timeout=3) as ws:
                send_frame(ws, type="claim", seat=seat, pilot_id="external", kind=kind, force=True)
                assert recv_frame(ws, "error")["error"]["code"] == code
        app.tick()
        assert get(url + "api/match/state")["phase"] == "initial"

    with serve(t2_asset, quick_game=False) as (_, url):
        assert "quick_game" not in get(url + "api/config")
        assert post(url, "api/game/play", {"generation": 0}) == (404, {"error": "not_found"})
