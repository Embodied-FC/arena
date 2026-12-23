"""Ten external seats share match surfaces without opening Pilot transport."""

import builtins
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

import pytest

os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
pytest.importorskip("mujoco", reason="workbench builds a MuJoCo scene")

from workbench import Workbench, WorkbenchConfig
from workbench.app import seats_for_match


SEATS = seats_for_match(5, pitch="beijing2026", opening_team=2)
ROSTER = frozenset(seat.seat for seat in SEATS)


def config():
    return WorkbenchConfig(
        seats=SEATS, pitch="beijing2026", opening_team=2, external_seats=ROSTER,
        hardware_only=True, record_analysis=True,
    )


@pytest.fixture
def match_factory(monkeypatch, t2_hardware_asset):
    original_import = builtins.__import__

    def reject_player_import(name, *args, **kwargs):
        if name.startswith(("_player_", "workbench._player_")):
            pytest.fail(f"hardware match imported browser player module {name}")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", reject_player_import)
    matches = []

    def build(**options):
        app = Workbench(t2_hardware_asset, replace(config(), **options))
        matches.append(app)
        return app

    yield build
    for app in matches:
        app.stop()


def request(match, path, *, private=False, token=None, data=None):
    if private:
        token = match.match_view.token
    req = urllib.request.Request(
        match.console.url + path,
        headers={"Authorization": f"Bearer {token}"} if token is not None else {},
        data=None if data is None else json.dumps(data).encode(),
    )
    try:
        response = urllib.request.urlopen(req, timeout=4)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        body = response.read()
        if response.headers.get_content_type() == "application/json":
            body = json.loads(body)
        return response.status, body


def command(app, action, **params):
    with ThreadPoolExecutor(max_workers=1) as worker:
        result = worker.submit(
            request, app, "api/referee/action", private=True, data={"action": action, **params}
        )
        deadline = time.monotonic() + 4
        while not result.done() and time.monotonic() < deadline:
            app.tick()
            time.sleep(0.005)
        return result.result(timeout=0)


def test_hardware_mode_requires_all_seats_and_no_pilot_wait():
    with pytest.raises(ValueError, match="entirely external"):
        replace(config(), external_seats=frozenset({"red_1"}))
    with pytest.raises(ValueError, match="cannot wait for a Pilot"):
        replace(config(), wait_for_pilot=True)


def test_hardware_start_and_referee_preserve_warmup_and_restart_gates(match_factory):
    app = match_factory()
    app.start()
    assert not app.gateways
    with pytest.raises(RuntimeError, match="no Pilot WebSocket"):
        _ = app.console.ws_url
    with pytest.raises(RuntimeError, match="requires the authorized match view"):
        app.start_spectator()
    with pytest.raises(RuntimeError, match="needs motion, sensor and status"):
        app.start_hardware_match()

    counts = dict.fromkeys(ROSTER, 0)
    status = dict.fromkeys(ROSTER, "ready")
    status["red_5"] = "connecting"
    for name in ROSTER:
        app.external_status[name] = lambda name=name: status[name]
        app.external_motion[name] = lambda name=name: counts.update({name: counts[name] + 1})
        app.external_sensors[name] = lambda: None

    for action in ("start", "resume", "new_match"):
        code, payload = command(app, action)
        assert (code, payload["reason"]) == (409, "hardware_start_pending")
    with pytest.raises(RuntimeError, match="hardware not ready: red_5"):
        app.start_hardware_match()
    assert app.scene.sim_time == app.engine.clock_s == app.runner.frame_count == 0
    assert not any(counts.values())

    status["red_5"] = "ready"
    app.start_hardware_match()
    assert app.engine.phase.value == "play"
    assert app.engine.set_play == "kickoff"
    assert app.engine.set_play_team == 1
    assert app.engine.can_act("red_5") and not app.engine.can_act("blue_5")
    assert app.scene.sim_time == app.engine.clock_s == app.runner.frame_count == 0
    app.tick()
    assert counts == dict.fromkeys(ROSTER, 1)
    assert app.scene.sim_time == pytest.approx(app.dt_s)

    assert command(app, "penalize", seat="red_5")[0] == 200
    assert not app.engine.can_act("red_5")
    assert command(app, "unpenalize", seat="red_5")[0] == 200
    assert app.engine.can_act("red_5")

    assert command(app, "pause")[0] == 200
    frozen_at = app.scene.sim_time
    status["red_5"] = "hold"
    code, payload = command(app, "resume")
    assert (code, payload["reason"]) == (409, "hardware_not_ready")
    assert app.scene.sim_time == frozen_at
    generation = app.engine.generation
    assert command(app, "restart")[0] == 200
    assert app.engine.generation == generation + 1
    assert app.engine.phase.value == "set"
    assert command(app, "resume", generation=generation)[1]["reason"] == "stale_generation"
    status["red_5"] = "ready"
    assert command(app, "resume")[0] == 200
    assert app.engine.can_act("red_5") and not app.engine.can_act("blue_5")

    code, replay = request(app, "api/referee/analysis", private=True)
    assert code == 200
    assert set(replay["frames"][0]["players"]) == ROSTER
    assert all(row["pilot"] is None and row["skill"] is None for row in replay["frames"][0]["players"].values())


def test_match_only_http_requires_bearer_for_truth_and_separates_viewer_from_referee(match_factory):
    app = match_factory(referee_controls=False)
    app.start()
    for name, state in zip(sorted(ROSTER), ("connecting", "ready", "active", "hold", "disconnected") * 2):
        app.external_status[name] = lambda state=state: state
    app.tick()

    with urllib.request.urlopen(app.console.url, timeout=4) as response:
        assert response.url.endswith("/watch")
    for route in ("watch", "referee", "analysis", "match.js", "score.css", "turf.png"):
        assert request(app, route)[0] == 200
    for route in ("api/config", "obs/gamepad", "api/obs/gamepad", "app.js", "gamepad.js",
                  "api/game/player", "render/player/fake/", "render/spectator/"):
        assert request(app, route)[0] == 404
    for route in ("api/player-ready", "api/obs/gamepad", "api/claim"):
        assert request(app, route, data={})[0] == 404

    view_url = urlsplit(app.console.watch_access_url)
    assert view_url.path == "/watch" and not view_url.query
    token = view_url.fragment
    assert token and token != app.match_view.token
    assert request(app, "api/match/state") == (403, {"error": "not_spectator"})
    assert request(app, "api/match/state", token="incorrect") == (403, {"error": "not_spectator"})
    assert request(app, f"api/match/state?token={token}") == (403, {"error": "not_spectator"})
    code, spectator = request(app, "api/match/state", token=token)
    assert code == 200
    assert set(spectator["robots"]) == ROSTER
    assert "inspection" not in spectator
    assert token not in json.dumps(spectator)
    assert app.match_view.token not in json.dumps(spectator)
    _, private = request(app, "api/match/state", private=True)
    assert private["referee_controls"] is False
    assert set(private["inspection"]) == ROSTER
    assert private["inspection"]["red_5"]["external_status"] == "disconnected"
    assert all(row["frame"] is None and row["pilot"] is None for row in private["inspection"].values())
    assert request(app, "api/referee/analysis")[0] == 403
    assert request(app, "api/referee/analysis", token=token)[0] == 403
    assert request(app, "api/referee/access", token=token) == (200, {"authorized": False})
    assert request(app, "api/referee/action", token=token, data={"action": "start"}) == (
        403, {"error": "not_referee"},
    )
    assert request(app, "api/referee/action", private=True, data={"action": "start"}) == (
        403, {"error": "referee_read_only"},
    )
