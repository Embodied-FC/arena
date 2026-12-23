"""Exercise the official Rust controller with Arena's real MuJoCo match loop."""

import json
import math
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from robocup_core.contracts import AdminCommand, AdminVerb, MatchPhase, WorldPose
from workbench import Workbench, WorkbenchConfig
from workbench.official_gc import DEFAULT_GC_BINARY, OfficialGCUnavailable


@pytest.fixture
def match(t2_hardware_asset):
    if not DEFAULT_GC_BINARY.is_file():
        pytest.skip("build gc/target/release/arena-gc for integration tests")
    wb = Workbench(t2_hardware_asset, WorkbenchConfig(official_gc=True, duration_s=4, record_analysis=True))
    url = wb.start()
    origin = url.rstrip("/")
    token = wb.console.official_gc_url.split("#", 1)[1]

    def request(action=None, **params):
        return urlopen(Request(
            url + ("api/gc/state" if action is None else "api/gc/action"),
            data=None if action is None else json.dumps({"action": action, **params}).encode(),
            headers={
                "Authorization": f"Bearer {token}", "Content-Type": "application/json", "Origin": origin,
            },
        ), timeout=5)

    with ThreadPoolExecutor(max_workers=1) as pool:
        def act(action, **params):
            future = pool.submit(request, action, **params)
            deadline = time.monotonic() + 3
            while not future.done() and time.monotonic() < deadline:
                wb.tick()
                time.sleep(0.003)
            with future.result(timeout=1) as response:
                return json.load(response)

        try:
            yield wb, act, request
        finally:
            wb.stop()


def playing(wb, act):
    assert act("ready")["state"]["state"] == "ready"
    assert wb.engine.can_act("blue_1")
    assert act("set")["state"]["state"] == "set"
    assert not wb.engine.can_act("blue_1")
    state = act("play")["state"]
    assert state["state"] == "playing"
    assert state["set_play"] == "kickoff" and state["kicking_team"] == 1
    assert wb.engine.phase is MatchPhase.PLAY
    assert wb.engine.set_play_team == 0


def touch_ball(wb, seat, *, direction=1):
    position = wb.scene.ball_position()
    assert position is not None
    x, y, _ = position
    yaw = 0 if direction > 0 else math.pi
    home = wb.scene.robot_pose(seat)
    plant = wb.scene.plant(seat)
    touch_count = wb._touch.touch_count
    plant.referee_reset(WorldPose(x - direction * 0.06, y, yaw))
    try:
        wb.tick()
        assert wb._touch.touch_count > touch_count
        assert wb._touch.last is not None and wb._touch.last[0] == seat
    finally:
        plant.referee_reset(home)


def take_restart(wb, seat="blue_1", *, direction=1):
    # Produce a genuine MuJoCo contact at the restart point, then prescribe
    # the rolling speed so the fixture does not depend on a learned kick.
    touch_ball(wb, seat, direction=direction)
    wb.scene.place_ball(wb.scene.ball_position(), velocity=(3.0 * direction, 0.0, 0.0))
    for _ in range(4):
        wb.tick()
        if wb.engine.set_play == "none":
            break
    assert wb.engine.set_play == "none"


def test_physics_out_changes_official_restart_and_crossing_with_unknown_touch_is_reviewed(match):
    wb, act, request = match
    with request() as response:
        assert json.load(response)["state"]["state"] == "initial"
    assert not wb.engine.apply_admin(AdminCommand(
        AdminVerb.REFEREE, {"action": "score", "team": 0}, issuer="auto_referee",
    ))
    with pytest.raises(HTTPError) as illegal:
        act("play")
    assert illegal.value.code == 409
    playing(wb, act)
    take_restart(wb)

    line = wb.field_width / 2
    wb.scene.place_ball((0.15, line - 0.05, 0.11), velocity=(0.0, 15.0, 0.0))
    call = wb.tick().referee_call
    assert call and call.kind == "out" and call.restart_team == 1
    with request() as response:
        state = json.load(response)["state"]
    assert state["state"] == "playing" and state["stopped"]
    assert state["set_play"] == "throw_in" and state["kicking_team"] == 2
    assert wb.scene.ball_position()[1] == pytest.approx(line)
    assert not wb.engine.can_act("red_1")
    assert wb.engine.referee_notices[-1].detail == "touch_line"
    frozen = wb.scene.sim_time
    wb.tick()
    assert wb.scene.sim_time == frozen

    assert not act("resume")["state"]["stopped"]
    act("finish_set_play")
    wb.scene.place_ball((0.35, line + 0.20, 0.11))
    wb.tick()
    with request() as response:
        snapshot = json.load(response)
    assert snapshot["pending_out"]["restart_team"] is None
    assert "resume" not in {a["op"] for a in snapshot["actions"]}
    with pytest.raises(HTTPError) as resume:
        act("resume")
    assert resume.value.code == 409
    snapshot = act("restart", team=1, kind="throw_in")
    assert snapshot["pending_out"] is None
    assert snapshot["state"]["kicking_team"] == 1
    assert wb.scene.ball_position()[1] == pytest.approx(line)


def test_official_penalty_removal_and_release_preserve_sideline_reentry(match):
    wb, act, _ = match
    playing(wb, act)
    before = wb.scene.plant("blue_1").reset_count
    penalized = act("penalize", team=1, player=1, call="leaving_the_field")["state"]["teams"][0]["players"][0]
    assert penalized["penalty"] == "leaving_the_field" and not penalized["can_act"]
    assert penalized["penalty_seconds"] is None
    assert not wb.engine.can_act("blue_1") and wb.engine.can_act("red_1")
    assert wb.engine.referee_notices[-1].kind == "penalize"
    assert wb.scene.robot_pose("blue_1").y > wb.field_width / 2
    assert wb.scene.plant("blue_1").reset_count == before + 1
    timed = act("unpenalize", team=1, player=1)["state"]["teams"][0]["players"][0]
    assert timed["penalty_seconds"] > 0
    released = act("unpenalize", team=1, player=1, force=True)["state"]["teams"][0]["players"][0]
    assert released["penalty"] is None and released["can_act"]
    assert wb.engine.can_act("blue_1")
    assert wb.engine.referee_notices[-1].kind == "unpenalize"
    assert wb.scene.robot_pose("blue_1").y > wb.field_width / 2
    assert wb.scene.plant("blue_1").reset_count == before + 1


def test_last_physics_frame_can_score_and_halftime_swaps_sides(match):
    wb, act, request = match
    playing(wb, act)
    assert wb.official_gc is not None
    take_restart(wb)
    # In a 1v1 the kickoff taker must touch the ball outside the centre circle.
    outside_circle = wb.view_dimensions.circle_radius + wb._referee.field.ball_radius + 0.15
    wb.scene.place_ball((outside_circle, 0.0, 0.11))
    touch_ball(wb, "blue_1")
    for _ in range(math.ceil(wb.config.duration_s / wb.dt_s)):
        if wb.official_gc.status()["state"]["primary_seconds"] <= wb.dt_s:
            break
        wb.tick()
    assert 0 < wb.official_gc.status()["state"]["primary_seconds"] <= wb.dt_s
    # It takes this frame to pass the entire ball over the goal line.
    wb.scene.place_ball((wb.field_length / 2, 0.0, 0.11), velocity=(15.0, 0.0, 0.0))
    report = wb.tick()
    assert report.referee_call and report.referee_call.kind == "goal"
    assert report.score == (1, 0)
    snapshot = wb.official_gc.status()
    assert snapshot["state"]["teams"][0]["score"] == 1
    assert any(event["kind"] == "goal" for event in snapshot["events"])
    if snapshot["state"]["state"] != "finished":
        act("finish")
    snapshot = act("switch_half")
    assert snapshot["state"]["phase"] == "second_half"
    assert snapshot["state"]["teams"][0]["defends"] == "right"
    assert snapshot["state"]["kicking_team"] == 2
    assert snapshot["state"]["primary_seconds"] == pytest.approx(4)
    assert wb.scene.robot_pose("blue_1").x > 0.0
    with request() as response:
        assert json.load(response)["state"]["teams"][0]["score"] == 1


def test_tactical_recording_retains_both_halves_on_a_continuous_timeline(match):
    wb, act, _ = match
    playing(wb, act)
    take_restart(wb)
    wb.run_for(.6, realtime=False)
    act("finish")
    assert act("switch_half")["state"]["phase"] == "second_half"
    assert act("ready")["state"]["state"] == "ready"
    assert act("set")["state"]["state"] == "set"
    assert act("play")["state"]["state"] == "playing"
    wb.run_for(.2, realtime=False)

    url = wb.console.official_gc_url.split("/gc/", 1)[0] + "/api/referee/analysis"
    request = Request(url, headers={"Authorization": f"Bearer {wb.match_view.token}"})
    with urlopen(request, timeout=5) as response:
        frames = json.load(response)["frames"]
    first = [frame for frame in frames if frame["half"] == 1]
    second = [frame for frame in frames if frame["half"] == 2]
    assert len(first) >= 3 and len(second) >= 2
    assert all(a["t"] < b["t"] for a, b in zip(frames, frames[1:]))
    assert second[0]["clock_s"] < first[-1]["clock_s"]
    assert second[0]["t"] > first[-1]["t"]
    assert {frame["blue_defends"] for frame in first} == {"left"}
    assert {frame["blue_defends"] for frame in second} == {"right"}


def test_direct_kickoff_goal_crossing_holds_for_review_after_ball_free(match):
    wb, act, _ = match
    playing(wb, act)
    take_restart(wb)
    wb.scene.place_ball((wb.field_length / 2, 0.0, 0.11), velocity=(15.0, 0.0, 0.0))
    assert wb.tick().referee_call.kind == "goal"
    assert wb.engine.score == (0, 0)
    status = wb.official_gc.status()
    assert status["state"]["stopped"] and status["pending_out"]["kind"] == "goal"
    assert status["events"][-1]["kind"] == "physics_review"
    assert "outside the centre circle" in status["events"][-1]["reason"]


def test_direct_shot_from_indirect_restart_awards_goal_kick_without_score(match):
    wb, act, _ = match
    playing(wb, act)
    take_restart(wb)
    act("restart", team=2, kind="indirect_free_kick")
    act("resume")
    take_restart(wb, "red_1", direction=-1)
    wb.scene.place_ball((-wb.field_length / 2, 0.0, 0.11), velocity=(-15.0, 0.0, 0.0))
    assert wb.tick().referee_call.kind == "goal"
    assert wb.engine.score == (0, 0)
    status = wb.official_gc.status()
    assert status["pending_out"] is None
    assert status["state"]["stopped"] and status["state"]["set_play"] == "goal_kick"
    assert status["state"]["kicking_team"] == 1
    assert status["events"][-1]["restart"] == "goal_kick"


def test_missing_controller_reports_unavailable_and_dead_controller_freezes_match(match):
    wb, act, request = match
    playing(wb, act)
    assert wb.official_gc is not None
    child = wb.official_gc._transport.process
    child.kill()
    child.wait(timeout=2)
    wb.tick()
    assert wb.engine.paused and not wb.engine.can_act("blue_1")
    frozen = wb.scene.sim_time
    wb.tick()
    assert wb.scene.sim_time == frozen
    with pytest.raises(HTTPError) as failure:
        request()
    assert failure.value.code == 503
    with pytest.raises(OfficialGCUnavailable):
        wb.official_gc.status()
