"""Integration: local room seats and community data use the browser contracts."""

import json
import math
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from itertools import combinations

import pytest
from websockets.sync.client import connect

pytest.importorskip("mujoco")
pytest.importorskip("torch")

from robocup_core.tests.test_pilot_ws import recv_frame, send_command, send_frame
from robocup_core.tests.test_quick_game import get, play, post, serve


def _wait_for(read, matches):
    timeout = time.monotonic() + 5
    while time.monotonic() < timeout:
        value = read()
        if matches(value):
            return value
        time.sleep(0.04)
    pytest.fail(f"unexpected final room state: {value}")


def _room(url, room_id):
    return get(f"{url}api/rooms/{room_id}")["room"]


def _claim(ws, seat, pilot_id):
    send_frame(ws, type="claim", seat=seat, pilot_id=pilot_id, kind="human", force=True)


def test_room_plays_two_human_seats_and_restores_ai(t2_asset, monkeypatch, tmp_path):
    from workbench import Workbench

    # This short match exercises multi-client control after the opening
    # restriction has cleared. Kickoff rules are covered below.
    monkeypatch.setattr(Workbench, "_award_opening", lambda self: None)
    monkeypatch.setenv("ROBOCUP_RUN_DIR", str(tmp_path))
    with serve(t2_asset, quick_game=True) as (app, url):
        root_config = get(url + "api/config")
        assert root_config["local_hub"]
        assert post(url, "api/rooms", {"name": "No entry"}, origin="https://other.example")[0] == 403
        status, response = post(url, "api/rooms", {"name": "Local 2v2"})
        assert status == 201
        room = response["room"]
        room_url, room_id = room["url"], room["id"]
        assert room_url != url and room["state"] == "waiting"
        assert [seat["status"] for seat in room["seats"]] == ["ai"] * 4
        assert get(url + "api/rooms") == {"rooms": [room]}
        room_config = get(room_url + "api/config")
        assert room["match"] == {
            "players_per_team": 2, "duration_s": 1.5, "opening_team": 1, "pitch": "stadium",
            "field_length": 22.0, "field_width": 14.0,
        }
        assert room_config["room"] == {
            "id": room_id, "name": "Local 2v2", "hub_url": url, "match": room["match"],
        }
        assert sum(seat["autopilot"] for seat in room_config["seats"]) == 4
        assert "quick_game" not in room_config
        ws_url, origin = room_config["ws_url"], room_url.rstrip("/")
        with connect(ws_url, origin=origin, open_timeout=3) as blue, connect(ws_url, origin=origin, open_timeout=3) as red:
            _claim(blue, "blue_1", "human:web:blue")
            blue_token = recv_frame(blue, "hello")["token"]
            _claim(red, "red_1", "human:web:red")
            red_token = recv_frame(red, "hello")["token"]
            with connect(ws_url, origin=origin, open_timeout=3) as other:
                # A duplicate caller-supplied identity and force cannot evict blue.
                _claim(other, "blue_1", "human:web:blue")
                assert recv_frame(other, "error")["error"]["code"] == "seat_controlled"
            assert post(room_url, "api/player-ready", {}, token=blue_token)[0] == 200
            assert post(room_url, "api/player-ready", {}, token=red_token)[0] == 200
            playing = _wait_for(lambda: _room(url, room_id), lambda state: state["state"] == "playing")
            assert {seat["seat"] for seat in playing["seats"] if seat["status"] == "human"} == {"blue_1", "red_1"}
            assert get(url + "api/match/state")["phase"] == "initial"
            assert post(url, "api/player-ready", {}, token=red_token)[0] == 403
            for ws in (blue, red):
                send_command(ws, "walk", 1, params={"vx": 0.4})
                assert recv_frame(ws, "result")["data"]["accepted"]
            for seat, token in (("blue_1", blue_token), ("red_1", red_token)):
                req = urllib.request.Request(room_url + "api/game/player",
                                             headers={"Authorization": f"Bearer {token}"})
                with urllib.request.urlopen(req, timeout=3) as stream:
                    assert seat in json.loads(stream.readline())["poses"]
            with urllib.request.urlopen(room_url + "api/game/watch", timeout=3) as stream:
                assert set(json.loads(stream.readline())["poses"]) == {"blue_1", "blue_2", "red_1", "red_2"}
            send_frame(blue, type="release")
            assert recv_frame(blue, "result")["data"]["released"]
            _wait_for(lambda: _room(url, room_id)["seats"][0]["status"], lambda status: status == "ai")
            assert all(seat["active_pilot"] != "human:web:red" for seat in get(url + "api/config")["seats"])
    # Stopping the root closes its room's independent listener.
    with pytest.raises(urllib.error.URLError):
        get(room_url + "api/config")


def test_configurable_room_uses_custom_pitch_and_red_kickoff(t2_asset, monkeypatch, tmp_path):
    monkeypatch.setenv("ROBOCUP_RUN_DIR", str(tmp_path))
    with serve(t2_asset, quick_game=True) as (_, url):
        for invalid in (
            None, {"players_per_team": True}, {"players_per_team": 0}, {"players_per_team": 12},
            {"players_per_team": 5.0}, {"duration_s": 59},
            {"duration_s": 901}, {"opening_team": 0}, {"pitch": "missing"},
            {"field_length": 12.0}, {"pitch": "custom", "field_length": 12.0},
            {"pitch": "custom", "field_length": 7.0, "field_width": 6.0},
            {"pitch": "custom", "field_length": 12.0, "field_width": 69.0},
        ):
            assert post(url, "api/rooms", {"name": "Invalid", "match": invalid}) == (
                400, {"error": "invalid_match"},
            )
        assert get(url + "api/rooms") == {"rooms": []}
        options = {
            "players_per_team": 1, "duration_s": 90, "opening_team": 2, "pitch": "custom",
            "field_length": 12.5, "field_width": 7.5,
        }
        status, response = post(url, "api/rooms", {"name": "Custom 1v1", "match": options})
        assert status == 201
        room = response["room"]
        room_url = room["url"]
        assert room["match"] == options
        assert [seat["seat"] for seat in room["seats"]] == ["blue_1", "red_1"]
        assert _room(url, room["id"]) == room
        config = get(room_url + "api/config")
        assert config["room"]["match"] == options
        assert config["player_3d"]["field"] == get(room_url + "api/match/state")["field"]
        assert (config["field"]["length"], config["field"]["width"]) == (12.5, 7.5)
        waiting = get(room_url + "api/match/state")
        assert waiting["sim_time_s"] == waiting["clock_s"] == 0.0
        assert waiting["ball"] == [0.0, 0.0, 0.11]
        assert abs(waiting["robots"]["red_1"]["x"]) < abs(waiting["robots"]["blue_1"]["x"])
        with connect(config["ws_url"], origin=room_url.rstrip("/"), open_timeout=3) as ws:
            _claim(ws, "red_1", "human:web:custom")
            token = recv_frame(ws, "hello")["token"]
            assert post(room_url, "api/player-ready", {}, token=token)[0] == 200
            playing = _wait_for(lambda: get(room_url + "api/match/state"), lambda state: state["phase"] == "play")
            assert playing["set_play"] == "kickoff" and playing["set_play_team"] == 1
            send_command(ws, "walk", 1, params={"vx": 0.4})
            assert recv_frame(ws, "result")["data"]["accepted"]


@pytest.mark.parametrize("players,pitch", [(5, "beijing2026"), (11, "fifa")])
def test_large_room_starts_with_a_human_in_the_last_seat(t2_asset, monkeypatch, tmp_path, players, pitch):
    monkeypatch.setenv("ROBOCUP_RUN_DIR", str(tmp_path))
    options = {"players_per_team": players, "pitch": pitch, "opening_team": 2, "duration_s": 60}
    with serve(t2_asset, quick_game=True) as (_, url):
        status, response = post(url, "api/rooms", {"name": f"Local {players}v{players}", "match": options})
        assert status == 201
        room = response["room"]
        room_url = room["url"]
        expected = {f"{side}_{n}" for side in ("blue", "red") for n in range(1, players + 1)}
        assert room["match"]["players_per_team"] == players
        assert {seat["seat"] for seat in room["seats"] if seat["status"] == "ai"} == expected
        state = get(room_url + "api/match/state")
        assert state["phase"] == "initial" and set(state["robots"]) == expected
        config = get(room_url + "api/config")
        with connect(config["ws_url"], origin=room_url.rstrip("/"), open_timeout=3) as ws:
            chosen = f"red_{players}"
            _claim(ws, chosen, f"human:web:{players}v{players}")
            token = recv_frame(ws, "hello")["token"]
            assert post(room_url, "api/player-ready", {}, token=token)[0] == 200
            playing = _wait_for(lambda: get(room_url + "api/match/state"),
                                 lambda state: state["clock_s"] >= 0.04)
            assert playing["phase"] == "play" and playing["set_play"] == "kickoff"
            assert playing["set_play_team"] == 1
            send_command(ws, "walk", 1, params={"vx": 0.4})
            assert recv_frame(ws, "result")["data"]["accepted"]
            with urllib.request.urlopen(room_url + "api/game/watch", timeout=3) as stream:
                assert set(json.loads(stream.readline())["poses"]) == expected
            send_frame(ws, type="release")
            assert recv_frame(ws, "result")["data"]["released"]
            _wait_for(lambda: _room(url, room["id"])["seats"][-1]["status"], lambda status: status == "ai")


@pytest.mark.parametrize("pitch_settings", [
    {"pitch": "compact"},
    {"pitch": "stadium"},
    {"pitch": "beijing2026"},
    {"pitch": "fifa"},
    {"pitch": "custom", "field_length": 8.0, "field_width": 5.0},
    {"pitch": "custom", "field_length": 8.0, "field_width": 68.0},
    {"pitch": "custom", "field_length": 105.0, "field_width": 5.0},
])
def test_room_formation_keeps_all_seats_clear(pitch_settings):
    from workbench.hub import _room_match
    from workbench.pitch import field_for_mode

    for players in range(1, 12):
        for opening_team in (1, 2):
            config, match = _room_match({
                **pitch_settings, "players_per_team": players, "opening_team": opening_team,
            }, 1.5)
            field = field_for_mode(match["pitch"], config.field_length, config.field_width, config.goal_width)
            assert len(config.seats) == 2 * players
            assert all(abs(s.pose.x) <= field.half_length - .5
                       and abs(s.pose.y) <= field.half_width - .5 for s in config.seats)
            assert all((s.pose.x < 0.) == (s.team_id == 1) for s in config.seats)
            assert all(math.hypot(s.pose.x, s.pose.y) > field.circle_radius
                       for s in config.seats if s.team_id != opening_team)
            for a, b in combinations(config.seats, 2):
                assert math.dist((a.pose.x, a.pose.y), (b.pose.x, b.pose.y)) >= 1. - 1e-9, (
                    pitch_settings, players, opening_team, a, b,
                )


@pytest.mark.parametrize("options,length", [
    ({"pitch": "compact"}, 12.0),
    ({"pitch": "stadium"}, 22.0),
    ({"pitch": "beijing2026", "players_per_team": 5}, 22.0),
    ({"pitch": "fifa", "players_per_team": 11}, 105.0),
    ({"pitch": "custom", "players_per_team": 1, "field_length": 12.5, "field_width": 7.5}, 12.5),
    ({"pitch": "custom", "players_per_team": 11, "field_length": 8.0, "field_width": 5.0}, 8.0),
])
def test_room_goal_resets_the_formation_and_keeps_configured_clock(t2_asset, options, length):
    from workbench import Workbench
    from workbench.hub import _room_match

    config, _ = _room_match({**options, "opening_team": 2, "duration_s": 90}, 1.5)
    app = Workbench(t2_asset, config)
    try:
        app._kickoff()
        assert app.engine.can_act("red_1") and not app.engine.can_act("blue_1")
        # Deterministic goal just beyond the real room's negative goal line.
        resets = {seat: plant.reset_count for seat, plant in app.scene.plants.items()}
        app.scene.place_ball((-length / 2 - .2, 0., .11))
        report = app.tick()
        assert report.referee_call.kind == "goal"
        assert report.score == (0, 1)
        assert app.engine.can_act("blue_1") and not app.engine.can_act("red_1")
        assert app.scene.ball_position() == (0.0, 0.0, 0.11)
        blue_opening, _ = _room_match({**options, "opening_team": 1}, 1.5)
        for seat in blue_opening.seats:
            assert app.scene.robot_pose(seat.seat).as_tuple() == pytest.approx(seat.pose.as_tuple())
            assert app.scene.plant(seat.seat).reset_count == resets[seat.seat] + 1
        if options["pitch"] == "stadium":
            assert app.scene.robot_pose("blue_2").as_tuple() == pytest.approx((-4.0, -2.1, 0.0))
        app.engine.clock_s = 90 - app.dt_s / 2
        assert app.tick().phase.value == "finished"
        assert app.engine.paused
    finally:
        app.stop()


def test_finished_room_expires_even_with_a_connected_player(t2_asset, monkeypatch, tmp_path):
    from workbench.hub import _Room

    monkeypatch.setenv("ROBOCUP_RUN_DIR", str(tmp_path))
    monkeypatch.setattr(_Room, "result_seconds", 0.25)
    with serve(t2_asset, quick_game=True) as (_, url):
        room_url = post(url, "api/rooms", {"name": "Final"})[1]["room"]["url"]
        config = get(room_url + "api/config")
        with connect(config["ws_url"], origin=room_url.rstrip("/"), open_timeout=3) as ws:
            _claim(ws, "blue_1", "human:web:final")
            token = recv_frame(ws, "hello")["token"]
            assert post(room_url, "api/player-ready", {}, token=token)[0] == 200
            _wait_for(lambda: get(url + "api/rooms")["rooms"], lambda rooms: not rooms)


def test_community_persists_club_and_copies_a_real_highlight(t2_asset, monkeypatch, tmp_path):
    monkeypatch.setenv("ROBOCUP_RUN_DIR", str(tmp_path))
    club = {"name": "场边俱乐部", "crest": "shield", "primary": "#3399ff", "secondary": "#eeeeee"}
    with serve(t2_asset, quick_game=True) as (app, url), ThreadPoolExecutor() as pool:
        assert post(url, "api/community", {"kind": "club", "data": {**club, "code": "reject"}})[0] == 400
        assert post(url, "api/community", {"kind": "replay", "clip_id": "does-not-exist"})[0] == 400
        status, data = post(url, "api/community", {"kind": "club", "data": club})
        assert status == 201
        club_item = data["item"]
        with connect(app.console.ws_url, origin=url.rstrip("/"), open_timeout=3) as socket:
            _claim(socket, "blue_1", "human:web:share")
            token = recv_frame(socket, "hello")["token"]
            assert post(url, "api/player-ready", {}, token=token)[0] == 200
            app.tick()
            assert play(app, pool, url, token, app.engine.generation)[0] == 200
            app.scene.place_ball((app.field_length / 2 + 0.2, 0.0, 0.11))
            assert app.tick().referee_call.kind == "goal"
            state = get(url + "api/match/state")
            highlight, = state["stats"]["highlights"]
            status, data = post(url, "api/community", {"kind": "replay", "clip_id": highlight["id"]})
            assert status == 201
            replay_item = data["item"]
            assert get(url + "api/community") == {"items": [replay_item, club_item]}
            clip = get(url + "api/game/clip/" + highlight["id"])
    with serve(t2_asset, quick_game=True) as (_, url):
        assert get(url + f"api/community/{club_item['id']}")["item"]["data"] == club
        replay = get(url + f"api/community/{replay_item['id']}")["item"]["data"]
        assert replay == {**clip, "game": state["game"]}
