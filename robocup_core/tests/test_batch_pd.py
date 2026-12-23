"""Compare native and per-seat controls through the real scene step."""

import os
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

import numpy as np
import pytest

mujoco = pytest.importorskip("mujoco")

from robocup_core.backends.mujoco import MujocoScene
from robocup_core.contracts import JointTarget, WorldPose
from robocup_core.robot.assets.registry import RobotAsset
from robocup_core.robot.t2_actuators import T2MotorEnvelope


@pytest.fixture(scope="module")
def batch_library(tmp_path_factory, repo_root):
    if sys.platform not in ("darwin", "linux") or not shutil.which(os.environ.get("CC", "cc")):
        pytest.skip("native batch PD needs a macOS or Linux C compiler")
    if not (Path(sysconfig.get_path("include")) / "Python.h").exists():
        pytest.skip("native batch PD needs CPython development headers")
    library = tmp_path_factory.mktemp("batch-pd") / "libpd"
    subprocess.run(
        ["bash", str(repo_root / "scripts/build_batch_pd.sh"), str(library)],
        env={**os.environ, "PYTHON": sys.executable}, check=True,
    )
    return library


def _run_scene(asset, library, monkeypatch, *, batch):
    monkeypatch.setenv("ROBOCUP_BATCH_PD", "1" if batch else "0")
    monkeypatch.setenv("ROBOCUP_BATCH_PD_LIBRARY", str(library))
    hooked_asset = RobotAsset(
        asset.profile, asset.root_dir, None,
        effort_clip_hooks={"custom": lambda effort, velocity: np.clip(effort, -1.0, 1.0)},
    )
    scene = MujocoScene(timestep=0.001)
    scene.add_robot(asset, robot_id="a", pose=WorldPose(-1.0, 0.0, 0.0))
    scene.add_robot(hooked_asset, robot_id="b", pose=WorldPose(1.0, 0.0, 0.0))
    scene.add_ball()
    scene.build()
    first, second = scene.plants.values()
    envelope = T2MotorEnvelope(first.profile.actuator_names)
    for plant in (first, second):
        plant.set_motor_effort_limit(envelope)
        scene.data.qvel[plant._qvel_adr] = np.linspace(-24.0, 24.0, plant.dof_count)

    gains = np.linspace(0.0, 250.0, first.dof_count)
    feedforward = np.linspace(-120.0, 100.0, first.dof_count)
    target = np.asarray(first.profile.default_joint_positions)
    first.apply_command(JointTarget(target + 0.1, kp=gains, tau_ff=feedforward))
    second.apply_command(JointTarget(target - 0.1, tau_ff=-feedforward))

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
            second.apply_command(JointTarget(target + 0.2))
        elif step == 2:
            first.set_motor_effort_limit(None)
            feedforward.resize((1, first.dof_count), refcheck=False)
        elif step == 3:
            feedforward.resize((first.dof_count,), refcheck=False)
            first.set_motor_effort_limit(envelope)
            second.referee_reset(WorldPose(1.0, 0.0, 0.0))
        elif step == 4:
            second.apply_command(JointTarget(target - 0.1, effort_clip="custom"))
        elif step == 5:
            second.apply_command(JointTarget(target + 1.0))
            second.set_motor_effort_limit(None)
            scene.model.opt.disableflags |= int(mujoco.mjtDisableBit.mjDSBL_CLAMPCTRL)

    scene.step(7, after_step=after_step)
    assert first.steps == 7 and second.steps == 4
    return (controls, states), hits


def test_batch_pd_tracks_live_commands_and_falls_back_in_order(t2_hardware_asset, batch_library, monkeypatch):
    baseline, baseline_hits = _run_scene(t2_hardware_asset, batch_library, monkeypatch, batch=False)
    native, native_hits = _run_scene(t2_hardware_asset, batch_library, monkeypatch, batch=True)
    assert native == baseline
    assert baseline_hits == [0] * 7
    assert native_hits == [1, 2, 2, 3, 3, 4, 5]


def test_missing_batch_library_uses_per_seat_control(t2_hardware_asset, tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("ROBOCUP_BATCH_PD", "1")
    monkeypatch.setenv("ROBOCUP_BATCH_PD_LIBRARY", str(tmp_path / "absent"))
    scene = MujocoScene()
    scene.add_robot(t2_hardware_asset, robot_id="t2")
    scene.build()
    scene.step(1)
    assert scene.batch_pd_substeps == 0
    assert scene.plant("t2").steps == 1
    assert "using per-seat control" in caplog.text
