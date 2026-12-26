"""Three.js client contract against the physical scene and referee."""
import json
import base64
from copy import copy
import math
from types import SimpleNamespace
import urllib.request

import numpy as np
import pytest

pytest.importorskip("mujoco")

from efc_arena.core.contracts import MatchPhase, PilotIdentity, PilotKind, RobotObservation, WorldPose
from efc_arena.server.app import MatchConfig, MatchHost, robots_for_match
from efc_arena.server.game import BallTouchHistory


@pytest.fixture
def renderer_match(fixture_robot_asset):
    robots = robots_for_match(1)
    roster = frozenset(setup.robot_id for setup in robots)
    running = []

    def start(*, asset=fixture_robot_asset, **options):
        app = MatchHost(asset, MatchConfig(
            robots=robots, external_robots=roster, hardware_only=True, **options,
        ))
        running.append(app)
        app.enable_3d()
        url = app.start()
        for robot_id in roster:
            app.external_motion[robot_id] = lambda: None
            app.external_sensors[robot_id] = lambda: None
            app.external_status[robot_id] = lambda: "ready"
        app.start_hardware_match()
        token = app.console.watch_access_url.split("#", 1)[1]
        return app, url, {"Authorization": f"Bearer {token}"}

    yield start
    for app in running:
        app.stop()


def test_first_spectator_pose_agrees_with_match_state(renderer_match):
    app, url, headers = renderer_match()
    app.tick()
    state_request = urllib.request.Request(url + "api/match/state", headers=headers)
    pose_request = urllib.request.Request(url + "api/game/watch", headers=headers)
    with urllib.request.urlopen(state_request, timeout=3) as response:
        state = json.load(response)
    with urllib.request.urlopen(pose_request, timeout=3) as response:
        pose = json.loads(response.readline())
    assert state["game"]["kind"] == "three" and state["stats"]["highlights"] == []
    assert state["ball_touches"] == pose["ball_touches"] == []
    assert state["half"] == pose["half"] == 1
    assert set(pose["poses"]) == set(state["robots"]) and pose["ball"]
    assert pose["can_act"] == {robot_id: robot["can_act"] for robot_id, robot in state["robots"].items()}


def test_goal_clip_precedes_reposition_and_new_match_clears_stats(renderer_match):
    app, url, headers = renderer_match(duration_s=.16)
    app.tick()
    app.scene.place_ball((app.field_length / 2 + .2, 0., .11))
    assert app.tick().referee_call.kind == "goal"
    highlight, = app.game.stats()["highlights"]
    assert highlight["score"] == [1, 0]
    request = urllib.request.Request(url + "api/game/clip/" + highlight["id"], headers=headers)
    with urllib.request.urlopen(request, timeout=3) as response:
        frames = json.load(response)["frames"]
    assert frames[0]["score"] == [0, 0] and frames[-1]["score"] == [1, 0]
    assert frames[-1]["ball"][0] > app.field_length / 2
    assert app.game.spectator["ball"][0] == 0
    for _ in range(10):
        app.tick()
    assert app.engine.phase.value == "finished" and app.game.stats()["highlights"]
    assert app._referee_action("new_match", None).accepted
    assert not app.game.clips and not any(app.game.stats()["touches"].values())


def test_touch_uses_solved_ball_position_and_survives_watch_and_analysis(renderer_match):
    app, url, headers = renderer_match(record_analysis=True)
    app.tick()
    contact_time = app.scene.sim_time
    position = (-.94, .015, .11)
    app.scene.plant("blue_1").reset(WorldPose(-1., .015, 0.))
    app.scene.place_ball(position, velocity=(5., 0., 0.))
    app.tick()

    expected = {"robot_id": "blue_1", "generation": app.engine.generation, "sim_time_s": pytest.approx(contact_time),
                "position": pytest.approx(position[:2])}
    for path in ("api/match/state", "api/game/watch"):
        request = urllib.request.Request(url + path, headers=headers)
        with urllib.request.urlopen(request, timeout=3) as response:
            payload = json.loads(response.readline())
        assert payload["ball_touches"] == [expected]
        assert payload["ball"][0] > position[0] + .02
    assert app.game.stats()["touches"]["blue_1"] == 1

    for _ in range(6):
        app.tick()
    frames = json.loads(app.match_view.analysis.response(compressed=False))["frames"]
    recorded = next(frame for frame in frames if frame["ball_touches"])
    assert recorded["sim_time_s"] > contact_time
    assert recorded["ball_touches"] == [expected]
    assert app._referee_action("restart", None).accepted
    app.tick()
    assert app.match_view.state["ball_touches"] == app.game.spectator["ball_touches"] == []
    assert app.game.stats()["touches"]["blue_1"] == 1


def test_analysis_includes_a_touch_in_the_last_physics_interval(renderer_match):
    app, _, _ = renderer_match(record_analysis=True, duration_s=.04)
    app.tick()
    last_interval = app.scene.sim_time
    app.scene.plant("blue_1").reset(WorldPose(-1., 0., 0.))
    app.scene.place_ball((-.94, 0., .11))
    assert app.tick().phase.value == "finished"
    frames = json.loads(app.match_view.analysis.response(compressed=False))["frames"]
    assert frames[-1]["t"] > frames[0]["t"]
    assert frames[-1]["sim_time_s"] > last_interval
    touch, = frames[-1]["ball_touches"]
    assert touch["robot_id"] == "blue_1"
    assert touch["generation"] == frames[-1]["generation"]
    assert touch["sim_time_s"] == pytest.approx(last_interval)


@pytest.mark.parametrize("record_exposure", [False, True])
def test_terminal_analysis_uses_one_physics_pose_for_both_robot_paths(fixture_robot_asset, record_exposure):
    class MixedMatch(MatchHost):
        def _validate_roster(self):
            pass

        def _bind_robots(self):
            def tick():
                obs = RobotObservation(
                    "blue_1", self.scene.sim_time + 1., self.scene.plant("blue_1").read_proprio(),
                    match=self.engine.public_state("blue_1"),
                )
                gateway.control_frame = SimpleNamespace(
                    observation=obs, source=pilot, executing=None, step_receipt=None,
                )

            pilot = SimpleNamespace(
                identity=PilotIdentity("local", PilotKind.SCRIPTED),
            )
            gateway = SimpleNamespace(
                tick=tick, control_frame=None, capabilities=SimpleNamespace(profile_key="fixture"),
            )
            return {"blue_1": gateway}, {"blue_1": pilot}

        def autopilot_kind(self, _setup):
            return "none"

    asset = copy(fixture_robot_asset)
    asset.hardware_only = False  # This fixture supplies its own in-process controller.
    app = MixedMatch(asset, MatchConfig(
        robots=robots_for_match(1), external_robots=frozenset(("red_1",)), hardware_only=False,
        duration_s=.027, record_analysis=True,
    ))
    try:
        app.external_motion["red_1"] = lambda: None
        app.external_sensors["red_1"] = lambda: None
        app.tick()
        last_interval = app.scene.sim_time
        data, model = app.scene.data, app.scene.model
        roll = math.acos(.55) - .0065
        for robot_id, vx in (("blue_1", 3.), ("red_1", -3.)):
            binding = app.scene.plant(robot_id).binding
            qpos = binding.root_qpos_address
            dof = int(model.body_dofadr[binding.root_body_id])
            data.qpos[qpos + 2:qpos + 7] = (1., math.cos(roll / 2), math.sin(roll / 2), 0., 0.)
            data.qvel[dof:dof + 6] = (vx, 0., 0., 1., 0., 0.)
        app.scene.place_ball((0., 0., .11), velocity=(3., 0., 0.))
        analysis = app.match_view.analysis
        if record_exposure:
            analysis.record_exposure("blue_1", 1, data.qpos, {
                "self_pose": app.scene.robot_pose("blue_1").as_tuple(), "corners_robot": (),
                "objects": (), "sim_time_ns": round(last_interval * 1e9),
            }, ())
        assert app.tick().phase is MatchPhase.FINISHED
        assert app.scene.sim_time == pytest.approx(.027)
        frame = json.loads(analysis.response(compressed=False))["frames"][-1]
        assert frame["sim_time_s"] == pytest.approx(.027)
        width = sum(map(len, analysis.rigs.indices.values())) + 7
        pose_frame = np.frombuffer(base64.b64decode(frame["motion"]), dtype="<f4").reshape(-1, width)[-1]
        offset = 0
        for robot_id, indices in analysis.rigs.indices.items():
            player = frame["players"][robot_id]
            assert player["pose"][:2] == pytest.approx(pose_frame[offset:offset + 2])
            assert player["upright"] is False
            assert player["can_act"] is False
            offset += len(indices)
        assert frame["ball"] == pytest.approx(pose_frame[-7:-5])
        observation = app.gateways["blue_1"].control_frame.observation
        assert observation.can_act and observation.proprio.upright_cos >= .55
        player = frame["players"]["blue_1"]
        if record_exposure:
            assert player["exposure"]["sim_time"] == pytest.approx(last_interval)
    finally:
        app.stop()


def test_touch_history_bounds_coverage_without_resetting_match_counts():
    history = BallTouchHistory(("blue", "red"))

    def observe(robot, at):
        history.observe(robot, half=1, generation=1, sim_time=at, ball_position=lambda: (0., 0., .11))

    for at in (0., .02, .10, .25):
        observe("blue", at)
    assert [event["sim_time_s"] for event in history.recent(.25, 1)] == [0., .25]
    assert history.counts == {"blue": 2, "red": 0}
    for index in range(40):
        observe(("red", "blue")[index % 2], 1. + .01 * index)
    assert len(history.recent(1.4, 1)) == 32
    assert not history.recent(3.4, 1)
    observe("blue", 4.)
    assert history.recent(4., 1) and not history.recent(4., 2)
    assert history.counts == {"blue": 23, "red": 20}


def test_touch_history_preserves_capture_generation_across_boundary():
    history = BallTouchHistory(("blue",))
    for generation, at in ((3, 1.), (4, 1.02)):
        history.observe("blue", half=1, generation=generation, sim_time=at,
                        ball_position=lambda: (0., 0., .11))
    assert [touch["generation"] for touch in history.recent(1.02, 1)] == [3, 4]
    assert history.counts == {"blue": 2}
