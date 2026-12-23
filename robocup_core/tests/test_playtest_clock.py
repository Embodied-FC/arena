"""Exercise Playtest boundaries against the real MuJoCo Workbench."""

from __future__ import annotations

import json
import os
from threading import Event, Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import numpy as np
import pytest

os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
pytest.importorskip("mujoco")
pytest.importorskip("torch")

from robocup_core.contracts import PilotIdentity, PilotKind
from workbench import Workbench, WorkbenchConfig
from workbench.team_plugins import DecisionTrace


class ThrottledPilot:
    """Annotate one actual (commandless) decision for every two skipped polls."""

    identity = PilotIdentity("playtest-clock-probe", PilotKind.SCRIPTED)

    def __init__(self):
        self.polls = 0
        self.trace = None

    def on_claimed(self, capabilities):
        pass

    def on_released(self, reason):
        pass

    def poll_command(self, observation, receipt):
        if self.polls % 3 == 0:
            self.trace = DecisionTrace(observation.match.generation, observation.sim_time, "probe")
        self.polls += 1
        return None

    def decision_trace(self, observation):
        return self.trace


def issue(app, action, unit=None):
    assert app.playtest_clock.command(action, unit).accepted
    app.tick()
    return app.playtest_clock.snapshot()


def test_pause_and_independent_physics_control_and_graph_boundaries(t2_asset, tmp_path):
    pilot = ThrottledPilot()
    app = Workbench(t2_asset, WorkbenchConfig(
        playtest=True, team_policies={1: lambda _: pilot}, record=tmp_path / "match",
    ))
    try:
        assert issue(app, "pause")["mode"] == "paused"
        first = issue(app, "step", "decision")
        assert (first["decision_ticks"], first["control_ticks"], first["physics_steps"]) == (1, 0, 0)
        assert pilot.polls == 1
        first_control = issue(app, "step", "control")
        assert (first_control["decision_ticks"], first_control["control_ticks"], first_control["physics_steps"]) == (
            1, 1, 0,
        )
        first_physics = issue(app, "step", "physics")
        assert (first_physics["decision_ticks"], first_physics["control_ticks"], first_physics["physics_steps"]) == (
            1, 1, 1,
        )
        assert first_physics["sim_time_s"] == pytest.approx(app.scene.model.opt.timestep)
        assert first_physics["match_time_s"] == pytest.approx(first_physics["sim_time_s"])
        assert not first_physics["recorded"]

        world = [x.copy() for x in (app.scene.data.qpos, app.scene.data.qvel, app.scene.data.ctrl)]
        for _ in range(5):
            app.tick()
        assert app.match_view.state["playtest_clock"] == first_physics
        assert pilot.polls == 1
        for old, current in zip(world, (app.scene.data.qpos, app.scene.data.qvel, app.scene.data.ctrl)):
            np.testing.assert_array_equal(old, current)

        state = issue(app, "step", "decision")
        assert state["mode"] == "stepping"
        for _ in range(4):
            if state["mode"] != "stepping":
                break
            app.tick()
            state = app.match_view.state["playtest_clock"]
        assert state["mode"] == "paused"
        assert (state["decision_ticks"], state["control_ticks"], state["physics_steps"]) == (
            2, 3, app.decimation * 3,
        )
        assert pilot.polls == 4
        assert state["recorded"]
        assert state["stop_reason"] == "step_completed"
        assert app.runner.frame_count == 3
        resumed = issue(app, "resume")
        assert resumed["mode"] == "running"
        assert resumed["physics_steps"] == app.decimation * 4
    finally:
        app.stop()


def test_pause_services_reload_without_applying_prepared_decisions(t2_asset):
    pilot = ThrottledPilot()
    app = Workbench(t2_asset, WorkbenchConfig(playtest=True, team_policies={1: lambda _: pilot}))
    try:
        issue(app, "pause")
        issue(app, "step", "decision")
        events = [True, False, False]
        app.set_playtest_reload(lambda: events.pop(0))
        app.tick()
        assert app.scene.sim_time == 0
        assert pilot.polls == 1
        issue(app, "step", "control")
        assert app.scene.sim_time == 0
        assert pilot.polls == 2
    finally:
        app.stop()


def test_event_step_reports_referee_and_returns_at_bounded_horizon(t2_asset, monkeypatch):
    import workbench.playtest_clock as clock_module

    app = Workbench(t2_asset, WorkbenchConfig(playtest=True))
    try:
        issue(app, "pause")
        app.scene.place_ball((0, app.field_width / 2 + 1, .11))
        state = issue(app, "step", "event")
        assert state["mode"] == "paused"
        assert state["stop_reason"] == "event"
        assert state["last_event"]["events"][0]["call"]["kind"] == "out"

        monkeypatch.setattr(clock_module, "STEP_HORIZON_S", app.dt_s * 2 - 1e-10)
        state = issue(app, "step", "event")
        assert state["mode"] == "stepping"
        start = state["physics_steps"] - app.decimation
        app.tick()
        state = app.match_view.state["playtest_clock"]
        assert state["mode"] == "paused"
        assert state["stop_reason"] == "event_timeout"
        assert state["physics_steps"] == start + app.decimation * 2
    finally:
        app.stop()


def test_match_finish_freezes_and_records_even_before_control_frame_end(t2_asset, tmp_path):
    app = Workbench(t2_asset, WorkbenchConfig(
        playtest=True, duration_s=.001, record=tmp_path / "match",
    ))
    try:
        app.tick()
        final = app.match_view.state["playtest_clock"]
        assert final["mode"] == "paused"
        assert final["stop_reason"] == "match_finished"
        assert final["physics_steps"] == app.runner.frame_count == 1
        assert final["recorded"]
        assert not app.playtest_clock.command("resume").accepted
        assert not app.playtest_clock.command("step", "physics").accepted
        app.tick()
        assert app.match_view.state["playtest_clock"] == final
    finally:
        app.stop()


def test_local_authorized_http_clock_ack_and_read_only_player_surface(t2_asset):
    stop = Event()
    app = Workbench(t2_asset, WorkbenchConfig(playtest=True))
    url = app.start()
    token = app.match_view.token

    def run():
        while not stop.wait(.002):
            app.tick()

    thread = Thread(target=run)
    thread.start()
    try:
        def fetch(path, action=None, *, authorized=True):
            headers = {"Authorization": f"Bearer {token}"} if authorized else {}
            if action is not None:
                headers["Content-Type"] = "application/json"
            data = None if action is None else json.dumps(action).encode()
            with urlopen(Request(url + path, headers=headers, data=data), timeout=5) as response:
                return json.load(response)

        assert fetch("api/config")["ws_url"] is None
        for path, action, authorized, code in (
            ("api/playtest/clock", None, False, 403),
            ("api/playtest/clock", {"action": "pause"}, False, 403),
            ("api/playtest/clock", {"action": "step", "unit": "bad"}, True, 400),
            ("api/game/player", None, True, 404),
            ("api/player-ready", {}, True, 404),
        ):
            with pytest.raises(HTTPError) as exc:
                fetch(path, action, authorized=authorized)
            assert exc.value.code == code
        paused = fetch("api/playtest/clock", {"action": "pause"})
        assert paused["mode"] == "paused"
        assert fetch("api/match/state", authorized=False)["paused"]
        assert fetch("api/playtest/clock")["physics_steps"] == paused["physics_steps"]
        stepped = fetch("api/playtest/clock", {"action": "step", "unit": "physics"})
        assert stepped["mode"] == "paused"
        assert stepped["physics_steps"] == paused["physics_steps"] + 1
    finally:
        stop.set()
        thread.join(5)
        app.stop()
