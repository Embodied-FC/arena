"""Exercise live debugger boundaries against the real MuJoCo MatchHost."""

from __future__ import annotations

import json
import os
from threading import Event, Thread
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import numpy as np
import pytest

os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
pytest.importorskip("mujoco")

from efc_arena.server import MatchHost, MatchConfig
from efc_arena.server.app import DEFAULT_ROBOTS
from tests.core.match_helpers import bind_ready_hardware


def debug_match(asset, *, start=True, **config):
    names = frozenset(robot.robot_id for robot in DEFAULT_ROBOTS)
    app = MatchHost(asset, MatchConfig(
        debug_clock=True, hardware_only=True, external_robots=names, **config,
    ))
    for name in names:
        app.external_status[name] = lambda: "ready"
        app.external_motion[name] = app.external_sensors[name] = lambda: None
        app.external_telemetry[name] = lambda: 1
    if start:
        app.start_hardware_match()
    return app


def issue(app, action, unit=None):
    assert app.debug_clock.command(action, unit).accepted
    app.tick()
    return app.debug_clock.snapshot()


def publish(app, **payload):
    collector = app.debug_telemetry
    packet = collector.hardware_state("blue_1")
    del packet["robot_id"]
    return collector.submit_hardware("blue_1", packet | payload)


def test_pause_and_independent_physics_control_and_graph_boundaries(fixture_robot_asset, tmp_path):
    app = debug_match(fixture_robot_asset, record=tmp_path / "match", record_analysis=True)
    try:
        assert issue(app, "pause")["mode"] == "paused"
        calls = []
        app.external_motion["blue_1"] = lambda: calls.append(app.scene.sim_time)
        first_control = issue(app, "step", "control")
        assert (first_control["decision_ticks"], first_control["control_ticks"], first_control["physics_steps"]) == (
            0, 1, 0,
        )
        first_physics = issue(app, "step", "physics")
        assert (first_physics["decision_ticks"], first_physics["control_ticks"], first_physics["physics_steps"]) == (
            0, 1, 1,
        )
        assert first_physics["sim_time_s"] == pytest.approx(app.scene.model.opt.timestep)
        assert first_physics["match_time_s"] == pytest.approx(first_physics["sim_time_s"])
        assert not first_physics["recorded"]

        world = [x.copy() for x in (app.scene.data.qpos, app.scene.data.qvel, app.scene.data.ctrl)]
        for _ in range(5):
            app.tick()
        assert app.match_view.state["playtest_clock"] == first_physics
        assert calls == [0.0]
        for old, current in zip(world, (app.scene.data.qpos, app.scene.data.qvel, app.scene.data.ctrl)):
            np.testing.assert_array_equal(old, current)

        state = issue(app, "step", "decision")
        assert state["mode"] == "stepping"
        publish(app, decision={"seq": 3, "intent": "sampled_externally"})
        app.tick()
        stopped = app.match_view.state["playtest_clock"]
        assert stopped["physics_steps"] == state["physics_steps"]
        state = stopped
        assert state["mode"] == "paused"
        assert state["decision_ticks"] == 1
        assert state["stop_reason"] == "step_completed"
        row = app.match_view.snapshot[1]["blue_1"]
        assert row["decision_signal"] == {
            "seq": 3, "sim_time_s": state["sim_time_s"], "generation": app.engine.generation,
        }
        assert "sampled_externally" not in json.dumps(row)
        resumed = issue(app, "resume")
        assert resumed["mode"] == "running"
        assert resumed["physics_steps"] - state["physics_steps"] == app.decimation - 1
        app.tick()
        assert app.debug_clock.physics_steps == resumed["physics_steps"] + app.decimation
        frames = json.loads(app.match_view.analysis.response(compressed=False))["frames"]
        assert frames[0]["t"] == 0.0
    finally:
        app.stop()


def test_continuous_debug_play_uses_the_ordinary_control_clock_and_physics(fixture_robot_asset):
    def run(*, debug):
        app = MatchHost(fixture_robot_asset, MatchConfig(debug_clock=debug))
        control = []
        try:
            bind_ready_hardware(app)
            app.external_motion["blue_1"] = lambda: control.append((
                app.scene.sim_time, app.engine.clock_s, app.engine.can_act("blue_1"),
            ))
            app.start_hardware_match()
            for _ in range(6):
                app.tick()
            if debug:
                assert app.debug_clock.control_ticks == 6
                assert app.debug_clock.physics_steps == 6 * app.decimation
            return control, app.scene.data.qpos.copy()
        finally:
            app.stop()

    plain_control, plain_pose = run(debug=False)
    debug_control, debug_pose = run(debug=True)
    assert debug_control == plain_control
    np.testing.assert_array_equal(debug_pose, plain_pose)


def test_steps_require_start_and_a_current_robot_binding(fixture_robot_asset):
    from efc_arena.integrations.debug_telemetry import TelemetryError

    app = debug_match(fixture_robot_asset, start=False)
    try:
        issue(app, "pause")
        assert app.debug_clock.command("step", "decision").reason == "hardware_start_pending"
        app.start_hardware_match()
        publish(app, decision={"seq": 1, "intent": "old_connection"})
        app.external_telemetry["blue_1"] = lambda: 2
        assert issue(app, "step", "decision")["decision_ticks"] == 0
        with pytest.raises(TelemetryError, match="stale_telemetry"):
            publish(app, connection=1, decision={"seq": 2})
        publish(app, decision={"seq": 1, "intent": "new_connection"})
        app.tick()
        assert app.debug_clock.mode == "paused"
        assert app.match_view.snapshot[1]["blue_1"]["decision_signal"]["seq"] == 1
        assert issue(app, "step", "decision")["mode"] == "stepping"
        publish(app, decision={"seq": 1, "intent": "duplicate"})
        app.tick()
        assert app.debug_clock.mode == "stepping"
        assert app.debug_clock.snapshot()["decision_ticks"] == 1
    finally:
        app.stop()


def test_robot_can_report_at_the_sensor_boundary_before_the_control_frame_finishes(fixture_robot_asset):
    app = debug_match(fixture_robot_asset)
    try:
        issue(app, "pause")

        def report_from_sensor():
            # The external sender may run as soon as the sensor worker queues a
            # new observation, before the enclosing MatchHost.tick returns.
            publish(app, sim_time=app.scene.sim_time, decision={"seq": 1, "intent": "next_sensor"})

        app.external_sensors["blue_1"] = report_from_sensor
        state = issue(app, "step", "decision")
        assert state["mode"] == "paused"
        assert state["physics_steps"] == state["decision_ticks"] == 1
        assert app.match_view.snapshot[1]["blue_1"]["decision_signal"]["sim_time_s"] == app.scene.sim_time
    finally:
        app.stop()


def test_event_step_reports_referee_and_returns_at_bounded_horizon(fixture_robot_asset, monkeypatch):
    import efc_arena.server.debug_clock as clock_module

    app = debug_match(fixture_robot_asset)
    try:
        issue(app, "pause")
        app.scene.place_ball((0, app.field_width / 2 + 1, .11))
        state = issue(app, "step", "event")
        assert state["mode"] == "paused"
        assert state["stop_reason"] == "event"
        assert state["last_event"]["events"][0]["call"]["kind"] == "out"

        assert app.debug_clock.command("step", "event").accepted
        receipt = {"terminal": True, "seq": 5, "skill": "shoot", "phase": "finished", "reason": "done"}
        publish(app, outcome={"receipt": receipt})
        app.tick()
        event = app.match_view.state["playtest_clock"]["last_event"]["events"][-1]
        assert event == {"kind": "skill_outcome", "robot_id": "blue_1", "skill": "shoot",
                         "phase": "finished", "reason": "done"}
        monkeypatch.setattr(clock_module, "STEP_HORIZON_S", app.dt_s * 2 - 1e-10)
        state = issue(app, "step", "event")
        assert state["mode"] == "stepping"
        publish(app, outcome={"receipt": receipt})
        start = state["physics_steps"] - app.decimation
        app.tick()
        state = app.match_view.state["playtest_clock"]
        assert state["mode"] == "paused"
        assert state["stop_reason"] == "event_timeout"
        assert state["physics_steps"] == start + app.decimation * 2
    finally:
        app.stop()


def test_match_finish_freezes_and_records_even_before_control_frame_end(fixture_robot_asset, tmp_path):
    app = debug_match(fixture_robot_asset, duration_s=.001, record=tmp_path / "match")
    try:
        app.tick()
        final = app.match_view.state["playtest_clock"]
        assert final["mode"] == "paused"
        assert final["stop_reason"] == "match_finished"
        assert final["physics_steps"] == app.runner.frame_count == 1
        assert final["sim_time_s"] == pytest.approx(.001)
        assert final["match_time_s"] == pytest.approx(.001)
        assert final["recorded"]
        assert not app.debug_clock.command("resume").accepted
        assert not app.debug_clock.command("step", "physics").accepted
        app.tick()
        assert app.match_view.state["playtest_clock"] == final
    finally:
        app.stop()


@pytest.mark.parametrize(("duration", "goal"), ((.035, True), (.025, False)))
def test_playtest_judges_only_physics_before_the_deadline(fixture_robot_asset, duration, goal):
    app = debug_match(fixture_robot_asset, duration_s=duration)
    try:
        app.tick()
        step_s = app.scene.model.opt.timestep
        app.scene.place_ball((app.field_length / 2, 0.40, 0.11), velocity=(15.0, 0.0, 0.0))
        report = app.tick()
        final = app.debug_clock.snapshot()
        assert final["stop_reason"] == "match_finished"
        assert final["sim_time_s"] == pytest.approx(duration)
        assert final["match_time_s"] == pytest.approx(duration)
        assert app.scene.model.opt.timestep == step_s
        assert report.score == ((1, 0) if goal else (0, 0))
        if goal:
            assert report.referee_call and report.referee_call.kind == "goal"
            assert [event["kind"] for event in final["last_event"]["events"]][:2] == [
                "referee", "match_state",
            ]
        else:
            assert report.referee_call is None
    finally:
        app.stop()


def test_game_controller_death_freezes_a_partially_advanced_frame(fixture_robot_asset):
    app = debug_match(fixture_robot_asset)
    try:
        issue(app, "pause")
        prepared = issue(app, "step", "physics")
        assert prepared["physics_steps"] == prepared["control_ticks"] == 1

        process = app.engine._gc.transport.process
        process.kill()
        process.wait(timeout=2)
        report = app.tick()
        state = app.match_view.state["playtest_clock"]
        assert state["mode"] == "paused"
        assert state["stop_reason"] == "official_game_controller_unavailable"
        assert not any(report.can_act.values())
        assert app.debug_clock.command("resume").reason == state["stop_reason"]
        assert app.debug_clock.command("step", "physics").reason == state["stop_reason"]
        app.tick()
        assert app.match_view.state["playtest_clock"] == state
        assert app.scene.sim_time == prepared["sim_time_s"]
        assert app.engine.clock_s == pytest.approx(prepared["sim_time_s"])
    finally:
        app.stop()


def test_local_authorized_http_clock_ack_and_read_only_watch_surface(fixture_robot_asset):
    stop = Event()
    app = debug_match(fixture_robot_asset)
    url = app.start()
    token = app.match_view.token
    watch = urlsplit(app.console.watch_access_url).fragment
    robot = app.debug_telemetry.hardware_credentials(url)["robots"]["blue_1"]["token"]

    def run():
        while not stop.wait(.002):
            app.tick()

    thread = Thread(target=run)
    thread.start()
    try:
        def fetch(path, action=None, *, authorization=token):
            headers = {"Authorization": f"Bearer {authorization}"} if authorization else {}
            if action is not None:
                headers["Content-Type"] = "application/json"
            data = None if action is None else json.dumps(action).encode()
            with urlopen(Request(url + path, headers=headers, data=data), timeout=5) as response:
                return json.load(response)

        for path, action, authorization, code in (
            ("api/config", None, token, 404),
            ("api/playtest/clock", None, watch, 403),
            ("api/playtest/clock", {"action": "pause"}, robot, 403),
            ("api/playtest/clock", {"action": "step", "unit": "bad"}, token, 400),
            ("api/match/state", None, None, 403),
            ("api/debug/telemetry", None, watch, 403),
            ("api/game/player", None, token, 404),
            ("api/player-ready", {}, token, 404),
        ):
            with pytest.raises(HTTPError) as exc:
                fetch(path, action, authorization=authorization)
            assert exc.value.code == code
        paused = fetch("api/playtest/clock", {"action": "pause"})
        assert paused["mode"] == "paused"
        public = fetch("api/match/state", authorization=watch)
        assert public["paused"] and "inspection" not in public
        assert fetch("api/playtest/clock")["physics_steps"] == paused["physics_steps"]
        binding = fetch("api/debug/telemetry", authorization=robot)
        del binding["robot_id"]
        report = {"decision": {"seq": 1, "intent": "trace"}, "outcome": {"receipt": {
            "terminal": True, "seq": 4, "skill": "shoot", "phase": "finished", "reason": "private receipt",
        }}}
        assert fetch("api/debug/telemetry", binding | report, authorization=robot)["accepted"]
        stepped = fetch("api/playtest/clock", {"action": "step", "unit": "physics"})
        assert stepped["mode"] == "paused"
        assert stepped["physics_steps"] == paused["physics_steps"] + 1
        row = fetch("api/match/state")["inspection"]["blue_1"]
        assert row["decision_signal"]["seq"] == 1 and "trace" not in json.dumps(row)
        assert fetch("api/playtest/clock")["last_event"]["events"][0]["reason"] == "private receipt"
        public = fetch("api/match/state", authorization=watch)
        assert "trace" not in json.dumps(public)
        assert public["playtest_clock"]["last_event"] is None
    finally:
        stop.set()
        thread.join(5)
        app.stop()
