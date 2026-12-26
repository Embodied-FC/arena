"""Copy snapshots and deliver the latest RGB-D frame for each hardware seat."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from threading import Condition, Event, Thread
import time
from typing import Any, Protocol

import mujoco
import numpy as np

_MAX_AGE_S = 2.0
_MAX_FRAME_BYTES = 16 * 1024 * 1024  # SDK hardware v1 frame limit
_CAMERA_METADATA_BYTES = 512  # Fixed camera fields, including MessagePack overhead.
_MAX_IN_FLIGHT = 2
_RECEIVE_POLL_S = .003
_Metadata = dict[str, Any]
_Session = tuple[int, int]


def validate_rgbd_size(size: tuple[int, int]) -> None:
    width, height = size
    # RGB8 and little-endian float32 depth travel together in one camera frame.
    if (type(width) is not int or type(height) is not int or not 0 < width <= 4096 or not 0 < height <= 4096
            or width * height * 7 + _CAMERA_METADATA_BYTES > _MAX_FRAME_BYTES):
        raise ValueError("RGB-D camera size exceeds the 16 MiB hardware frame limit or image dimensions")


@dataclass(frozen=True, slots=True)
class RgbdSnapshot:
    qpos: np.ndarray
    camera: int
    position: np.ndarray
    rotation: np.ndarray  # camera OpenGL axes in world, row-major


@dataclass(frozen=True, slots=True)
class _Capture:
    snapshot: RgbdSnapshot
    metadata: _Metadata
    session: _Session
    captured_at: float


_ImagePair = tuple[bytes, bytes]


class RgbdRenderBackend(Protocol):
    def submit(self, batch_id: int, snapshots: list[RgbdSnapshot]) -> None: ...

    def receive(self, timeout: float) -> tuple[int, list[_ImagePair]] | None: ...


_OpenRenderer = Callable[[Event], AbstractContextManager[RgbdRenderBackend]]


@dataclass(slots=True)
class _CaptureBatch:
    now: float
    data: mujoco.MjData | None = None
    sim_time: float | None = None
    qpos: np.ndarray | None = None
    captures: dict[int, _Capture] = field(default_factory=dict)


class SharedRgbdRenderer:
    """One render worker per scene, with up to two submitted batches.

    The physics thread captures each scene once and never waits for rendering.
    Only the latest pending sample and the latest completed image are stored
    per camera. A frame belongs to its original connection and generation.
    """

    def __init__(
        self, model: mujoco.MjModel, camera_sizes: dict[int, tuple[int, int]], open_renderer: _OpenRenderer,
    ) -> None:
        if not camera_sizes or any(not 0 <= camera < model.ncam for camera in camera_sizes):
            raise ValueError("RGB-D requires calibrated cameras in the shared physics model")
        for size in camera_sizes.values():
            validate_rgbd_size(size)
        self._model = model
        self._camera_sizes = dict(camera_sizes)
        self._condition = Condition()
        self._staging: _CaptureBatch | None = None
        self._next_batch_id = 1
        self._pending: dict[int, dict[int, _Capture]] = {}
        self._pending_cameras: dict[int, int] = {}
        self._sessions: dict[int, _Session] = {}
        self._result_ids: dict[int, int] = {}
        self._completed: dict[int, tuple[_Metadata, _Session, float]] = {}
        self._stop = Event()
        self._error: str | None = None
        self._io = Thread(target=self._exchange, args=(open_renderer,), name="hardware-rgbd", daemon=True)
        self._io.start()

    def validate_camera_model(self, model: mujoco.MjModel, size: tuple[int, int], *, camera: int | None = None) -> None:
        expected = self._camera_sizes.values() if camera is None else (self._camera_sizes.get(camera),)
        if model is not self._model or tuple(size) not in expected:
            raise ValueError("shared RGB-D cameras must use the same physics model and registered calibration")

    @property
    def capture_time(self) -> float | None:
        """The common wall clock of the simulator thread's current sample."""
        return self._staging.now if self._staging is not None else None

    @contextmanager
    def capture_batch(self, now: float | None = None) -> Iterator[None]:
        """Collect the due cameras of one stable, forwarded scene on the simulator thread."""
        if self._staging is not None:
            raise RuntimeError("nested RGB-D capture batches")
        batch = _CaptureBatch(time.monotonic() if now is None else now)
        self._staging = batch
        try:
            yield
            self._enqueue(batch.captures)
        finally:
            self._staging = None

    def submit(
        self, camera: int, data: mujoco.MjData, metadata: _Metadata, session: _Session, now: float,
    ) -> None:
        if camera not in self._camera_sizes:
            raise ValueError(f"camera {camera} is not registered for RGB-D")
        batch = self._staging
        if batch is None:
            qpos = data.qpos.copy()
        else:
            if now != batch.now:
                raise ValueError("RGB-D captures in a batch must use the same wall clock")
            if batch.qpos is None:
                batch.data, batch.sim_time = data, float(data.time)
                batch.qpos = data.qpos.copy()
            elif batch.data is not data or batch.sim_time != data.time or not np.array_equal(batch.qpos, data.qpos):
                raise ValueError("RGB-D capture batch spans different physics states")
            qpos = batch.qpos
        snapshot = RgbdSnapshot(qpos, camera, data.cam_xpos[camera].copy(), data.cam_xmat[camera].copy())
        capture = _Capture(snapshot, dict(metadata), session, now)
        if batch is None:
            self._enqueue({camera: capture})
        else:
            batch.captures[camera] = capture

    def _enqueue(self, captures: dict[int, _Capture]) -> None:
        if not captures:
            return
        with self._condition:
            if self._stop.is_set() or self._error is not None:
                return
            batch_id = self._next_batch_id
            self._next_batch_id += 1
            for camera, capture in captures.items():
                if (previous := self._pending_cameras.get(camera)) is not None:
                    older = self._pending[previous]
                    del older[camera]
                    if not older:
                        del self._pending[previous]
                if self._sessions.get(camera) != capture.session:
                    self._completed.pop(camera, None)
                self._sessions[camera] = capture.session
                self._pending_cameras[camera] = batch_id
            self._pending[batch_id] = captures
            self._condition.notify()

    def take(
        self, camera: int, session: _Session, now: float, *, frozen_stamp_ns: int | None = None,
    ) -> _Metadata | None:
        with self._condition:
            if self._error is not None:
                raise RuntimeError(f"hardware Three.js RGB-D renderer failed: {self._error}")
            frame = self._completed.pop(camera, None)
        if frame is not None:
            metadata, captured_session, captured_at = frame
            # Debug reconnect submits a single image. While physics is paused,
            # a slow readback at exactly this boundary is still current.
            frozen = frozen_stamp_ns is not None and metadata.get("stamp_ns") == frozen_stamp_ns
            if captured_session == session and (frozen or now - captured_at <= _MAX_AGE_S):
                return metadata
        return None

    def close(self) -> None:
        with self._condition:
            self._stop.set()
            self._pending.clear()
            self._pending_cameras.clear()
            self._completed.clear()
            self._condition.notify()
        self._io.join()

    def _exchange(self, open_renderer: _OpenRenderer) -> None:
        in_flight: dict[int, dict[int, _Capture]] = {}
        try:
            with open_renderer(self._stop) as render:
                while not self._stop.is_set():
                    while len(in_flight) < _MAX_IN_FLIGHT:
                        with self._condition:
                            if not in_flight:
                                self._condition.wait_for(lambda: self._stop.is_set() or self._pending)
                            if self._stop.is_set():
                                return
                            if not self._pending:
                                break
                            batch_id = next(iter(self._pending))
                            captures = self._pending.pop(batch_id)
                            for camera in captures:
                                del self._pending_cameras[camera]
                        render.submit(batch_id, [capture.snapshot for capture in captures.values()])
                        in_flight[batch_id] = captures

                    if (result := render.receive(_RECEIVE_POLL_S)) is None:
                        continue
                    batch_id, images = result
                    captures = in_flight.pop(batch_id, None)
                    if captures is None or len(images) != len(captures):
                        raise RuntimeError("unexpected image batch from RGB-D renderer")
                    for (camera, capture), (rgb, depth) in zip(captures.items(), images, strict=True):
                        width, height = self._camera_sizes[camera]
                        if len(rgb) != width * height * 3 or len(depth) != width * height * 4:
                            raise RuntimeError("unexpected image size from RGB-D renderer")
                        capture.metadata.update(rgb=rgb, depth=depth)
                    with self._condition:
                        if self._stop.is_set():
                            return
                        for camera, capture in captures.items():
                            if (self._sessions.get(camera) == capture.session
                                    and batch_id > self._result_ids.get(camera, 0)):
                                self._completed[camera] = (capture.metadata, capture.session, capture.captured_at)
                                self._result_ids[camera] = batch_id
        except Exception as error:
            with self._condition:
                if not self._stop.is_set():
                    self._error = str(error) or type(error).__name__
                self._pending.clear()
                self._pending_cameras.clear()
