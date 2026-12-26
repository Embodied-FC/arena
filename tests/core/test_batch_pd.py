"""Compare native and per-plant controls through the real scene step."""

import numpy as np
import pytest

mujoco = pytest.importorskip("mujoco")

from efc_arena.core.backends.mujoco import MujocoScene
from efc_arena.core.contracts import JointTarget, WorldPose
from efc_arena.core.robot.actuators import TorqueSpeedEnvelope
from efc_arena.core.robot.assets.registry import RobotAsset


def _run_scene(first_asset, second_asset, library, monkeypatch, *, batch):
    monkeypatch.setenv("ROBOCUP_BATCH_PD", "1" if batch else "0")
    monkeypatch.setenv("ROBOCUP_BATCH_PD_LIBRARY", str(library))
    # Exercise both limit stages in one seat and vanilla PD in another.
    envelope = first_asset.motor_envelope_factory(first_asset.profile.actuator_names)
    shooting_asset = RobotAsset(
        first_asset.profile, first_asset.root_dir,
        effort_clip_hooks={"dynamic": TorqueSpeedEnvelope([0], [5.], [25.], [10.])},
    )
    hooked_asset = RobotAsset(
        second_asset.profile, second_asset.root_dir,
        effort_clip_hooks={"custom": lambda effort, velocity: np.clip(effort, -1.0, 1.0)},
    )
    scene = MujocoScene(timestep=0.001)
    scene.add_robot(shooting_asset, robot_id="blue", pose=WorldPose(-1.0, 0.0, 0.0))
    scene.add_robot(hooked_asset, robot_id="red", pose=WorldPose(1.0, 0.0, 0.0))
    scene.add_ball()
    scene.build()
    first, second = scene.plants.values()
    assert (first.dof_count, second.dof_count) == (1, 2)
    first.set_motor_effort_limit(envelope)
    for plant in (first, second):
        scene.data.qvel[plant._qvel_adr] = np.linspace(-24.0, 24.0, plant.dof_count)

    gains = np.linspace(0.0, 250.0, first.dof_count)
    feedforward = np.linspace(-120.0, 100.0, first.dof_count)
    second_feedforward = np.linspace(-30.0, 80.0, second.dof_count)
    first_target = np.asarray(first.profile.default_joint_positions)
    second_target = np.asarray(second.profile.default_joint_positions)
    first.apply_command(JointTarget(first_target + 0.1, kp=gains, tau_ff=feedforward, effort_clip="dynamic"))
    second.apply_command(JointTarget(second_target - 0.1, tau_ff=second_feedforward))

    state_kind = mujoco.mjtState.mjSTATE_INTEGRATION
    state = np.empty(mujoco.mj_stateSize(scene.model, state_kind))
    controls, states, hits = [], [], []

    def after_step():
        mujoco.mj_getState(scene.model, scene.data, state, state_kind)
        controls.append(scene.data.ctrl.tobytes())
        states.append(state.tobytes())
        hits.append(scene.batch_pd_substeps)
        step = len(hits)
        if step == 1:
            gains[-1] = 39.125
            feedforward[-1] = -5.0
            second.apply_command(JointTarget(second_target + 0.2, tau_ff=second_feedforward))
        elif step == 2:
            first.set_motor_effort_limit(None)
            second_feedforward.resize((1, second.dof_count), refcheck=False)
        elif step == 3:
            second_feedforward.resize((second.dof_count,), refcheck=False)
            first.set_motor_effort_limit(envelope)
            second.referee_reset(WorldPose(1.0, 0.0, 0.0))
        elif step == 4:
            second.apply_command(JointTarget(second_target - 0.1, effort_clip="custom"))
        elif step == 5:
            second.apply_command(JointTarget(second_target + 1.0))
            scene.model.opt.disableflags |= int(mujoco.mjtDisableBit.mjDSBL_CLAMPCTRL)

    scene.step(7, after_step=after_step)
    assert first.steps == 7 and second.steps == 4
    return (controls, states), hits


def test_mixed_batch_pd_tracks_live_commands_and_falls_back_in_order(
    mixed_fixture_robot_assets, batch_library, monkeypatch,
):
    baseline, baseline_hits = _run_scene(*mixed_fixture_robot_assets, batch_library, monkeypatch, batch=False)
    native, native_hits = _run_scene(*mixed_fixture_robot_assets, batch_library, monkeypatch, batch=True)
    assert native == baseline
    assert baseline_hits == [0] * 7
    assert native_hits == [1, 2, 2, 3, 3, 4, 5]


def test_missing_batch_library_uses_per_plant_control(fixture_robot_asset, tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("ROBOCUP_BATCH_PD", "1")
    monkeypatch.setenv("ROBOCUP_BATCH_PD_LIBRARY", str(tmp_path / "absent"))
    scene = MujocoScene()
    scene.add_robot(fixture_robot_asset, robot_id="blue")
    scene.build()
    scene.step(1)
    assert scene.batch_pd_substeps == 0
    assert scene.plant("blue").steps == 1
    assert "using per-plant control" in caplog.text
