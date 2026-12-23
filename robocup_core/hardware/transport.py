"""Nonblocking single-peer framing for a simulated hardware seat."""

from __future__ import annotations

import socket
import struct
from collections import Counter
from contextlib import nullcontext
from threading import Condition, Lock, Thread
from typing import Any

import msgpack

VERSION = 1
HEADER = struct.Struct("!I")
MAX_COMMAND_BYTES = 8192
PRIORITY = ("game_controller", "state", "observation", "camera")


class SeatSendWorker:
    """One optional writer shared by the seat links owned by a match."""

    def __init__(self) -> None:
        self._ready = Condition()
        self._pending: dict[SeatLink, None] = {}
        self._working = False
        self._closed = False
        self._thread = Thread(target=self._run, name="hardware-send", daemon=True)
        self._thread.start()

    def request_flush(self, link: SeatLink) -> None:
        with self._ready:
            if not self._closed and link not in self._pending:
                self._pending[link] = None
                self._ready.notify_all()

    def _run(self) -> None:
        while True:
            with self._ready:
                self._ready.wait_for(lambda: self._closed or self._pending)
                if self._closed:
                    return
                link = next(iter(self._pending))
                del self._pending[link]
                self._working = True
            # A stalled or large frame must not monopolize the shared writer.
            more = link._flush_frames(max_writes=len(PRIORITY) + 1)
            with self._ready:
                if more and not self._closed:
                    self._pending[link] = None
                self._working = False
                self._ready.notify_all()

    def drain(self, *, timeout: float = 0.25) -> bool:
        """Wait for scheduled nonblocking attempts, not for the peer to drain TCP."""
        with self._ready:
            return self._ready.wait_for(lambda: not self._pending and not self._working, timeout)

    def close(self) -> None:
        with self._ready:
            self._closed = True
            self._pending.clear()
            self._ready.notify_all()
        self._thread.join()


class SeatLink:
    def __init__(self, host: str, port: int, *, send_worker: SeatSendWorker | None = None) -> None:
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._server.bind((host, port))
            self._server.listen(1)
            self._server.setblocking(False)
        except BaseException:
            self._server.close()
            raise
        self.address = self._server.getsockname()
        self._send_worker = send_worker
        self._write_lock = Lock() if send_worker is not None else nullcontext()
        self._peer: socket.socket | None = None
        self._write_failed = False
        self._encoding_error: Exception | None = None
        self._incoming = bytearray()
        self._queued: dict[str, dict[str, Any]] = {}
        self._ready_frames: dict[str, None] = {}
        self._backpressure = False
        self._sending: memoryview | None = None
        self._sending_kind = ""
        self.connections = 0
        self.frame_errors = 0
        self.write_stalls = 0
        self.frames_sent: Counter[str] = Counter()
        self.frames_replaced: Counter[str] = Counter()

    @property
    def connected(self) -> bool:
        return self._peer is not None and not self._write_failed

    def diagnostics(self) -> dict[str, Any]:
        """Describe local TCP activity, not remote receipt or ROS delivery."""
        with self._write_lock:
            return {
                "connections": self.connections,
                "frame_errors": self.frame_errors,
                "write_stalls": self.write_stalls,
                "frames_sent": dict(self.frames_sent),
                "frames_replaced": dict(self.frames_replaced),
            }

    def disconnect(self) -> None:
        with self._write_lock:
            if self._peer is not None:
                self._peer.close()
                self._peer = None
            self._write_failed = False
            self._encoding_error = None
            self._queued.clear()
            self._ready_frames.clear()
            self._backpressure = False
            self._sending = None
            self._sending_kind = ""
        self._incoming.clear()

    def close(self) -> None:
        self.disconnect()
        self._server.close()

    def receive(self) -> list[dict[str, Any]]:
        # Socket lifetime and command admission remain on the physics thread.
        if (error := self._encoding_error) is not None:
            raise error
        if self._write_failed:
            self.disconnect()
            return []
        try:
            if self._peer is None:
                peer, _ = self._server.accept()
                try:
                    peer.setblocking(False)
                    peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    peer.close()
                    raise
                with self._write_lock:
                    self._peer = peer
                self.connections += 1
            chunk = self._peer.recv(65536)
            if not chunk:
                self.disconnect()
                return []
            self._incoming.extend(chunk)
            records = self._decode()
            if self._write_failed:
                self.disconnect()
                return []
            return records
        except (BlockingIOError, InterruptedError):
            return []
        except (ValueError, TypeError, msgpack.UnpackException):
            self.frame_errors += 1
            self.disconnect()
            return []
        except OSError:
            self.disconnect()
            return []

    def _decode(self) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        cursor = 0
        while len(self._incoming) - cursor >= HEADER.size:
            (size,) = HEADER.unpack_from(self._incoming, cursor)
            if not 0 < size <= MAX_COMMAND_BYTES:
                raise ValueError("invalid command frame size")
            start = cursor + HEADER.size
            end = start + size
            if len(self._incoming) < end:
                break
            value = msgpack.unpackb(
                self._incoming[start:end], raw=False,
                max_array_len=31, max_map_len=16, max_bin_len=0, max_ext_len=0,
            )
            if not isinstance(value, dict):
                raise ValueError("hardware commands must be maps")
            messages.append(value)
            cursor = end
        del self._incoming[:cursor]
        return messages

    def publish(self, message: dict[str, Any]) -> None:
        """Queue a completed frame. Callers must not mutate it after publishing."""
        with self._write_lock:
            if not self.connected:
                return
            kind = message["type"]
            if kind not in PRIORITY:
                raise ValueError(f"unknown outbound frame type: {kind}")
            if kind in self._queued:
                self.frames_replaced[kind] += 1
                self._ready_frames.pop(kind, None)
            self._queued[kind] = message

    def flush(self) -> None:
        if self._send_worker is None:
            self._flush_frames()
            return
        with self._write_lock:
            if not self.connected or (self._sending is None and not self._queued):
                return
            # Keep the order of distinct flushes even if the writer wakes after both.
            for kind in PRIORITY:
                if kind in self._queued:
                    self._ready_frames[kind] = None
        self._send_worker.request_flush(self)

    def _flush_frames(self, max_writes: int | None = None) -> bool:
        """Return whether successful short writes used the worker's full turn."""
        while max_writes is None or max_writes > 0:
            with self._write_lock:
                peer = self._peer
                if peer is None or self._write_failed or self._encoding_error is not None:
                    return False
                worker = self._send_worker
                if worker is not None and worker._closed:
                    return False
                message = None
                if self._sending is None:
                    ready = self._queued if worker is None else self._ready_frames
                    if not ready:
                        self._backpressure = False
                        return False
                    if worker is None or self._backpressure:
                        kind = next(kind for kind in PRIORITY if kind in ready)
                    else:
                        kind = next(iter(ready))
                    if worker is not None:
                        del self._ready_frames[kind]
                    message = self._queued.pop(kind)
            if message is not None:
                # Encoding can be expensive for RGB-D. Never hold the lock while packing.
                try:
                    body = msgpack.packb(message, use_bin_type=True)
                    frame = memoryview(HEADER.pack(len(body)) + body)
                except Exception as exc:
                    if worker is None:
                        raise
                    with self._write_lock:
                        if self._peer is peer:
                            self._encoding_error = exc
                    return False
            with self._write_lock:
                if self._peer is not peer or (worker is not None and worker._closed):
                    return False
                if message is not None:
                    self._sending = frame
                    self._sending_kind = kind
                assert self._sending is not None
                try:
                    sent = peer.send(self._sending)
                except (BlockingIOError, InterruptedError):
                    self.write_stalls += 1
                    self._backpressure = True
                    return False
                except OSError:
                    sent = 0
                if not sent:
                    if worker is None:
                        self.disconnect()
                    else:
                        self._write_failed = True
                    return False
                self._sending = self._sending[sent:] if sent < len(self._sending) else None
                if self._sending is None:
                    self.frames_sent[self._sending_kind] += 1
                    self._sending_kind = ""
                    if worker is not None and not self._ready_frames:
                        self._backpressure = False
            if max_writes is not None:
                max_writes -= 1
        with self._write_lock:
            return self.connected and (self._sending is not None or bool(self._ready_frames))
