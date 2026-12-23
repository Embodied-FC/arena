"""Exercise solo trials using browser authorization, the pilot and real physics."""

import math
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import contextmanager

import pytest
from websockets.sync.client import connect

pytest.importorskip("mujoco")
pytest.importorskip("torch")

from robocup_core.contracts import WorldPose
from robocup_core.tests.test_pilot_ws import recv_frame, send_command, send_frame
from robocup_core.tests.test_quick_game import get, post, serve
from workbench.trials import ShotSetup, crossed_gate


def action(app, pool, url, token, endpoint, body):
    request = pool.submit(post, url, endpoint, body, token=token)
    for _ in range(60):
        try:
            return request.result(timeout=0.008)
        except TimeoutError:
            app.tick()
    pytest.fail(f"no simulator acknowledgment for {endpoint}")


@contextmanager
def player(t2_asset):
    with serve(t2_asset, quick_game=True) as (app, url), ThreadPoolExecutor() as pool:
        with connect(app.console.ws_url, origin=url.rstrip("/"), open_timeout=3) as ws:
            send_frame(ws, type="claim", seat="blue_1", pilot_id="human:web:training", kind="human")
            token = recv_frame(ws, "hello")["token"]
            assert post(url, "api/player-ready", {}, token=token)[0] == 200

            def submit(endpoint, **data):
                generation = app.match_view.state["generation"]
                return action(app, pool, url, token, f"api/game/{endpoint}", {"generation": generation, **data})

            yield app, url, ws, submit


def test_shooting_uses_a_pilot_kick_and_the_referee(t2_asset):
    with player(t2_asset) as (app, url, ws, submit):
        config = get(url + "api/config")
        assert [item["id"] for item in config["trials"]] == [
            "shooting", "dribbling", "goalkeeping", "custom_shooting",
        ]
        assert post(url, "api/game/trial", {"generation": 0, "id": "shooting"})[0] == 403
        assert submit("trial", id="unknown")[0] == 400
        status, body = submit("trial", id="shooting")
        assert status == 200
        state = body["state"]
        assert state["ball"][0] > 7.5 and state["trial"]["score"] == 0
        assert submit("play")[0] == 409
        for _ in range(20):
            app.tick()
        send_command(ws, "shoot", 1, params={"heading_world": 0, "speed": 5.0, "duration_s": 1.2})
        assert recv_frame(ws, "result")["data"]["accepted"]
        generation = app.match_view.state["generation"]
        for _ in range(170):
            if app.tick().referee_call is not None:
                break
        state = get(url + "api/match/state")
        assert state["referee_calls"][-1]["kind"] == "goal"
        assert state["trial"]["outcomes"] == ["goal"]
        assert state["trial"]["score"] == 1
        assert state["generation"] > generation
        assert state["stats"]["touches"]["blue_1"] > 0
        status, body = submit("trial/exit", generation=generation)
        assert status == 200 and body["state"]["trial"] is None
        assert body["state"]["ball"][:2] == [0, 0]
        assert submit("play")[1]["state"]["quick_game_round"] == 1


def test_custom_shooting_accepts_exact_decimal_start_separation():
    setup = {"robot_x": 8.3, "robot_y": 0, "robot_heading_deg": 0, "ball_x": 8.7, "ball_y": 0, "attempts": 1}
    pitch = {"length": 22, "width": 14}
    assert ShotSetup.parse(setup, pitch).ball_x == 8.7
    with pytest.raises(ValueError, match="too close"):
        ShotSetup.parse({**setup, "ball_x": 8.69}, pitch)


def test_custom_shooting_uses_the_layout_on_each_attempt_and_retry(t2_asset):
    with player(t2_asset) as (app, url, ws, submit):
        custom = get(url + "api/config")["trials"][-1]
        setup = {
            **custom["setup"], "robot_x": 7.46, "robot_y": -.35,
            "ball_x": 8.1, "ball_y": -.35, "attempts": 2, "robot_heading_deg": 7,
        }
        assert submit("trial", id="custom_shooting")[0] == 400
        assert submit("trial", id="shooting", setup=setup)[0] == 400
        for changed in (
            {"attempts": True}, {"attempts": 0}, {"attempts": 21}, {"attempts": 2.5}, {"ball_x": math.nan},
            {"ball_x": 11.01}, {"ball_y": 7}, {"robot_heading_deg": 181}, {"extra": 0},
            {"robot_x": setup["ball_x"], "robot_y": setup["ball_y"]},
        ):
            assert submit("trial", id=custom["id"], setup={**setup, **changed})[0] == 400
        assert app.match_view.state["trial"] is None

        def check_layout(state):
            assert state["trial"]["setup"] == setup
            assert state["ball"][:2] == pytest.approx((setup["ball_x"], setup["ball_y"]), abs=0.01)
            robot = state["robots"]["blue_1"]
            assert (robot["x"], robot["y"], robot["yaw"]) == pytest.approx(
                (setup["robot_x"], setup["robot_y"], math.radians(setup["robot_heading_deg"])), abs=0.02,
            )

        status, body = submit("trial", id=custom["id"], setup=setup)
        assert status == 200
        initial = body["state"]
        check_layout(initial)
        assert initial["trial"]["target"] == 2 and initial["trial"]["attempt"] == 1
        assert submit("trial", id=custom["id"], setup={**setup, "attempts": 3})[0] == 409
        for _ in range(20):
            app.tick()
        send_command(ws, "shoot", 1, params={"heading_world": math.radians(7), "speed": 5., "duration_s": 1.2})
        assert recv_frame(ws, "result")["data"]["accepted"]
        for _ in range(250):
            app.tick()
            if app.match_view.state["trial"]["attempt"] == 2:
                break
        second = get(url + "api/match/state")
        assert second["trial"]["attempt"] == 2 and second["trial"]["outcomes"] == ["goal"]
        assert second["referee_calls"][-1]["kind"] == "goal"
        check_layout(second)
        for _ in range(math.ceil(15 / app.dt_s)):
            if app.tick().phase.value == "finished":
                break
        final = get(url + "api/match/state")
        assert final["trial"]["outcomes"] == ["goal", "time"]
        assert final["trial"]["status"] == "finished" and final["trial"]["score"] == 1 and final["paused"]
        status, body = submit("trial", id=custom["id"], setup=setup)
        assert status == 200
        retry = body["state"]
        check_layout(retry)
        assert retry["trial"]["run"] == initial["trial"]["run"] + 1
        assert retry["trial"]["attempt"] == 1 and retry["trial"]["outcomes"] == []
        assert submit("trial/exit")[1]["state"]["trial"] is None


def test_dribble_gates_reject_balls_outside_the_course_or_far_from_player():
    gate = (0, 0, 1)
    assert crossed_gate((-.5, 0, .11), (.25, .5, .11), gate, WorldPose(-.2, .2, 0), touched=True)
    assert not crossed_gate((-.5, 2, .11), (.25, 2, .11), gate, WorldPose(-.2, 2, 0), touched=True)
    assert not crossed_gate((-.5, 0, .11), (.25, 0, .11), gate, WorldPose(-2, 0, 0), touched=True)
    assert not crossed_gate((-.5, 0, .11), (.25, 0, .11), gate, WorldPose(-.2, 0, 0), touched=False)
    assert not crossed_gate((.25, 0, .11), (-.5, 0, .11), gate, WorldPose(-.2, 0, 0), touched=True)
    assert not crossed_gate((-.5, 0, .6), (.25, 0, .6), gate, WorldPose(-.2, 0, 0), touched=True)


def test_dribbling_trial_can_start_and_exit(t2_asset):
    with player(t2_asset) as (_, _, _, submit):
        status, body = submit("trial", id="dribbling")
        assert status == 200
        initial = body["state"]
        trial = initial["trial"]
        assert len(trial["gates"]) == 3
        assert initial["ball"][0] < trial["gates"][0][0]
        assert trial["score"] == 0 and trial["outcomes"] == []
        status, body = submit("trial/exit")
        assert status == 200 and body["state"]["trial"] is None


def test_keeper_physically_blocks_or_concedes_and_can_retry(t2_asset):
    with player(t2_asset) as (app, url, ws, submit):
        status, body = submit("trial", id="goalkeeping")
        assert status == 200
        initial = body["state"]
        assert initial["robots"]["blue_1"]["x"] < initial["ball"][0] < 0
        assert initial["trial"]["feed_in_s"] > 0
        while app.engine.phase.value != "finished" and app.match_view.state["trial"]["elapsed_s"] < 35:
            app.tick()
        final = get(url + "api/match/state")
        assert final["trial"]["outcomes"] == ["save", "conceded", "conceded", "conceded", "conceded"]
        assert final["trial"]["score"] == 1 and final["score"] == [0, 4]
        assert final["trial"]["elapsed_s"] > 1.5  # Independent of the short match preset.
        assert final["paused"] is True
        assert submit("trial", id="goalkeeping", generation=initial["generation"])[0] == 409
        status, body = submit("trial", id="goalkeeping")
        retry = body["state"]["trial"]
        assert status == 200 and retry["run"] == initial["trial"]["run"] + 1
        assert retry["score"] == 0 and retry["attempt"] == 1 and retry["outcomes"] == []
        assert submit("trial/exit", generation=final["generation"])[0] == 409
        send_frame(ws, type="release", id=1000)
        assert recv_frame(ws, "result")["data"]["released"]
        app.tick()
        state = get(url + "api/match/state")
        assert state["trial"] is None and state["phase"] == "initial" and state["paused"]
