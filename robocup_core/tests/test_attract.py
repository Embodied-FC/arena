"""Exercise the main-menu preview over its actual HTTP stream."""

import json
import math
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from itertools import islice

import pytest
from websockets.sync.client import connect

from robocup_core.tests.test_pilot_ws import recv_frame, send_command, send_frame
from robocup_core.tests.test_quick_game import get, play, post, serve
from workbench.attract import AttractMatch


def _frames(response):
    for line in response:
        if line.strip():
            yield json.loads(line)


def _wait_for_frame(frames, matches):
    for frame in islice(frames, 200):
        if matches(frame):
            return frame
    pytest.fail("the attract stream did not reach the expected simulation state")


def test_attract_is_live_shared_and_independent_of_quick_game(t2_asset, monkeypatch):
    monkeypatch.setattr(AttractMatch, "duration_s", 1.5)
    with serve(t2_asset, quick_game=True) as (app, url):
        endpoint = url + "api/game/attract"
        attract = app.console.attract
        assert attract._worker is None
        request = urllib.request.Request(endpoint, headers={"Sec-Fetch-Site": "cross-site"})
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request, timeout=3)
        assert error.value.code == 403
        assert attract._worker is None

        app.tick()
        initial = get(url + "api/match/state")
        seats = get(url + "api/config")["player_3d"]["teams"]
        with urllib.request.urlopen(endpoint, timeout=8) as stream:
            assert stream.headers.get_content_type() == "application/x-ndjson"
            frames = _frames(stream)
            first = next(frames)
            assert first["poses"].keys() == seats.keys()
            assert len(first["ball"]) == 7

            # A second viewer joins the same running simulation. Closing
            # their stream leaves the first viewer watching moving robots.
            with urllib.request.urlopen(endpoint, timeout=8) as another:
                second = next(_frames(another))
                assert second["seq"] >= first["seq"]
            later = _wait_for_frame(frames, lambda f: f["sim_time"] >= first["sim_time"] + 0.8)
            assert any(math.dist(pose[:3], first["poses"][seat][:3]) > 0.05
                       for seat, pose in later["poses"].items())
            restarted = _wait_for_frame(frames, lambda f: f["generation"] > first["generation"])
            assert restarted["seq"] > later["seq"]
            assert restarted["clock"] < later["clock"]

            app.tick()
            live = get(url + "api/match/state")
            assert live["phase"] == "initial"
            assert live["generation"] == initial["generation"]
            assert live["clock_s"] == live["sim_time_s"] == live["quick_game_round"] == 0
            assert app.gateways["blue_1"].active_pilot is None
            assert get(url + "api/rooms") == {"rooms": []}

            with connect(app.console.ws_url, origin=url.rstrip("/"), open_timeout=3) as ws, \
                    ThreadPoolExecutor() as pool:
                send_frame(ws, type="claim", seat="blue_1", pilot_id="human:attract-test", kind="human")
                token = recv_frame(ws, "hello")["token"]
                assert post(url, "api/player-ready", {}, token=token)[0] == 200
                status, result = play(app, pool, url, token, live["generation"])
                assert status == 200 and result["state"]["quick_game_round"] == 1
                recv_frame(ws, "observation", matches=lambda f: f["data"]["match"]["can_act"])
                send_command(ws, "walk", 1, params={"vx": 0.3})
                assert recv_frame(ws, "result")["data"]["accepted"]
                for _ in range(3):
                    app.tick()
                assert app.gateways["blue_1"].active_skill == "walk"
                assert next(frames)["seq"] > restarted["seq"]

        with attract._changed:
            assert attract._changed.wait_for(
                lambda: not attract._viewers and attract._line is None, timeout=3,
            )
        with urllib.request.urlopen(endpoint, timeout=8) as reopened:
            again = next(_frames(reopened))
            assert again["seq"] < later["seq"]
            assert again["generation"] == first["generation"]


def test_attract_route_is_absent_on_normal_workbenches(t2_asset):
    with serve(t2_asset, quick_game=False) as (_, url):
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(url + "api/game/attract", timeout=3)
        assert error.value.code == 404
