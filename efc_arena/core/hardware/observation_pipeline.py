"""Compute geometric observations on independent MuJoCo position snapshots."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from threading import local
from typing import Callable, TypeVar

import mujoco
import numpy as np

_T = TypeVar("_T")
_POSITION_STATE = (
    mujoco.mjtState.mjSTATE_TIME | mujoco.mjtState.mjSTATE_QPOS
    | mujoco.mjtState.mjSTATE_MOCAP_POS | mujoco.mjtState.mjSTATE_MOCAP_QUAT
)


class ObservationPipeline:
    """Share a worker pool among robots; each robot owns at most one future.

    The submitted observer can read forwarded position fields and ray cast.
    The simulator thread copies only the input state; each worker owns its
    MjData and borrows a model that must not change while the pool is active.
    """

    def __init__(self, model: mujoco.MjModel, *, workers: int) -> None:
        self._model = model
        self._size = mujoco.mj_stateSize(model, _POSITION_STATE)
        self._local = local()
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="hardware-observation")

    def validate_model(self, model: mujoco.MjModel) -> None:
        if model is not self._model:
            raise ValueError("observation pipeline and robot must use the same MuJoCo model")

    def submit(
        self, source: mujoco.MjData, observe: Callable[[mujoco.MjData], _T],
    ) -> Future[_T]:
        state = np.empty(self._size, dtype=np.float64)
        mujoco.mj_getState(self._model, source, state, _POSITION_STATE)
        return self._pool.submit(self._observe, state, observe)

    def _observe(self, state: np.ndarray, observe: Callable[[mujoco.MjData], _T]) -> _T:
        data = getattr(self._local, "data", None)
        if data is None:
            data = self._local.data = mujoco.MjData(self._model)
        mujoco.mj_setState(self._model, data, state, _POSITION_STATE)
        mujoco.mj_fwdPosition(self._model, data)
        return observe(data)

    def close(self) -> None:
        self._pool.shutdown(wait=True, cancel_futures=True)
