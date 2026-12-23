"""Arena's opt-in policy surface, tested without any external team package."""

import base64
import gzip
import json
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from types import SimpleNamespace

import numpy as np

import pytest

from robocup_core.contracts import MatchPhase, SkillCommand
from robocup_core.testing import ScriptedPilot
from workbench import Workbench, WorkbenchConfig
from workbench.app import seats_for_match
from workbench.team_plugins import DecisionTrace, load_pilot_factory, read_decision_trace
from workbench.team_radio import TeamRadio


def test_factory_import_is_explicit(tmp_path, monkeypatch):
    (tmp_path / "local_policy.py").write_text(
        "def factory(context):\n    return context\nnot_a_factory = 5\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    assert load_pilot_factory("local_policy:factory")("seat") == "seat"
    for spec in ("local_policy", "nonexistent_efc_test:factory", "local_policy:not_a_factory"):
        with pytest.raises(ValueError, match="policy"):
            load_pilot_factory(spec)


def test_radio_transport_limits_delivery_to_the_same_team_and_generation():
    radio = TeamRadio(("blue_1", "blue_2"))
    message = {"sent": 0., "generation": 1, "data": [1], "sender": "not_the_sender"}
    radio.send("blue_1", message)
    message["data"].append(2)
    assert radio.receive("blue_2", .079, 1) == ()
    assert radio.receive("red_1", .1, 1) == ()
    assert radio.receive("blue_2", .1, 2) == ()
    received, = radio.receive("blue_2", .1, 1)
    assert received["sender"] == "blue_1" and received["data"] == [1]
    received["data"].append(3)
    assert radio.receive("blue_2", .1, 1)[0]["data"] == [1]
    radio.send("blue_1", {**message, "sent": .1})
    assert radio.receive("blue_2", .2, 1)[0]["sent"] == 0
    assert radio.receive("blue_2", .76, 1) == ()
    radio.send("blue_1", None)
    assert radio.receive("blue_2", .2, 1) == ()
    with pytest.raises(ValueError, match="finite sent"):
        radio.send("blue_1", {**message, "sent": float("nan")})


def test_invalid_optional_annotations_do_not_break_play(caplog):
    class BrokenPilot:
        def decision_trace(self, _obs):
            raise RuntimeError("bad callback")

    class BrokenPayload:
        def decision_trace(self, _obs):
            return DecisionTrace(1, 0., "observe", candidates=({"value": float("nan")},))

    obs = SimpleNamespace(can_act=True, match=SimpleNamespace(generation=1))
    assert read_decision_trace(BrokenPilot(), obs) is None
    assert read_decision_trace(BrokenPayload(), obs) is None
    assert len(caplog.records) == 2


def test_custom_control_source_can_annotate_private_replay_without_t2(t1_asset, tmp_path):
    pytest.importorskip("mujoco")
    contexts = []

    class Pilot(ScriptedPilot):
        def poll_command(self, observation, receipt):
            return SkillCommand("hold", 1)

        def decision_trace(self, observation):
            return DecisionTrace(observation.match.generation, np.float32(observation.sim_time),
                                 "custom_intent", target=np.array([0, 1], dtype=np.float32))

    def factory(context):
        contexts.append(context)
        return Pilot(f"custom:{context.seat}")

    app = Workbench(t1_asset, WorkbenchConfig(
        seats=seats_for_match(1), team_policies={2: factory}, team_radio=False, record_analysis=True,
        record=tmp_path, duration_s=.12,
    ))
    try:
        url = app.start()
        with pytest.raises(HTTPError) as denied:
            urlopen(url + "api/referee/analysis", timeout=3)
        assert denied.value.code == 403
        private = Request(url + "api/referee/analysis", headers={
            "Authorization": f"Bearer {app.match_view.token}",
            "Accept-Encoding": "gzip",
        })
        context, = contexts
        assert context.seat == "red_1" and dict(context.roster) == {"red_1": 1}
        assert context.transmit is None and context.robot_family == "t1"
        qpos = app.scene.data.qpos.copy()
        app.tick()
        state, inspection = app.match_view.snapshot
        assert "decision" not in state and "inspection" not in state
        assert "decision" not in inspection["blue_1"]
        assert inspection["red_1"]["decision"]["intent"] == "custom_intent"
        with urlopen(private, timeout=3) as response:
            assert response.headers["Content-Encoding"] == "gzip"
            frames = json.loads(gzip.decompress(response.read()))["frames"]
        assert frames[0]["players"]["red_1"]["decision"]["intent"] == "custom_intent"
        assert frames[0]["players"]["blue_1"]["decision"] is None
        assert frames[0]["t"] == 0
        np.testing.assert_array_equal(np.frombuffer(base64.b64decode(frames[0]["motion"]), "<f4"),
                                      qpos.astype("<f4"))

        assert app.gateways["red_1"].claim(ScriptedPilot("manual"), force=True)
        app.tick()
        frames = json.loads(app.match_view.analysis.response(False))["frames"]
        assert frames[1]["t"] == .02 and frames[1]["players"]["red_1"]["decision"] is None
        for _ in range(10):
            app.tick()
        assert app.engine.phase is MatchPhase.FINISHED
        assert app._referee_action("new_match", None).accepted
        assert json.loads(app.match_view.analysis.response(False))["frames"] == []
        assert app._referee_action("resume", None).accepted
        app.tick()
        latest = json.loads(app.match_view.analysis.response(False))
        assert latest["frames"][0]["t"] == 0
    finally:
        app.stop()
    with gzip.open(tmp_path / "analysis.json.gz") as replay:
        assert json.load(replay) == latest
