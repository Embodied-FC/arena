"""TCP contract checks for the shared hardware writer."""

import socket
from contextlib import ExitStack, closing
from threading import Event, current_thread
from time import monotonic, sleep

import msgpack
import pytest

from efc_arena.core.hardware.transport import HEADER, HardwareLink, HardwareSendWorker


def _connect(stack, link):
    peer = stack.enter_context(socket.create_connection(link.address, timeout=3))
    deadline = monotonic() + 3
    while not link.connected and monotonic() < deadline:
        link.receive()
        if not link.connected:
            sleep(0.001)
    assert link.connected
    return peer


def _receive_frames(link, peer, count, *, retry=True):
    data, frames = bytearray(), []
    peer.setblocking(False)
    deadline = monotonic() + 3
    while len(frames) < count and monotonic() < deadline:
        if retry:
            link.flush()
        try:
            chunk = peer.recv(65536)
        except BlockingIOError:
            sleep(0.001)
            continue
        assert chunk, "link closed before the expected frames arrived"
        data.extend(chunk)
        while len(data) >= HEADER.size:
            end = HEADER.size + HEADER.unpack_from(data)[0]
            if len(data) < end:
                break
            frames.append(msgpack.unpackb(data[HEADER.size:end], raw=False))
            del data[:end]
    assert len(frames) == count
    return frames


def test_shared_writer_keeps_flush_order_and_discards_previous_connection(monkeypatch):
    packing, resume = Event(), Event()
    encode = msgpack.packb
    write_threads = set()

    def pack(message, **kwargs):
        write_threads.add(current_thread())
        if message.get("stamp_ns") == 99:
            packing.set()
            assert resume.wait(3)
        return encode(message, **kwargs)

    monkeypatch.setattr(msgpack, "packb", pack)
    with ExitStack() as stack:
        writer = stack.enter_context(closing(HardwareSendWorker()))
        first = stack.enter_context(closing(HardwareLink("127.0.0.1", 0, send_worker=writer)))
        second = stack.enter_context(closing(HardwareLink("127.0.0.1", 0, send_worker=writer)))
        old_peer = _connect(stack, first)
        other_peer = _connect(stack, second)
        first.publish({"type": "camera", "stamp_ns": 99})
        first.flush()
        try:
            assert packing.wait(3)
            command = {"type": "cmd", "valid": False}
            body = encode(command, use_bin_type=True)
            old_peer.sendall(HEADER.pack(len(body)) + body)
            deadline = monotonic() + 1
            received = first.receive()
            while not received and monotonic() < deadline:
                sleep(0.001)
                received = first.receive()
            assert received == [command]
            first.publish({"type": "state", "stamp_ns": 100})
            first.flush()
            first.disconnect()
            new_peer = _connect(stack, first)
            first.publish({"type": "state", "stamp_ns": 1})
            first.flush()

            observation = {"type": "observation", "stamp_ns": 2}
            camera = {"type": "camera", "stamp_ns": 3}
            latest = {"type": "state", "stamp_ns": 4}
            second.publish(observation)
            second.flush()
            second.publish({"type": "state", "stamp_ns": 3})
            second.publish(camera)
            second.publish(latest)
            second.flush()
        finally:
            resume.set()
        assert _receive_frames(second, other_peer, 3) == [observation, latest, camera]
        assert _receive_frames(first, new_peer, 1) == [{"type": "state", "stamp_ns": 1}]
        assert first.diagnostics()["frames_sent"] == {"state": 1}
        assert second.diagnostics()["frames_replaced"] == {"state": 1}
        assert write_threads == {writer._thread}
    assert not writer._thread.is_alive()


def test_backpressure_preserves_partial_frame_and_other_seat_progress():
    with ExitStack() as stack:
        writer = stack.enter_context(closing(HardwareSendWorker()))
        slow = stack.enter_context(closing(HardwareLink("127.0.0.1", 0, send_worker=writer)))
        fast = stack.enter_context(closing(HardwareLink("127.0.0.1", 0, send_worker=writer)))
        slow_peer = _connect(stack, slow)
        fast_peer = _connect(stack, fast)

        slow._peer.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        first_camera = {"type": "camera", "data": b"x" * (2 * 1024 * 1024)}
        slow.publish(first_camera)
        slow.flush()
        deadline = monotonic() + 3
        while not slow.diagnostics()["write_stalls"] and monotonic() < deadline:
            slow.flush()
            sleep(0.001)
        assert slow.diagnostics()["write_stalls"] > 0
        assert slow.diagnostics()["frames_sent"] == {}

        latest_camera = {"type": "camera", "stamp_ns": 3}
        slow.publish({"type": "camera", "stamp_ns": 2})
        slow.flush()
        slow.publish(latest_camera)
        state = {"type": "state", "stamp_ns": 4}
        slow.publish(state)
        slow.flush()
        fast.publish(state)
        fast.flush()
        assert _receive_frames(fast, fast_peer, 1) == [state]
        assert _receive_frames(slow, slow_peer, 3) == [first_camera, state, latest_camera]
        assert slow.diagnostics()["frames_replaced"] == {"camera": 1}


def test_single_flush_drains_successful_short_writes(monkeypatch):
    send = socket.socket.send
    writes = []

    def short_send(peer, packet):
        writes.append(len(packet))
        return send(peer, packet[:8])

    with ExitStack() as stack:
        writer = stack.enter_context(closing(HardwareSendWorker()))
        link = stack.enter_context(closing(HardwareLink("127.0.0.1", 0, send_worker=writer)))
        peer = _connect(stack, link)
        monkeypatch.setattr(socket.socket, "send", short_send)
        state = {"type": "state", "data": [0.0] * 31}
        link.publish(state)
        link.flush()
        assert writer.drain(timeout=1.0)
        assert len(writes) > 5
        assert _receive_frames(link, peer, 1, retry=False) == [state]


def test_write_failure_invalidates_old_command_before_reconnect(monkeypatch):
    send = socket.socket.send

    with ExitStack() as stack:
        writer = stack.enter_context(closing(HardwareSendWorker()))
        link = stack.enter_context(closing(HardwareLink("127.0.0.1", 0, send_worker=writer)))
        peer = _connect(stack, link)
        broken_socket = link._peer

        def broken_pipe(sock, packet):
            if sock is broken_socket:
                raise BrokenPipeError()
            return send(sock, packet)

        monkeypatch.setattr(socket.socket, "send", broken_pipe)
        command = {"type": "cmd", "valid": False}
        body = msgpack.packb(command, use_bin_type=True)
        peer.sendall(HEADER.pack(len(body)) + body)
        state = {"type": "state", "stamp_ns": 1}
        link.publish(state)
        link.flush()
        assert writer.drain()
        assert not link.connected
        assert link.receive() == []
        new_peer = _connect(stack, link)
        link.publish(state)
        link.flush()
        assert writer.drain()
        assert _receive_frames(link, new_peer, 1, retry=False) == [state]
        assert link.diagnostics()["frames_sent"] == {"state": 1}
        assert link.diagnostics()["connections"] == 2


def test_encoding_error_is_reported_to_physics_without_killing_the_writer():
    with ExitStack() as stack:
        writer = stack.enter_context(closing(HardwareSendWorker()))
        faulty = stack.enter_context(closing(HardwareLink("127.0.0.1", 0, send_worker=writer)))
        working = stack.enter_context(closing(HardwareLink("127.0.0.1", 0, send_worker=writer)))
        _connect(stack, faulty)
        peer = _connect(stack, working)
        faulty.publish({"type": "observation", "unencodable": object()})
        faulty.flush()
        state = {"type": "state", "stamp_ns": 1}
        working.publish(state)
        working.flush()
        assert _receive_frames(working, peer, 1) == [state]
        with pytest.raises(TypeError, match="serialize"):
            faulty.receive()
