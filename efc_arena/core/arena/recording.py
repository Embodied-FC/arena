"""Match recording: a self-describing bundle for replay and review.

Layout (one directory per run)::

    manifest.json        schema, robots, chunk list, frame count
    scene.json           optional physical scene and pose layout for restarts
    chunk_000000.npz     qpos / sim_time / ball per frame
    events.jsonl         phase, score, penalty, generation changes
    commands.jsonl       accepted pilot commands (robot_id, skill, seq, issuer)

The bundle is deliberately independent of MuJoCo: replay only needs the model
that produced it, and traces can be diffed without booting a simulator.
"""

from __future__ import annotations

import json
import os
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence, TextIO

import numpy as np

SCHEMA_VERSION = 2
DEFAULT_CHUNK_FRAMES = 600
_MAX_PENDING_CHUNKS = 2


class MatchRecorder:
    """Append-only recorder for one match run, driven by one caller at a time.

    ``async_write`` defaults to the ``ROBOCUP_ASYNC_RECORDING=1`` opt-in.
    The writer preserves order and applies backpressure instead of dropping
    frames. ``close()`` waits for all chunks before publishing the manifest.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        nq: int,
        robots: Sequence[Mapping[str, Any]],
        session_mode: str = "interactive",
        decimation: int = 10,
        dt_s: float = 0.02,
        chunk_frames: int = DEFAULT_CHUNK_FRAMES,
        ball_enabled: bool = True,
        async_write: bool | None = None,
        scene: Mapping[str, Any] | None = None,
    ) -> None:
        if nq <= 0:
            raise ValueError("nq must be positive")
        if chunk_frames <= 0:
            raise ValueError("chunk_frames must be positive")
        self.path = Path(path)
        self.path.mkdir(parents=True, exist_ok=True)
        self._nq = int(nq)
        self._robots = [dict(robot) for robot in robots]
        self._session_mode = session_mode
        self._decimation = int(decimation)
        self._dt = float(dt_s)
        self._chunk_frames = int(chunk_frames)
        self._ball_enabled = bool(ball_enabled)
        self._qpos_chunk: list[np.ndarray] = []
        self._time_chunk: list[float] = []
        self._ball_chunk: list[np.ndarray] = []
        self._chunks: list[str] = []
        self._frames = 0
        self._event_seq = 0
        self._manifest_path = self.path / "manifest.json"
        # Reusing a bundle directory must not expose its old manifest mid-write.
        self._manifest_path.unlink(missing_ok=True)
        scene_path = self.path / "scene.json"
        if scene is None:
            scene_path.unlink(missing_ok=True)
        else:
            staging = scene_path.with_suffix(".json.tmp")
            staging.write_text(json.dumps(scene, indent=2, allow_nan=False) + "\n", encoding="utf-8")
            staging.replace(scene_path)
        self._events_path = self.path / "events.jsonl"
        self._commands_path = self.path / "commands.jsonl"
        self._events = self._events_path.open("w", encoding="utf-8")
        try:
            self._commands = self._commands_path.open("w", encoding="utf-8")
        except BaseException:
            self._events.close()
            raise
        if async_write is None:
            async_write = os.environ.get("ROBOCUP_ASYNC_RECORDING") == "1"
        self._writer = (
            ThreadPoolExecutor(max_workers=1, thread_name_prefix="match-recorder")
            if async_write else None
        )
        self._pending: deque[Future[None]] = deque()
        self._write_error: BaseException | None = None
        self._close_error: BaseException | None = None
        self._closed = False

    # -- data ------------------------------------------------------------
    def frame(
        self,
        qpos: Iterable[float],
        sim_time: float,
        *,
        ball: Sequence[float] | None = None,
    ) -> int:
        self._check_open()
        values = np.array(qpos, dtype=np.float32, copy=True)
        if values.shape != (self._nq,):
            raise ValueError(f"frame qpos must have {self._nq} values, got {values.shape}")
        time_s = float(sim_time)
        if self._ball_enabled:
            ball_xyz = np.array((0.0, 0.0, 0.0) if ball is None else ball, dtype=np.float32, copy=True)
            if ball_xyz.shape != (3,):
                raise ValueError(f"frame ball must have 3 values, got {ball_xyz.shape}")
            self._ball_chunk.append(ball_xyz)
        self._qpos_chunk.append(values)
        self._time_chunk.append(time_s)
        index = self._frames
        self._frames += 1
        if len(self._qpos_chunk) >= self._chunk_frames:
            self._flush_chunk()
        return index

    def event(self, kind: str, *, sim_time: float = 0.0, data: Mapping[str, Any] | None = None) -> None:
        self._check_open()
        self._event_seq += 1
        self._write_jsonl(
            self._events,
            {"kind": kind, "seq": self._event_seq, "sim_time_s": float(sim_time), "data": dict(data or {})},
        )

    def command(
        self,
        *,
        robot_id: str,
        skill: str,
        seq: int,
        sim_time: float,
        issuer: str = "",
        accepted: bool = True,
    ) -> None:
        self._check_open()
        self._write_jsonl(
            self._commands,
            {
                "robot_id": robot_id,
                "skill": skill,
                "seq": int(seq),
                "issuer": issuer,
                "accepted": bool(accepted),
                "sim_time_s": float(sim_time),
            },
        )

    # -- lifecycle -------------------------------------------------------
    def close(self) -> Path:
        if self._closed:
            if self._close_error is not None:
                raise self._close_error
            return self.path
        self._closed = True
        try:
            try:
                with self._events, self._commands:
                    self._reap_writes()
                    self._flush_chunk()
                    self._reap_writes(wait=True)
            finally:
                if self._writer is not None:
                    self._writer.shutdown(wait=True, cancel_futures=True)
            self._publish_manifest()
        except BaseException as exc:
            self._close_error = exc
            raise
        return self.path

    def _publish_manifest(self) -> None:
        manifest = {
            "schema_version": SCHEMA_VERSION,
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "session_mode": self._session_mode,
            "robots": self._robots,
            "decimation": self._decimation,
            "dt_s": self._dt,
            "nq": self._nq,
            "frames": self._frames,
            "ball_recorded": self._ball_enabled,
            "chunks": list(self._chunks),
            "events": self._events_path.name,
            "commands": self._commands_path.name,
        }
        staging = self._manifest_path.with_suffix(".json.tmp")
        staging.write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        staging.replace(self._manifest_path)

    def __enter__(self) -> "MatchRecorder":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- internals -------------------------------------------------------
    def _check_open(self) -> None:
        if self._closed:
            raise RuntimeError("recorder is closed")
        self._reap_writes()

    def _reap_writes(self, *, wait: bool = False) -> None:
        if self._write_error is not None:
            raise self._write_error
        while self._pending and (wait or self._pending[0].done()):
            self._finish_next_write()

    def _finish_next_write(self) -> None:
        pending = self._pending.popleft()
        try:
            pending.result()
        except BaseException as exc:
            self._write_error = exc
            raise

    def _flush_chunk(self) -> None:
        if not self._qpos_chunk:
            return
        name = f"chunk_{len(self._chunks):06d}.npz"
        args = (self.path / name, self._qpos_chunk, self._time_chunk, self._ball_chunk)
        try:
            if self._writer is None:
                self._write_chunk(*args)
            else:
                if len(self._pending) >= _MAX_PENDING_CHUNKS:
                    self._finish_next_write()
                self._pending.append(self._writer.submit(self._write_chunk, *args))
        except BaseException as exc:
            self._write_error = exc
            raise
        self._chunks.append(name)
        # Hand over the captured lists; the writer never sees active buffers.
        self._qpos_chunk, self._time_chunk, self._ball_chunk = [], [], []

    @staticmethod
    def _write_chunk(
        path: Path, qpos: list[np.ndarray], times: list[float], ball: list[np.ndarray]
    ) -> None:
        payload = {"qpos": np.stack(qpos), "sim_time": np.asarray(times, dtype=np.float64)}
        if ball:
            payload["ball"] = np.stack(ball)
        np.savez_compressed(path, **payload)

    def _write_jsonl(self, handle: TextIO, payload: Mapping[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n"
        try:
            handle.write(line)
        except OSError as exc:
            self._write_error = exc
            raise
