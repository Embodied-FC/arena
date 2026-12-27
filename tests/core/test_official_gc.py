"""Exercise the official Rust controller with Arena's real MuJoCo match loop."""

import json
import math
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from efc_arena.core.arena.game_controller import official_gc_packet, parse_gc_packet
from efc_arena.core.arena.replay import load_bundle
from efc_arena.core.contracts import AdminCommand, AdminVerb, MatchPhase, WorldPose
from efc_arena.server import MatchHost, MatchConfig
from efc_arena.server.app import robots_for_match
from efc_arena.integrations.official_gc import DEFAULT_GC_BINARY, OfficialGCUnavailable
from tests.core.match_helpers import bind_ready_hardware, take_restart, touch_ball


@pytest.fixture
def match(fixture_robot_asset):
    with running_match(fixture_robot_asset) as match:
        yield match


@contextmanager
def running_match(asset, *, bind=True, make_match=None, **config):
    if not DEFAULT_GC_BINARY.is_file():
        pytest.skip("build gc/target/release/arena-gc for integration tests")
    options = {"official_gc": True, "duration_s": 4, "record_analysis": True, **config}
    if make_match is not None:
        wb = make_match(asset, **options)
    else:
        options.setdefault("robots", robots_for_match(1))
        options.setdefault("external_robots", frozenset(robot.robot_id for robot in options["robots"]))
        wb = MatchHost(asset, MatchConfig(hardware_only=True, **options))
    if bind:
        bind_ready_hardware(wb)
        wb.start_hardware_match()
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
    assert wb.engine.can_act("blue_1") and wb.engine.can_act("red_1")
    assert act("set")["state"]["state"] == "set"
    assert not wb.engine.can_act("blue_1")
    state = act("play")["state"]
    assert state["state"] == "playing"
    assert state["set_play"] == "kickoff" and state["kicking_team"] == 1
    assert wb.engine.phase is MatchPhase.PLAY
    assert wb.engine.set_play_team == 0
    assert wb.engine.can_act("blue_1") and not wb.engine.can_act("red_1")
    assert [team["players"][0]["can_act"] for team in state["teams"]] == [True, False]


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
    take_restart(wb)
    before = wb.scene.plant("blue_1").reset_count
    penalized = act("penalize", team=1, player=1, call="leaving_the_field")["state"]["teams"][0]["players"][0]
    assert penalized["robot_id"] == "blue_1"
    assert penalized["penalty"] == "leaving_the_field" and not penalized["can_act"]
    assert penalized["penalty_seconds"] is None
    assert not wb.engine.can_act("blue_1") and wb.engine.can_act("red_1")
    assert wb.engine.referee_notices[-1].kind == "penalize"
    assert wb.engine.referee_notices[-1].robot_id == "blue_1"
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


def test_official_external_robot_placement_and_restart_evidence(fixture_robot_asset):
    check_official_external_robot_placement_and_restart_evidence(fixture_robot_asset, hardware_only=True)


def check_official_external_robot_placement_and_restart_evidence(asset, *, hardware_only, make_match=None):
    external = frozenset(("blue_1", "red_1") if hardware_only else ("blue_1",))
    with running_match(
        asset, bind=False, make_match=make_match, external_robots=external,
        gc_team_numbers=(118, 117), field_length=8., field_width=6.,
    ) as (wb, act, _):
        assert set(wb.gateways) == {"blue_1", "red_1"} - external
        assert [team["id"] for team in wb.engine.gc_state["teams"]] == [118, 117]
        assert wb.engine.gc_state["kicking_team"] == 118
        assert "robot_id" not in wb.engine.gc_state["teams"][0]["players"][0]
        packet = parse_gc_packet(official_gc_packet(wb.engine.gc_state, 7))
        assert packet.packet_number == 7
        assert packet.kicking_team == 118
        assert tuple(team.team_number for team in packet.teams) == (118, 117)

        # A robot reporting readiness still needs its motion and sensor callbacks.
        connected = dict.fromkeys(external, "ready")
        for robot_id in external:
            wb.external_status[robot_id] = lambda robot_id=robot_id: connected[robot_id]
            wb.external_motion[robot_id] = lambda: None
        with pytest.raises(HTTPError) as missing:
            act("ready")
        assert missing.value.code == 409
        assert wb.engine.phase is MatchPhase.INITIAL and wb.scene.sim_time == 0

        for robot_id in external:
            wb.external_sensors[robot_id] = lambda: None
        if hardware_only:
            with pytest.raises(HTTPError) as unarmed:
                act("ready")
            assert unarmed.value.code == 409
            wb.start_hardware_match()
            assert wb.engine.phase is MatchPhase.INITIAL
        snapshot = act("ready")
        positions = snapshot["ready_positions"]["presets"]["1"]
        for player in positions:
            if player["team"] == 1:
                player.update(x=-1.7, y=0.3, yaw=0.0)
        act("set_ready_positions", team=1, positions=positions)
        act("apply_ready_positions", team=1)
        assert wb.scene.robot_pose("blue_1").x == pytest.approx(-1.7, abs=.05)
        act("set")
        connected["blue_1"] = "disconnected"
        with pytest.raises(HTTPError) as disconnected:
            act("play")
        assert disconnected.value.code == 409
        connected["blue_1"] = "ready"
        act("play")
        take_restart(wb)

        act("restart", team=1, kind="direct_free_kick")
        act("resume")
        recovering = True
        wb.external_get_up["blue_1"] = lambda: recovering
        touch_ball(wb, "blue_1")
        wb.scene.place_ball(wb.scene.ball_position(), velocity=(3.0, 0.0, 0.0))
        wb.run_for(wb.dt_s * 4, realtime=False)
        assert wb.engine.set_play == "direct_free_kick"

        recovering = False
        act("finish_set_play")
        act("restart", team=1, kind="direct_free_kick")
        act("resume")
        take_restart(wb)
        act("penalize", team=1, player=1, call="leaving_the_field")
        assert not wb.engine.can_act("blue_1")
        assert wb.scene.robot_pose("blue_1").y > wb.field_width / 2
        assert wb.engine.gc_state["teams"][0]["players"][0]["penalty"] == "leaving_the_field"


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
    # It takes this frame to pass the entire ball over the goal line. Aim
    # past the unpowered defender, whose body can block the center lane.
    wb.scene.place_ball((wb.field_length / 2, 0.40, 0.11), velocity=(15.0, 0.0, 0.0))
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


@pytest.mark.parametrize("official_gc", (False, True), ids=("automatic", "console"))
@pytest.mark.parametrize(
    ("duration", "shoot_at", "speed", "goal"),
    ((4.0, 3.96, 15.0, True), (4.0, 3.98, 15.0, True),
     (4.0, 3.98, 3.0, False), (3.985, 3.98, 15.0, False)),
    ids=("40ms", "20ms", "incomplete-crossing", "crosses-after-deadline"),
)
@pytest.mark.parametrize("pitch", ("beijing2026", "stadium"))
def test_5v5_goal_must_cross_before_half_ends(fixture_robot_asset, pitch, official_gc, duration, shoot_at, speed, goal):
    robots = robots_for_match(5, pitch="beijing2026")
    ids = frozenset(robot.robot_id for robot in robots)
    wb = MatchHost(fixture_robot_asset, MatchConfig(
        robots=robots, pitch=pitch, duration_s=duration, official_gc=official_gc,
        hardware_only=True, external_robots=ids, gc_team_numbers=(117, 118),
    ))
    try:
        for robot_id in ids:
            wb.external_motion[robot_id] = lambda: None
            wb.external_sensors[robot_id] = lambda: None
            wb.external_status[robot_id] = lambda: "ready"
        wb.start_hardware_match()
        if official_gc:
            # Run the same operator commands synchronously on the match thread.
            for action in ("ready", "set", "play"):
                wb.official_gc._apply(action)
        assert wb.scene.ball_position()[:2] == (0., 0.)
        assert wb.engine.set_play == "kickoff"
        touch_ball(wb, "blue_5")
        circle = wb.view_dimensions.circle_radius
        wb.scene.place_ball((circle + 0.40, 1.50, 0.11))
        touch_ball(wb, "blue_4")
        assert wb.engine.phase is MatchPhase.PLAY
        assert wb.engine.set_play == "none"
        assert [team["id"] for team in wb.engine.gc_state["teams"]] == [117, 118]

        while wb.engine.clock_s < shoot_at - 1e-9:
            wb.tick()
        assert wb.engine.clock_s == pytest.approx(shoot_at)
        before = wb.scene.sim_time
        wb.scene.place_ball((11.0, 0.45, 0.11), velocity=(speed, 0.0, 0.0))
        report = wb.tick()
        assert report.sim_time - before == pytest.approx(min(wb.dt_s, duration - shoot_at))
        if goal:
            assert report.referee_call and report.referee_call.kind == "goal"
            assert report.referee_call.ball[0] - 0.11 > 11.0
        else:
            assert report.referee_call is None
            assert wb.scene.ball_position()[0] - 0.11 < 11.0
        assert report.score == ((1, 0) if goal else (0, 0))

        if duration - shoot_at > wb.dt_s + 1e-9:
            assert report.phase is not MatchPhase.FINISHED
            assert wb.engine.clock_s == pytest.approx(shoot_at + wb.dt_s)
            report = wb.tick()
        assert report.phase is MatchPhase.FINISHED
        assert wb.engine.clock_s == pytest.approx(duration)
        assert wb.tick().sim_time == report.sim_time
        assert wb.engine.score == ((1, 0) if goal else (0, 0))
    finally:
        wb.stop()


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


def test_direct_kickoff_goal_crossing_awards_goal_kick_after_ball_free(match):
    wb, act, _ = match
    playing(wb, act)
    take_restart(wb)
    wb.scene.place_ball((wb.field_length / 2, 0.0, 0.11), velocity=(15.0, 0.0, 0.0))
    call = wb.tick().referee_call
    assert (call.kind, call.restart, call.restart_team) == ("out", "goal_kick", 1)
    assert wb.engine.score == (0, 0)
    status = wb.official_gc.status()
    assert status["state"]["stopped"] and status["pending_out"] is None
    assert status["state"]["set_play"] == "goal_kick" and status["state"]["kicking_team"] == 2
    assert "outside the centre circle" in status["events"][-1]["detail"]


def test_direct_shot_from_indirect_restart_awards_goal_kick_without_score(match):
    wb, act, _ = match
    playing(wb, act)
    take_restart(wb)
    act("restart", team=2, kind="indirect_free_kick")
    act("resume")
    assert wb.engine.can_act("red_1") and not wb.engine.can_act("blue_1")
    take_restart(wb, "red_1", direction=-1)
    assert wb.engine.can_act("red_1") and wb.engine.can_act("blue_1")
    wb.scene.place_ball((-wb.field_length / 2, 0.0, 0.11), velocity=(-15.0, 0.0, 0.0))
    call = wb.tick().referee_call
    assert (call.kind, call.restart, call.restart_team) == ("out", "goal_kick", 0)
    assert wb.engine.score == (0, 0)
    status = wb.official_gc.status()
    assert status["pending_out"] is None
    assert status["state"]["stopped"] and status["state"]["set_play"] == "goal_kick"
    assert status["state"]["kicking_team"] == 1
    assert status["events"][-1]["restart"] == "goal_kick"


@contextmanager
def auto_match(asset, **options):
    wb = MatchHost(asset, MatchConfig(**options))
    try:
        bind_ready_hardware(wb)
        wb.start_hardware_match()
        yield wb, None, None
    finally:
        wb.stop()


@pytest.mark.parametrize("make_match", (auto_match, running_match), ids=("automatic", "manual"))
def test_direct_five_a_side_kickoff_gets_same_goal_kick_in_both_modes(fixture_robot_asset, make_match):
    with make_match(fixture_robot_asset, pitch="stadium",
                    robots=robots_for_match(5, pitch="stadium", kickoff_formation=True)) as (wb, act, _):
        if act:
            playing(wb, act)
        take_restart(wb, "blue_5")
        wb.scene.place_ball((wb.field_length / 2, .45, .11), velocity=(15., 0., 0.))
        call = wb.tick().referee_call
        assert (call.kind, call.restart, call.restart_team) == ("out", "goal_kick", 1)
        assert wb.engine.score == (0, 0)
        assert (wb.engine.set_play, wb.engine.set_play_team) == ("goal_kick", 1)
        assert wb.referee_calls[-1].restart_position == wb.scene.ball_position()


@pytest.mark.parametrize("make_match", (auto_match, running_match), ids=("automatic", "manual"))
def test_second_touch_awards_indirect_kick_before_a_crossing(fixture_robot_asset, tmp_path, make_match):
    with make_match(fixture_robot_asset, pitch="stadium", record=tmp_path,
                    robots=robots_for_match(5, pitch="stadium", kickoff_formation=True)) as (wb, act, _):
        if act:
            playing(wb, act)
        take_restart(wb, "blue_5")
        wb.scene.place_ball((wb.field_length / 2, .45, .11), velocity=(15., 0., 0.))
        assert wb.tick().referee_call.restart == "goal_kick"
        if act:
            act("resume")
        take_restart(wb, "red_5", direction=-1)
        for _ in range(7):
            assert wb.tick().referee_call is None
        x, y, _ = wb.scene.ball_position()
        wb.scene.plant("red_5").referee_reset(WorldPose(x + .06, y, math.pi))
        start = wb.scene.sim_time
        call = wb.tick().referee_call
        assert (call.kind, call.restart, call.restart_team) == ("foul", "indirect_free_kick", 0)
        assert start <= call.sim_time < wb.scene.sim_time
        assert call.contact == ("red_5", call.sim_time)
        assert wb.engine.score == (0, 0)
        assert (wb.engine.set_play, wb.engine.set_play_team) == ("indirect_free_kick", 0)
        line = wb.field_length / 2 - wb.view_dimensions.penalty_area_length
        assert x > line
        assert wb.scene.ball_position() == pytest.approx((line, y, wb.field_spec.ball_radius))
        assert wb.engine.paused == bool(act)
        if act:
            assert wb.official_gc.status()["pending_out"] is None
            act("resume")
        assert wb.tick().referee_call is None

    events = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()]
    foul, = [e for e in events if e["kind"] == "restart_infringement"]
    assert foul["data"]["restart_evidence"]["recontact"]["on_field_count"] == 5
    related = [e for e in events if e["data"].get("ruling_id") == foul["data"]["ruling_id"]]
    assert not any(e["kind"] == "ball_crossing" for e in related)
    restart, = [e for e in related if e["kind"] == "gc_action" and e["data"]["action"] == "restart"]
    ruling, = [e for e in related if e["kind"] == "referee_ruling"]
    assert restart["data"]["accepted"] and restart["data"]["result"]["kicking_team"] == 1
    assert ruling["data"]["status"] == "awarded"
    assert foul["seq"] < restart["seq"] < ruling["seq"]


@pytest.mark.parametrize("make_match", (auto_match, running_match), ids=("automatic", "manual"))
def test_final_substep_scores_before_finish(fixture_robot_asset, tmp_path, make_match):
    options = {
        "duration_s": 4.0, "halves": 1, "pitch": "stadium", "record": tmp_path,
        "robots": robots_for_match(5, pitch="stadium", kickoff_formation=True),
    }
    with make_match(fixture_robot_asset, **options) as (wb, act, _):
        if act:
            playing(wb, act)
        take_restart(wb, "blue_5")
        touch_ball(wb, "blue_4")
        while wb.engine.clock_s < 3.98 - .00001:
            wb.tick()
        assert wb.engine.clock_s == pytest.approx(3.98)
        final_step_start = wb.scene.sim_time + wb.dt_s - wb.scene.model.opt.timestep
        # For this 2 ms substep and ball speed, only the final integrated
        # qpos crosses the +11.13 m threshold. The final contact xpos does not.
        wb.scene.place_ball((10.85, .45, .11), velocity=(15.0, 0.0, 0.0))
        report = wb.tick()
        assert report.referee_call.kind == "goal"
        assert report.score == (1, 0)
        assert wb.engine.match_complete
        assert wb.engine.clock_s == pytest.approx(4.0)
        assert wb.scene.ball_position()[0] > wb.field_length / 2 + wb.field_spec.ball_radius

    events = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()]
    crossing = next(e for e in events if e["kind"] == "ball_crossing")
    ruling = next(e for e in events if e["kind"] == "referee_ruling")
    goal = next(e for e in events if e["kind"] == "gc_action" and e["data"]["action"] == "goal")
    finish = next(e for e in events if e["kind"] == "gc_action" and e["data"]["result"]["state"] == "finished")
    before, after = crossing["data"]["physics_samples"]
    assert before["sim_time_s"] == pytest.approx(final_step_start)
    assert before["sim_time_s"] < crossing["sim_time_s"] <= after["sim_time_s"]
    assert before["ball"][0] < 11.13 < after["ball"][0]
    assert crossing["data"]["restart_evidence"]["second_player"]
    assert crossing["data"]["ruling_id"] == goal["data"]["ruling_id"] == ruling["data"]["ruling_id"]
    assert crossing["seq"] < goal["seq"] < ruling["seq"] < finish["seq"]
    assert goal["data"]["source"] == "auto_referee"
    assert finish["data"]["result"]["teams"][0]["score"] == 1


@pytest.mark.parametrize("control_paused", (False, True))
@pytest.mark.parametrize(("resolution", "params", "score"), (
    ("goal", {"team": 1}, (1, 0)), ("drop_ball", {}, (0, 0)),
))
def test_final_substep_waits_for_operator_ruling_before_finish(
    fixture_robot_asset, tmp_path, resolution, params, score, control_paused, monkeypatch,
):
    with running_match(
        fixture_robot_asset, duration_s=4.0, halves=1, pitch="stadium", record=tmp_path,
        robots=robots_for_match(5, pitch="stadium", kickoff_formation=True),
    ) as (wb, act, _):
        playing(wb, act)
        # Without a verified kickoff, a ball crossing the goal needs review.
        while wb.engine.clock_s < 3.98 - 1e-9:
            wb.tick()
        assert wb.engine.clock_s == pytest.approx(3.98)
        last_step_start = wb.scene.sim_time + wb.dt_s - wb.scene.model.opt.timestep
        wb.scene.place_ball((10.85, .45, .11), velocity=(15.0, 0.0, 0.0))
        reviewed = wb.tick()
        last_ball = wb.scene.ball_position()
        snapshot = wb.official_gc.status()
        assert reviewed.referee_call is None and reviewed.score == (0, 0)
        assert snapshot["pending_out"]["kind"] == "goal"
        assert snapshot["state"]["state"] == "playing" and wb.engine.paused
        assert not {"finish", "resume"} & {a["op"] for a in snapshot["actions"]}
        for command in ("finish", "half_time", "resume"):
            with pytest.raises(HTTPError) as rejected:
                act(command)
            assert rejected.value.code == 409
        for _ in range(5):
            report = wb.tick()
            assert report.sim_time == reviewed.sim_time
            assert report.frame_index == reviewed.frame_index
            assert wb.engine.clock_s == pytest.approx(3.98)
            assert not wb.engine.match_complete
        if control_paused:
            tick = wb.tick
            monkeypatch.setattr(wb, "tick", lambda: tick(control_paused=True))
            last_pose = wb.scene.robot_pose("blue_1")
            act("penalize", team=1, player=1, call="leaving_the_field")
            assert wb.engine.penalties["blue_1"] == "leaving_the_field"
            assert wb.scene.robot_pose("blue_1") == last_pose
        result = act(resolution, **params)
        assert result["pending_out"] is None
        assert result["state"]["state"] == "finished"
        assert wb.engine.match_complete and wb.engine.score == score
        assert wb.engine.clock_s == pytest.approx(4.0)
        assert wb.scene.sim_time == reviewed.sim_time and wb.runner.frame_count == reviewed.frame_index
        url = wb.console.official_gc_url.split("/gc/", 1)[0] + "/api/referee/analysis"
        with urlopen(Request(url, headers={"Authorization": f"Bearer {wb.match_view.token}"}), timeout=5) as response:
            final = json.load(response)["frames"][-1]
        assert final["score"] == list(score) and final["clock_s"] == pytest.approx(4.0)
        assert final["sim_time_s"] == pytest.approx(reviewed.sim_time)
        assert wb.scene.ball_position() == last_ball
        assert final["ball"][:2] == pytest.approx(last_ball[:2], abs=.001)

    assert load_bundle(tmp_path).frames[-1].ball == pytest.approx(last_ball)
    events = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert any(e["kind"] == "phase" and e["data"]["phase"] == "finished" for e in events)
    if resolution == "goal":
        assert any(e["kind"] == "score" and e["data"]["score"] == list(score) for e in events)
    crossing = next(e for e in events if e["kind"] == "ball_crossing")
    review = next(e for e in events if e["kind"] == "physics_review")
    ruling = next(e for e in events if e["kind"] == "gc_action" and e["data"]["action"] == resolution)
    finish = next(e for e in events if e["kind"] == "gc_action" and e["data"]["result"]["state"] == "finished")
    assert crossing["data"]["physics_samples"][0]["sim_time_s"] == pytest.approx(last_step_start)
    assert crossing["seq"] < review["seq"] < ruling["seq"] < finish["seq"]
    assert len({e["data"]["ruling_id"] for e in (crossing, review, ruling, finish)}) == 1
    assert ruling["data"]["source"] == "operator" and finish["data"]["source"] == "automatic"
    assert not any(e["kind"] == "referee" and e["data"]["kind"] == "goal" for e in events)


@pytest.mark.parametrize("make_match", (auto_match, running_match), ids=("automatic", "manual"))
def test_configured_red_opening_and_halftime_switch(fixture_robot_asset, make_match):
    with make_match(fixture_robot_asset, halves=2, duration_s=.12, pitch="stadium", opening_team=2,
                    robots=robots_for_match(1, field_length=22, field_width=14),
                    ball_position=(0., 0., .11), gc_team_numbers=(17, 5)) as (wb, act, _):
        if act:
            act("ready")
            act("set")
            act("play")
        assert wb.engine.gc_state["kicking_team"] == 5
        assert wb.engine.blue_defends == "left"
        assert wb.scene.robot_pose("blue_1").x < 0 < wb.scene.robot_pose("red_1").x
        while wb.engine.phase is not MatchPhase.FINISHED:
            wb.tick()
        assert not wb.engine.match_complete
        assert wb.engine.half == 1
        if act:
            act("switch_half")
            assert wb.engine.phase is MatchPhase.INITIAL
            act("ready")
            act("set")
            act("play")
        else:
            wb.tick()
        assert wb.engine.phase is MatchPhase.PLAY and wb.engine.half == 2
        assert wb.engine.gc_state["kicking_team"] == 17
        assert wb.engine.blue_defends == "right"
        assert wb.scene.robot_pose("red_1").x < 0 < wb.scene.robot_pose("blue_1").x
        assert wb._referee.team_for_positive_x == 1
        for _ in range(6):
            if wb.engine.match_complete:
                break
            wb.tick()
        assert wb.engine.match_complete


@pytest.mark.parametrize("make_match", (auto_match, running_match), ids=("automatic", "manual"))
def test_first_half_mercy_finish_keeps_the_ends_and_half(fixture_robot_asset, make_match):
    with make_match(fixture_robot_asset, halves=2) as (wb, act, _):
        if act:
            playing(wb, act)
        for score in range(1, 11):
            if act:
                act("goal", team=1)
            else:
                assert wb.engine.apply_admin(AdminCommand(
                    AdminVerb.REFEREE, {"action": "score", "team": 0},
                ), issuer_kind="auto_referee")
            assert wb.engine.score == (score, 0)
            if score < 10:
                if act:
                    act("set")
                    act("play")
                else:
                    assert wb._automatic_phase("play", preserve=True)
        assert wb.engine.match_complete and wb.engine.gc_state["phase"] == "second_half"
        assert wb.engine.half == 1 and wb.engine.blue_defends == "left"


def test_uncertain_goal_automatic_awards_neutral_restart(fixture_robot_asset, tmp_path):
    with auto_match(fixture_robot_asset, pitch="stadium", five_a_side_formation=True,
                    record=tmp_path) as (wb, _, __):
        wb.scene.place_ball((wb.field_length / 2, .45, .11), velocity=(15., 0., 0.))
        call = wb.tick().referee_call
        assert (call.kind, call.restart) == ("out", "drop_ball")
        assert wb.engine.score == (0, 0)
        assert wb.engine.phase is MatchPhase.PLAY and not wb.engine.paused
        assert wb.engine.set_play == "none" and wb.engine.set_play_team is None
        assert wb.scene.ball_position() == pytest.approx((0, 0, .11))

    events = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert any(row["kind"] == "gc_action" and row["data"]["action"] == "drop_ball" for row in events)
    ruling = next(row["data"] for row in events if row["kind"] == "referee_ruling")
    assert ruling["restart"] == "drop_ball" and ruling["cause"]


def test_review_on_first_played_interval_accounts_for_the_time_once(match):
    wb, act, _ = match
    act("ready")
    act("set")
    # The HTTP helper itself ticks the match. Enter PLAY on this exact frame.
    wb.official_gc._apply("play")
    wb.scene.place_ball((wb.field_length / 2, .3, .11), velocity=(15., 0., 0.))
    assert wb.tick().referee_call is None
    assert wb.official_gc.status()["pending_out"] is not None
    wb.tick()
    resolved = act("drop_ball")["state"]
    assert resolved["primary_seconds"] == pytest.approx(wb.config.duration_s - wb.dt_s)


def test_manual_review_links_physics_and_operator_resolution(fixture_robot_asset, tmp_path):
    with running_match(fixture_robot_asset, record=tmp_path) as (wb, act, _):
        playing(wb, act)
        wb.scene.place_ball((wb.field_length / 2, .3, .11), velocity=(15., 0., 0.))
        assert wb.tick().referee_call is None
        assert wb.engine.paused and wb.engine.score == (0, 0)
        assert act("drop_ball")["pending_out"] is None
        assert act("set")["state"]["state"] == "set"
        assert act("play")["state"]["state"] == "playing"

    events = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()]
    crossing = next(row for row in events if row["kind"] == "ball_crossing")
    review = next(row for row in events if row["kind"] == "physics_review")
    resolution = next(row for row in events if row["kind"] == "gc_action" and row["data"]["action"] == "drop_ball")
    assert crossing["seq"] < review["seq"] < resolution["seq"]
    assert crossing["data"]["ruling_id"] == review["data"]["ruling_id"] == resolution["data"]["ruling_id"]
    assert resolution["data"]["source"] == "operator" and resolution["data"]["accepted"]


def test_missing_controller_reports_unavailable_and_dead_controller_freezes_match(match):
    wb, act, request = match
    playing(wb, act)
    assert wb.official_gc is not None
    child = wb.official_gc._transport.process
    child.kill()
    child.wait(timeout=2)
    wb.tick()
    assert wb.engine.paused and not wb.engine.can_act("blue_1")
    assert wb.engine.gc_error
    frozen = wb.scene.sim_time
    wb.tick()
    assert wb.scene.sim_time == frozen
    with pytest.raises(HTTPError) as failure:
        request()
    assert failure.value.code == 503
    with pytest.raises(OfficialGCUnavailable):
        wb.official_gc.status()


def test_controller_argv_maps_nonstandard_robot_id_and_jersey(fixture_robot_asset, tmp_path):
    blue, red = robots_for_match(1)
    robots = (replace(blue, robot_id="atlas", player_id=5), replace(red, robot_id="zoe", player_id=8))
    with running_match(
        fixture_robot_asset, robots=robots, gc_team_numbers=(118, 117),
        gc_binary=tmp_path / "unavailable", gc_command=(str(DEFAULT_GC_BINARY),),
    ) as (wb, act, request):
        with request() as response:
            arena_state = json.load(response)["state"]
        arena_teams = {team["id"]: team["players"] for team in arena_state["teams"]}
        assert {team: [(row["number"], row["robot_id"]) for row in rows]
                for team, rows in arena_teams.items()} == {1: [(5, "atlas")], 2: [(8, "zoe")]}
        assert {
            team["id"]: [row["number"] for row in team["players"]] for team in wb.engine.gc_state["teams"]
        } == {118: [5], 117: [8]}
        act("ready")
        act("set")
        act("play")
        act("penalize", team=1, player=5, call="leaving_the_field")
        assert wb.engine.penalties == {"atlas": "leaving_the_field"}
