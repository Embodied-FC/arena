"""Optional native control for a shared scene of serial T2 plants."""

from __future__ import annotations

import ctypes
import logging
import os
import sys
from pathlib import Path

import mujoco
import numpy as np

from ...robot.t2_actuators import (
    T2_EFFORT_LIMIT,
    T2_ENVELOPE_JOINT_NAMES,
    T2_KNEE_POINT_VELOCITY,
    T2_VELOCITY_LIMIT,
    T2MotorEnvelope,
)
from .plant import MujocoPlant

_DOFS = 31
_CLAMP_DISABLED = int(mujoco.mjtDisableBit.mjDSBL_CLAMPCTRL)
_LOG = logging.getLogger(__name__)


def _float_vector(array: np.ndarray, size: int) -> bool:
    return (
        array.shape == (size,) and array.dtype == np.float64
        and array.flags.c_contiguous and array.flags.aligned
    )


class BatchPD:
    @classmethod
    def create(
        cls, model: mujoco.MjModel, data: mujoco.MjData, plants: tuple[MujocoPlant, ...],
    ) -> BatchPD | None:
        if os.environ.get("ROBOCUP_BATCH_PD") != "1" or not plants:
            return None
        if any(
            type(plant) is not MujocoPlant or plant.profile.family != "t2"
            or plant.dof_count != _DOFS or plant.model is not model or plant.data is not data
            or not set(T2_ENVELOPE_JOINT_NAMES).issubset(plant.profile.actuator_names)
            for plant in plants
        ):
            return None
        qpos, qvel, ctrl = data.qpos, data.qvel, data.ctrl
        if not all(_float_vector(a, n) for a, n in (
            (qpos, model.nq), (qvel, model.nv), (ctrl, model.nu),
        )) or not ctrl.flags.writeable:
            return None
        qpos_adr, qvel_adr, ids, low, high = (
            np.concatenate([getattr(plant, name) for plant in plants])
            for name in ("_qpos_adr", "_qvel_adr", "_actuator_ids", "_ctrl_low", "_ctrl_high")
        )
        size = len(plants) * _DOFS
        if any(
            a.dtype != np.int64 or a.shape != (size,) or a.min() < 0 or a.max() >= limit
            for a, limit in ((qpos_adr, model.nq), (qvel_adr, model.nv), (ids, model.nu))
        ) or not _float_vector(low, size) or not _float_vector(high, size):
            return None
        if np.unique(ids).size != size:
            return None
        suffix = ".dylib" if sys.platform == "darwin" else ".so"
        default = Path(__file__).resolve().parents[3] / ".runtime" / "native" / f"librobocup_batch_pd{suffix}"
        path = Path(os.environ.get("ROBOCUP_BATCH_PD_LIBRARY", str(default))).resolve()
        try:
            library = ctypes.PyDLL(str(path))
            run = library.robocup_apply_t2_pd_v2
        except (OSError, AttributeError) as exc:
            _LOG.warning("T2 batch PD unavailable; using per-seat control (%s)", exc)
            return None
        run.argtypes = [
            ctypes.c_size_t, *([ctypes.c_void_p] * 6), ctypes.py_object,
            *([ctypes.c_void_p] * 7), ctypes.c_int,
        ]
        run.restype = ctypes.c_int
        return cls(model, plants, run, (qpos, qvel, ctrl, qpos_adr, qvel_adr, ids), (low, high))

    def __init__(self, model, plants, run, state, limits) -> None:
        self._model = model
        self._plants = plants
        self._run = run
        self._commands: tuple[np.ndarray, ...] = ()
        self._envelopes: list[T2MotorEnvelope | None] = [None] * len(plants)
        self._eligible = [False] * len(plants)
        self._revisions = ()
        self._supported = False

        size = len(plants) * _DOFS
        self._envelope = np.zeros(size, dtype=np.uint8)
        self._effort = np.zeros(size, dtype=np.float64)
        self._velocity = np.zeros(size, dtype=np.float64)
        self._denominator = np.ones(size, dtype=np.float64)
        self._scratch = np.empty(size, dtype=np.float64)

        self._buffers = (
            *state, self._envelope, self._effort, self._velocity, self._denominator, *limits, self._scratch,
        )
        ptrs = tuple(ctypes.c_void_p(a.ctypes.data) for a in self._buffers)
        self._state_ptrs = ptrs[:6]
        self._parameter_ptrs = ptrs[6:]

    def _refresh(self, revisions: tuple[int, ...]) -> bool:
        for seat, plant in enumerate(self._plants):
            if self._revisions and revisions[seat] == self._revisions[seat]:
                continue
            envelope = plant._motor_effort_limit
            self._eligible[seat] = (
                plant._hooks.get(plant._clip_mode) is None
                and (envelope is None or type(envelope) is T2MotorEnvelope)
            )
            if not self._eligible[seat]:
                continue
            if envelope is not self._envelopes[seat]:
                start = seat * _DOFS
                if envelope is None:
                    self._envelope[start:start + _DOFS] = 0
                else:
                    local = envelope.indices
                    if (
                        local.shape != T2_EFFORT_LIMIT.shape or local.dtype.kind not in "iu"
                        or np.any(local < 0) or np.any(local >= _DOFS)
                    ):
                        self._eligible[seat] = False
                        continue
                    indices = start + local
                    self._envelope[start:start + _DOFS] = 0
                    self._envelope[indices] = 1
                    self._effort[indices] = T2_EFFORT_LIMIT
                    self._velocity[indices] = T2_VELOCITY_LIMIT
                    self._denominator[indices] = np.maximum(
                        T2_VELOCITY_LIMIT - T2_KNEE_POINT_VELOCITY, 1.0e-6,
                    )
                self._envelopes[seat] = envelope
        supported = all(self._eligible)
        if supported:
            # Borrow buffers in C on every call so aliased gains/feedforward stay live.
            self._commands = tuple(
                array for plant in self._plants
                for array in (plant._target, plant._kp, plant._kd, plant._tau_ff)
            )
        self._revisions = revisions
        return supported

    def apply_control(self) -> bool:
        revisions = tuple(plant._control_revision for plant in self._plants)
        if revisions != self._revisions:
            self._supported = self._refresh(revisions)
        if not self._supported:
            return False
        clamp = not self._model.opt.disableflags & _CLAMP_DISABLED
        return bool(self._run(
            len(self._plants), *self._state_ptrs, self._commands, *self._parameter_ptrs, clamp,
        ))
