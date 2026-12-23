"""An offscreen RGB-D renderer shared by the cameras in one MuJoCo model."""

from __future__ import annotations

from collections import OrderedDict
from multiprocessing import get_context
from multiprocessing.connection import Connection
from pathlib import Path
import signal
from tempfile import TemporaryDirectory
from threading import Condition, Thread
from typing import Any

import mujoco
import numpy as np

_STATE = (
    mujoco.mjtState.mjSTATE_TIME | mujoco.mjtState.mjSTATE_QPOS
    | mujoco.mjtState.mjSTATE_MOCAP_POS | mujoco.mjtState.mjSTATE_MOCAP_QUAT
)
_MAX_AGE_S = 2.0
_Metadata = dict[str, Any]
_Session = tuple[int, int]
_Request = tuple[np.ndarray, _Metadata, _Session, float]
_Frame = tuple[_Metadata, _Session, float]


def _render(connection: Connection, model_path: str, width: int, height: int) -> None:
    # The spawned process owns GL on its main thread, including on macOS.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    with connection:
        try:
            model = mujoco.MjModel.from_binary_path(model_path)
            model.vis.global_.offwidth = width
            model.vis.global_.offheight = height
            model.vis.quality.offsamples = 0
            data = mujoco.MjData(model)
            with mujoco.Renderer(model, width=width, height=height) as renderer:
                for flag in (mujoco.mjtRndFlag.mjRND_SHADOW, mujoco.mjtRndFlag.mjRND_REFLECTION):
                    renderer.scene.flags[flag] = False
                connection.send(None)
                while True:
                    camera, state = connection.recv()
                    mujoco.mj_setState(model, data, state, _STATE)
                    mujoco.mj_forward(model, data)
                    renderer.update_scene(data, camera=camera)
                    rgb = renderer.render().tobytes()
                    renderer.enable_depth_rendering()
                    try:
                        depth = renderer.render().astype("<f4", copy=False).tobytes()
                    finally:
                        renderer.disable_depth_rendering()
                    connection.send((rgb, depth))
        except (EOFError, BrokenPipeError):
            pass
        except Exception as error:
            connection.send(f"{type(error).__name__}: {error}")


class SharedRgbdRenderer:
    """Submit snapshots and collect completed images without touching GL or waiting for IPC.

    One pending sample and one result per camera bound memory use. The I/O
    thread sends pending cameras in arrival order, replacing only stale work
    from the same camera; a busy camera therefore cannot starve other seats.
    """

    def __init__(self, model: mujoco.MjModel, size: tuple[int, int]) -> None:
        self._model = model
        self._size = tuple(size)
        self._state_size = mujoco.mj_stateSize(model, _STATE)
        self._condition = Condition()
        self._pending: OrderedDict[int, _Request] = OrderedDict()
        self._completed: dict[int, _Frame] = {}
        self._closed = False
        self._error: str | None = None

        self._directory = TemporaryDirectory(prefix="hardware-rgbd-")
        path = str(Path(self._directory.name) / "scene.mjb")
        context = get_context("spawn")
        parent, child = context.Pipe()
        self._process = context.Process(
            target=_render, args=(child, path, *self._size), name="hardware-rgbd", daemon=True,
        )
        self._io = Thread(target=self._exchange, args=(parent,), name="hardware-rgbd-io", daemon=True)
        try:
            with child:
                mujoco.mj_saveModel(model, path, None)
                self._process.start()
            self._io.start()
        except BaseException:
            if self._process.pid is not None:
                self._process.kill()
                self._process.join()
            parent.close()
            self._process.close()
            self._directory.cleanup()
            raise

    def validate_camera_model(self, model: mujoco.MjModel, size: tuple[int, int]) -> None:
        if model is not self._model or tuple(size) != self._size:
            raise ValueError("shared RGB-D cameras must use the same MuJoCo model and image size")

    def submit(
        self, camera: int, data: mujoco.MjData, metadata: _Metadata, session: _Session, now: float,
    ) -> None:
        state = np.empty(self._state_size, dtype=np.float64)
        mujoco.mj_getState(self._model, data, state, _STATE)
        with self._condition:
            self._pending[camera] = (state, metadata, session, now)
            self._condition.notify()

    def take(self, camera: int, session: _Session, now: float) -> _Metadata | None:
        with self._condition:
            if self._error is not None:
                raise RuntimeError(f"hardware RGB-D renderer failed: {self._error}")
            frame = self._completed.pop(camera, None)
        if frame is not None:
            metadata, captured_session, captured_at = frame
            if captured_session == session and now - captured_at <= _MAX_AGE_S:
                return metadata
        return None

    def close(self) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._pending.clear()
            self._completed.clear()
            self._condition.notify()
        self._io.join(timeout=2.0)
        if self._io.is_alive():
            self._process.terminate()
        self._process.join(timeout=2.0)
        if self._process.is_alive():
            self._process.kill()
            self._process.join()
        self._io.join()
        self._process.close()
        self._directory.cleanup()

    def _exchange(self, connection: Connection) -> None:
        with connection:
            try:
                status = connection.recv()
                if status is not None:
                    raise RuntimeError(status)
                while True:
                    with self._condition:
                        self._condition.wait_for(lambda: self._closed or self._pending)
                        if self._closed:
                            return
                        camera, (state, metadata, session, captured_at) = self._pending.popitem(last=False)
                    connection.send((camera, state))
                    result = connection.recv()
                    if isinstance(result, str):
                        raise RuntimeError(result)
                    metadata["rgb"], metadata["depth"] = result
                    with self._condition:
                        self._completed[camera] = (metadata, session, captured_at)
            except Exception as error:
                with self._condition:
                    self._error = str(error) or type(error).__name__
