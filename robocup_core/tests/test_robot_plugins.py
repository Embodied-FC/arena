"""Discover a new robot without editing the core or the application."""

import builtins
import json

import pytest
import yaml
from websockets.sync.client import connect

import robots
from robocup_core.contracts import MatchPhase, PublicMatchState, SkillCommand, WorldPose
from robocup_core.robot.gates import MatchPhaseGate
from robocup_core.tests.test_pilot_ws import recv_frame, send_command, send_frame
from workbench import Workbench, WorkbenchConfig
from workbench.app import SeatSetup


PLUGIN = """\
from pathlib import Path

from robocup_core.robot.assets import RobotAsset
from robocup_core.robot.profile import CameraContract, RobotProfile
from robocup_core.robot.skills.onnx_policy import OnnxPolicySkillPack

HERE = Path(__file__).parent


def register(registry):
    profile = RobotProfile(
        key="test_fixture/basic", family="test_fixture", version="basic", display_name="Fixture",
        model_relpath=HERE / "model.xml", mesh_relpath=HERE,
        manifest_relpath=HERE / "release.yaml",
        root_body_name="base", root_joint_name="free", head_body_name="base",
        camera=CameraContract("base", "lens", (0, 0, 0), (1, 0, 0, 0), (0, 0, 0),
                              (100, 100), (50, 50, 50, 50), ()),
        actuator_names=("hinge",), policy_joint_names=("hinge",),
        default_joint_positions=(0.0,), kp=(10.0,), kd=(1.0,),
        reset_base_height=0.4, physics_timestep=0.002,
        capabilities=frozenset(), policy_contracts={},
    )
    factories = {}
    if (HERE / "skill_manifest.yaml").exists():
        factory = OnnxPolicySkillPack.factory(HERE / "skill_manifest.yaml")
        factories[factory.spec.name] = factory
    registry.register(RobotAsset(profile, registry.root_dir, HERE, skill_factories=factories))
"""

MODEL = """\
<mujoco model="fixture">
  <worldbody>
    <geom type="plane" size="3 2 0.1"/>
    <body name="base" pos="0 0 0.4">
      <freejoint name="free"/>
      <geom size="0.1"/>
      <site name="lens"/>
      <body pos="0 0 -0.12">
        <joint name="hinge" axis="0 1 0"/>
        <geom size="0.04"/>
      </body>
    </body>
  </worldbody>
  <actuator><motor name="hinge" joint="hinge"/></actuator>
  <sensor>
    <framepos name="position" objtype="site" objname="lens"/>
    <framequat name="orientation" objtype="site" objname="lens"/>
    <velocimeter name="linear-velocity" site="lens"/>
    <gyro name="angular-velocity" site="lens"/>
  </sensor>
</mujoco>
"""


@pytest.fixture
def plugin(monkeypatch, tmp_path):
    directory = tmp_path / "robots"
    package = directory / "test_fixture"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(PLUGIN, encoding="utf-8")
    (package / "model.xml").write_text(MODEL, encoding="utf-8")
    (package / "release.yaml").write_text(
        "schema_version: 1\nrobot: test_fixture\nproduct_version: basic\nstatus: staged\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(robots, "__path__", [*robots.__path__, str(directory)])
    yield package
    import sys

    sys.modules.pop("robots.test_fixture", None)


def test_new_plugin_builds_and_exports_profile(plugin, repo_root):
    asset = robots.discover(repo_root).get("test_fixture/basic")
    for suffix, parse in ((".json", json.loads), (".yaml", yaml.safe_load)):
        path = plugin / f"profile{suffix}"
        asset.profile.export(path)
        data = parse(path.read_text(encoding="utf-8"))
        assert data["actuator_names"] == ["hinge"]
        assert data["kp"] == [10.0]
    app = Workbench(asset, WorkbenchConfig(seats=(SeatSetup("keeper", 1, WorldPose(0, 0, 0)),)))
    try:
        app.start()
        assert app.tick().phase is MatchPhase.PLAY
    finally:
        app.stop()


def test_t2_simulation_discovery_does_not_load_optional_motion(repo_root, monkeypatch):
    original_import = builtins.__import__

    def reject_motion(name, *args, **kwargs):
        if name == "t2_motion" or name.startswith("t2_motion."):
            raise ModuleNotFoundError(name=name)
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", reject_motion)

    from robots.t2 import hardware_asset

    asset = hardware_asset(repo_root)
    assert asset.model_path.is_file()
    assert asset.policy_dir is None and not asset.skill_factories
    registry = robots.discover(repo_root)
    assert asset.key in registry.keys
    with pytest.raises(RuntimeError, match="T2 simulation requires t2-motion"):
        registry.get("t2")


def test_manifest_onnx_runs_in_a_real_workbench_tick(plugin, repo_root):
    onnx = pytest.importorskip("onnx")
    pytest.importorskip("onnxruntime")
    h = onnx.helper
    tensor = h.make_tensor_value_info
    graph = h.make_graph(
        [h.make_node("Identity", ["obs"], ["actions"])], "pass_through",
        [tensor("obs", onnx.TensorProto.FLOAT, [1, 1])],
        [tensor("actions", onnx.TensorProto.FLOAT, [1, 1])],
    )
    onnx.save(h.make_model(graph, ir_version=8, opset_imports=[h.make_opsetid("", 13)]),
              plugin / "policy.onnx")
    (plugin / "skill_manifest.yaml").write_text(
        "schema_version: 1\nname: test_policy\nmodel: policy.onnx\nrate_hz: 50\n"
        "joints: [hinge]\nobservations: [joint_pos_rel]\naction_scale: 0.5\naction_offset: 0.2\n",
        encoding="utf-8",
    )
    asset = robots.discover(repo_root).get("test_fixture/basic")
    app = Workbench(asset, WorkbenchConfig(seats=(SeatSetup("keeper", 1, WorldPose(0, 0, 0)),)))
    try:
        app.start()
        with connect(app.console.ws_url, open_timeout=2) as socket:
            send_frame(socket, type="claim", seat="keeper", pilot_id="test:onnx")
            recv_frame(socket, "hello")
            send_command(socket, "test_policy", 1)
            assert recv_frame(socket, "result")["data"]["accepted"]
            app.tick()
        gateway = app.gateways["keeper"]
        assert gateway.latest_receipt.skill == "test_policy"
        assert gateway.latest_receipt.phase.value == "running"
        assert abs(app.scene.data.ctrl[0]) > 0
        from dataclasses import replace

        for phase in (MatchPhase.SET, MatchPhase.PLAY):
            obs = replace(gateway.observation, match=PublicMatchState(phase=phase, can_act=False))
            decision = MatchPhaseGate().evaluate(obs, SkillCommand("test_policy", 1))
            assert decision.override.skill == "hold"
    finally:
        app.stop()
