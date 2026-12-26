"""Optional native joint PD for plants sharing a MuJoCo scene."""

from __future__ import annotations

import ctypes
import logging
import os
import sys
from pathlib import Path

import mujoco
import numpy as np

from ...robot.actuators import TorqueSpeedEnvelope
from .plant import MujocoPlant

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
        if any(type(p) is not MujocoPlant or p.model is not model or p.data is not data
               or p.dof_count <= 0 for p in plants):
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
        offsets = np.cumsum([0, *(p.dof_count for p in plants)], dtype=np.uintp)
        size = int(offsets[-1])
        if any(
            a.dtype != np.int64 or a.shape != (size,) or a.min() < 0 or a.max() >= limit
            for a, limit in ((qpos_adr, model.nq), (qvel_adr, model.nv), (ids, model.nu))
        ) or not _float_vector(low, size) or not _float_vector(high, size):
            return None
        if np.unique(ids).size != size:
            return None
        suffix = ".dylib" if sys.platform == "darwin" else ".so"
        runtime_root = Path(__file__).resolve().parents[4]
        default = runtime_root / ".runtime" / "native" / f"librobocup_batch_pd{suffix}"
        path = Path(os.environ.get("ROBOCUP_BATCH_PD_LIBRARY", str(default))).resolve()
        try:
            library = ctypes.PyDLL(str(path))
            run = library.robocup_apply_batch_pd_v1
        except (OSError, AttributeError) as exc:
            _LOG.warning("Batch PD unavailable; using per-plant control (%s)", exc)
            return None
        run.argtypes = [
            ctypes.c_size_t, *([ctypes.c_void_p] * 7), ctypes.py_object,
            *([ctypes.c_void_p] * 7), ctypes.c_int,
        ]
        run.restype = ctypes.c_int
        return cls(model, plants, run, offsets, (qpos, qvel, ctrl, qpos_adr, qvel_adr, ids), (low, high))

    def __init__(self, model, plants, run, offsets, state, limits) -> None:
        self._model = model
        self._plants = plants
        self._run = run
        self._commands: tuple[np.ndarray, ...] = ()
        self._revisions = ()
        self._supported = False
        self._offsets = offsets
        self._clips: list[tuple[TorqueSpeedEnvelope | None, ...] | None] = [None] * len(plants)

        size = int(offsets[-1])
        # Command-level clip and motor envelope, in scalar execution order.
        shape = (2, size)
        self._envelope = np.zeros(shape, dtype=np.uint8)
        self._effort = np.zeros(shape, dtype=np.float64)
        self._velocity = np.zeros(shape, dtype=np.float64)
        self._denominator = np.ones(shape, dtype=np.float64)
        self._scratch = np.empty(size, dtype=np.float64)

        self._buffers = (
            offsets, *state,
            self._envelope, self._effort, self._velocity, self._denominator, *limits, self._scratch,
        )
        ptrs = tuple(ctypes.c_void_p(a.ctypes.data) for a in self._buffers)
        self._state_ptrs = ptrs[:7]
        self._parameter_ptrs = ptrs[7:]

    def _refresh(self, revisions: tuple[int, ...]) -> bool:
        for index, plant in enumerate(self._plants):
            if self._revisions and revisions[index] == self._revisions[index]:
                continue
            clips = plant._effort_clips()
            previous = self._clips[index]
            if previous is not None and all(old is new for old, new in zip(previous, clips)):
                continue
            if any(clip is not None and (type(clip) is not TorqueSpeedEnvelope
                   or np.any(clip.indices >= plant.dof_count)) for clip in clips):
                self._clips[index] = None
                continue
            start, end = map(int, self._offsets[index:index + 2])
            self._envelope[:, start:end] = 0
            for layer, clip in enumerate(clips):
                if clip is not None:
                    indices = start + clip.indices
                    self._envelope[layer, indices] = 1
                    self._effort[layer, indices] = clip.effort_limit
                    self._velocity[layer, indices] = clip.velocity_limit
                    self._denominator[layer, indices] = clip.denominator
            self._clips[index] = clips
        supported = all(clips is not None for clips in self._clips)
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
