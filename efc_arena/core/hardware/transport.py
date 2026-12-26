"""Nonblocking single-peer framing and optional TLS admission for virtual hardware."""

from __future__ import annotations

import selectors
import socket
import ssl
import struct
from collections import Counter
from collections.abc import Callable
from contextlib import nullcontext
from hashlib import sha256
from hmac import compare_digest
from threading import Condition, Lock, Thread
from time import monotonic
from typing import Any

import msgpack

VERSION = 1
HEADER = struct.Struct("!I")
MAX_COMMAND_BYTES = 8192
PRIORITY = ("state", "observation", "camera")
_MAX_PENDING_REJECTIONS = 8
_MAX_TLS_HANDSHAKES = 8
_TLS_HANDSHAKE_TIMEOUT_S = 3.0
_RECEIVE_LIMIT_BYTES = 65536
_MAX_TLS_READS_PER_POLL = 16
_TLS_WRITE_CHUNK_BYTES = 65536
_IO_RETRY = (BlockingIOError, InterruptedError, ssl.SSLWantReadError, ssl.SSLWantWriteError)


class _TLSAdmission:
    """Verify clients off the simulation thread, then hand off a single socket."""

    def __init__(self, server: socket.socket, context: ssl.SSLContext, pin: bytes) -> None:
        self._server = server
        self._context = context
        self._pin = pin
        self._lock = Lock()
        self._ready: ssl.SSLSocket | None = None
        self._occupied = False
        self._closed = False
        self._epoch = 0
        self.rejected = 0
        self.auth_failures = 0
        self._selector = selectors.DefaultSelector()
        try:
            self._wake_read, self._wake_write = socket.socketpair()
            try:
                self._wake_read.setblocking(False)
                self._wake_write.setblocking(False)
                self._selector.register(self._server, selectors.EVENT_READ)
                self._selector.register(self._wake_read, selectors.EVENT_READ)
                self._thread = Thread(target=self._run, name="hardware-auth", daemon=True)
                self._thread.start()
            except BaseException:
                self._wake_read.close()
                self._wake_write.close()
                raise
        except BaseException:
            self._selector.close()
            raise

    def take(self) -> ssl.SSLSocket | None:
        with self._lock:
            ready, self._ready = self._ready, None
            return ready

    def _wake(self) -> None:
        try:
            self._wake_write.send(b"\0")
        except BlockingIOError:
            pass  # An earlier wake is still pending.

    def reset(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._epoch += 1
            self._occupied = False
            ready, self._ready = self._ready, None
        if ready is not None:
            ready.close()
        self._wake()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            ready, self._ready = self._ready, None
        if ready is not None:
            ready.close()
        self._wake()
        self._thread.join()
        self._wake_read.close()
        self._wake_write.close()

    def _run(self) -> None:
        pending: dict[ssl.SSLSocket, tuple[float, int]] = {}
        with self._selector as selector:
            def drop(peer: ssl.SSLSocket, *, auth_failure: bool = False) -> None:
                selector.unregister(peer)
                del pending[peer]
                peer.close()
                self.rejected += 1
                self.auth_failures += auth_failure

            try:
                while True:
                    with self._lock:
                        if self._closed:
                            return
                        epoch = self._epoch
                    now = monotonic()
                    for peer, (deadline, candidate_epoch) in list(pending.items()):
                        if deadline <= now or candidate_epoch != epoch:
                            drop(peer, auth_failure=deadline <= now)
                    timeout = min((deadline - now for deadline, _ in pending.values()), default=None)
                    events = selector.select(timeout)
                    # Let connections already making progress finish before accepting more.
                    for key, _ in events:
                        peer = key.fileobj
                        if peer is self._wake_read:
                            self._wake_read.recv(4096)
                        if peer not in pending:
                            continue
                        deadline, candidate_epoch = pending[peer]
                        if monotonic() >= deadline:
                            drop(peer, auth_failure=True)
                            continue
                        try:
                            peer.do_handshake()
                            leaf = peer.getpeercert(binary_form=True)
                        except ssl.SSLWantReadError:
                            selector.modify(peer, selectors.EVENT_READ)
                            continue
                        except ssl.SSLWantWriteError:
                            selector.modify(peer, selectors.EVENT_WRITE)
                            continue
                        except OSError:
                            drop(peer, auth_failure=True)
                            continue
                        if (
                            not leaf or not compare_digest(sha256(leaf).digest(), self._pin)
                            or monotonic() >= deadline
                        ):
                            drop(peer, auth_failure=True)
                            continue
                        selector.unregister(peer)
                        del pending[peer]
                        with self._lock:
                            admitted = not self._closed and not self._occupied and self._epoch == candidate_epoch
                            if admitted:
                                self._ready = peer
                                self._occupied = True
                        if admitted:
                            for other in list(pending):
                                drop(other)
                        else:
                            peer.close()
                            self.rejected += 1
                    if any(key.fileobj is self._server for key, _ in events):
                        self._accept(selector, pending, drop)
            finally:
                for peer in list(pending):
                    drop(peer)

    def _accept(
        self,
        selector: selectors.BaseSelector,
        pending: dict[ssl.SSLSocket, tuple[float, int]],
        drop: Callable[[ssl.SSLSocket], None],
    ) -> None:
        for _ in range(_MAX_PENDING_REJECTIONS):
            try:
                raw, _ = self._server.accept()
            except ConnectionAbortedError:
                continue
            except OSError:
                return
            with self._lock:
                occupied = self._closed or self._occupied
                epoch = self._epoch
            if occupied:
                raw.close()
                self.rejected += 1
                continue
            try:
                raw.setblocking(False)
                raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                peer = self._context.wrap_socket(raw, server_side=True, do_handshake_on_connect=False)
            except (OSError, ValueError):
                raw.close()
                self.rejected += 1
                self.auth_failures += 1
                continue
            if len(pending) == _MAX_TLS_HANDSHAKES:
                drop(next(iter(pending)))
            try:
                selector.register(peer, selectors.EVENT_READ)
            except OSError:
                peer.close()
                self.rejected += 1
                continue
            pending[peer] = monotonic() + _TLS_HANDSHAKE_TIMEOUT_S, epoch


class HardwareSendWorker:
    """One optional writer shared by the hardware links owned by a match."""

    def __init__(self) -> None:
        self._ready = Condition()
        self._pending: dict[HardwareLink, None] = {}
        self._working = False
        self._closed = False
        self._thread = Thread(target=self._run, name="hardware-send", daemon=True)
        self._thread.start()

    def request_flush(self, link: HardwareLink) -> None:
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


class HardwareLink:
    def __init__(
        self, host: str, port: int, *, send_worker: HardwareSendWorker | None = None,
        command_array_limit: int = MAX_COMMAND_BYTES, max_command_bytes: int = MAX_COMMAND_BYTES,
        tls_context: ssl.SSLContext | None = None, client_cert_sha256: bytes | None = None,
    ) -> None:
        if type(command_array_limit) is not int or command_array_limit < 0:
            raise ValueError("command array limit must be a nonnegative integer")
        if type(max_command_bytes) is not int or not 0 < max_command_bytes < (1 << 32):
            raise ValueError("maximum command bytes must fit in the frame header")
        if (tls_context is None) != (client_cert_sha256 is None):
            raise ValueError("hardware TLS requires a server context and client certificate fingerprint")
        if tls_context is not None and (
            tls_context.protocol != ssl.PROTOCOL_TLS_SERVER
            or tls_context.verify_mode != ssl.CERT_REQUIRED
            or tls_context.post_handshake_auth
            or not isinstance(client_cert_sha256, bytes)
            or len(client_cert_sha256) != sha256().digest_size
        ):
            raise ValueError("hardware TLS requires client certificates at handshake and a SHA-256 fingerprint")
        self._command_array_limit = command_array_limit
        self._max_command_bytes = max_command_bytes
        self._admission: _TLSAdmission | None = None
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._server.bind((host, port))
            self._server.listen(1 if tls_context is None else 2 * _MAX_TLS_HANDSHAKES)
            self._server.setblocking(False)
            if tls_context is not None:
                assert client_cert_sha256 is not None
                self._admission = _TLSAdmission(self._server, tls_context, client_cert_sha256)
        except BaseException:
            self._server.close()
            raise
        self.address = self._server.getsockname()
        self._send_worker = send_worker
        self._write_lock = Lock() if send_worker is not None or tls_context is not None else nullcontext()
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
        self._rejected_connections = 0
        self.frame_errors = 0
        self.write_stalls = 0
        self.frames_sent: Counter[str] = Counter()
        self.frames_replaced: Counter[str] = Counter()

    @property
    def connected(self) -> bool:
        return self._peer is not None and not self._write_failed

    @property
    def rejected_connections(self) -> int:
        return self._rejected_connections + (0 if self._admission is None else self._admission.rejected)

    def diagnostics(self) -> dict[str, Any]:
        """Describe local TCP activity, not remote receipt or ROS delivery."""
        with self._write_lock:
            result = {
                "connections": self.connections,
                "rejected_connections": self.rejected_connections,
                "frame_errors": self.frame_errors,
                "write_stalls": self.write_stalls,
                "frames_sent": dict(self.frames_sent),
                "frames_replaced": dict(self.frames_replaced),
            }
            if self._admission is not None:
                result["authentication_failures"] = self._admission.auth_failures
            return result

    def disconnect(self) -> None:
        with self._write_lock:
            self._disconnect_locked()

    def _disconnect_locked(self) -> None:
        if self._peer is not None:
            if self._admission is None:
                self._reject_pending_connections()
            self._peer.close()
            self._peer = None
        if self._admission is not None:
            self._admission.reset()
        self._write_failed = False
        self._encoding_error = None
        self._queued.clear()
        self._ready_frames.clear()
        self._backpressure = False
        self._sending = None
        self._sending_kind = ""
        self._incoming.clear()

    def close(self) -> None:
        if self._admission is not None:
            self._admission.close()
        self.disconnect()
        self._server.close()

    def _reject_pending_connections(self) -> None:
        """Reject waiting peers while the admitted peer still owns the endpoint."""
        for _ in range(_MAX_PENDING_REJECTIONS):
            try:
                peer, _ = self._server.accept()
            except ConnectionAbortedError:
                continue
            except OSError:
                return
            peer.close()
            self._rejected_connections += 1

    def receive(self) -> list[dict[str, Any]]:
        # Socket lifetime and command admission remain on the physics thread.
        if (error := self._encoding_error) is not None:
            raise error
        if self._write_failed:
            self.disconnect()
            return []
        admission = self._admission
        try:
            if self._peer is None:
                if admission is None:
                    peer, _ = self._server.accept()
                    try:
                        peer.setblocking(False)
                        peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    except OSError:
                        peer.close()
                        raise
                else:
                    peer = admission.take()
                    if peer is None:
                        return []
                with self._write_lock:
                    self._peer = peer
                    self.connections += 1
            if admission is None:
                self._reject_pending_connections()
                chunk = self._peer.recv(_RECEIVE_LIMIT_BYTES)
            else:
                chunk = self._read_tls()
            if not chunk:
                self.disconnect()
                return []
            self._incoming.extend(chunk)
            records = self._decode()
            if self._write_failed:
                self.disconnect()
                return []
            return records
        except _IO_RETRY:
            return []
        except (ValueError, TypeError, msgpack.UnpackException):
            self.frame_errors += 1
            self.disconnect()
            return []
        except OSError:
            self.disconnect()
            return []

    def _read_tls(self) -> bytes | bytearray:
        # An SSL read returns at most one record; commands may arrive faster
        # than the physics polls. Drain a bounded batch under the socket lock.
        data = bytearray()
        with self._write_lock:
            assert self._peer is not None
            for _ in range(_MAX_TLS_READS_PER_POLL):
                try:
                    chunk = self._peer.recv(_RECEIVE_LIMIT_BYTES - len(data))
                except _IO_RETRY:
                    if not data:
                        raise
                    break
                if not chunk:
                    # An observed disconnect discards this session's unread commands.
                    return b""
                data.extend(chunk)
                if len(data) >= _RECEIVE_LIMIT_BYTES:
                    break
        return data

    def _decode(self) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        cursor = 0
        while len(self._incoming) - cursor >= HEADER.size:
            (size,) = HEADER.unpack_from(self._incoming, cursor)
            if not 0 < size <= self._max_command_bytes:
                raise ValueError("invalid command frame size")
            start = cursor + HEADER.size
            end = start + size
            if len(self._incoming) < end:
                break
            value = msgpack.unpackb(
                self._incoming[start:end], raw=False,
                max_array_len=self._command_array_limit, max_map_len=16, max_bin_len=0, max_ext_len=0,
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
        # Successful partial writes already requeue the writer. The simulator
        # is the sole publisher; on empty substeps it needn't contend with
        # each TLS write of a large camera frame. A stalled write needs a retry.
        if not self._queued and not self._backpressure:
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
                # Bound how much TLS record work the writer does while blocking reads.
                packet = self._sending if self._admission is None else self._sending[:_TLS_WRITE_CHUNK_BYTES]
                try:
                    sent = peer.send(packet)
                except _IO_RETRY:
                    self.write_stalls += 1
                    self._backpressure = True
                    return False
                except OSError:
                    sent = 0
                if not sent:
                    if worker is None:
                        self._disconnect_locked()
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
