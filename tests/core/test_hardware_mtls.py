"""Exercise seat admission over real sockets with freshly issued match certificates."""

import shutil
import socket
import ssl
from contextlib import ExitStack, closing
from time import monotonic, sleep

import msgpack
import pytest

from efc_arena.core.hardware import transport
from efc_arena.core.hardware.transport import HEADER, HardwareLink, HardwareSendWorker
from launcher.seat_identity import SERVER_NAME, issue, server_options


@pytest.fixture(scope="module")
def identities(tmp_path_factory):
    if not shutil.which("openssl"):
        pytest.skip("issuing match identities requires the openssl executable")
    path = tmp_path_factory.mktemp("hardware-mtls") / "identities"
    seats = ("blue_1", "red_1")
    issue(path, seats)

    def client(seat=None):
        context = ssl.create_default_context(
            ssl.Purpose.SERVER_AUTH, cafile=path / "server" / "ca.pem",
        )
        if seat is not None:
            folder = path / "clients" / seat
            context.load_cert_chain(folder / "cert.pem", folder / "key.pem")
        return context

    return server_options(path, seats)["blue_1"], client


def _frame(message):
    body = msgpack.packb(message, use_bin_type=True)
    return HEADER.pack(len(body)) + body


def _tls(link, context):
    with socket.create_connection(link.address, timeout=2) as raw:
        return context.wrap_socket(raw, server_hostname=SERVER_NAME)


def _until(test):
    deadline = monotonic() + 2
    while not test():
        assert monotonic() < deadline, "hardware TLS condition did not become true"
        sleep(0.001)


def _rejected(link, context, command):
    try:
        with _tls(link, context) as peer:
            # TLS 1.3 may finish on the client before the server verifies the leaf.
            peer.sendall(_frame(command))
            assert peer.recv(1) == b""
    except (ssl.SSLError, ConnectionResetError, BrokenPipeError):
        pass


def test_other_match_seat_missing_certificate_and_plaintext_are_rejected(identities):
    options, client = identities
    command = {"type": "cmd", "valid": False}
    with closing(HardwareLink("127.0.0.1", 0, **options)) as link:
        with socket.create_connection(link.address, timeout=2) as raw:
            raw.sendall(_frame(command))
            try:
                assert not raw.recv(1)
            except ConnectionResetError:
                pass
        _rejected(link, client(), command)
        _rejected(link, client("red_1"), command)
        _until(lambda: link.diagnostics()["authentication_failures"] == 3)
        assert link.receive() == []
        assert not link.connected
        assert link.connections == 0
        assert link.diagnostics()["frames_sent"] == {}


@pytest.mark.parametrize(
    ("shared_writer", "tls_version"),
    [(False, ssl.TLSVersion.TLSv1_2), (True, ssl.TLSVersion.TLSv1_3)],
)
def test_authenticated_seat_keeps_v1_framing_and_rechecks_reconnect(identities, shared_writer, tls_version):
    options, client = identities
    command = {"type": "cmd", "valid": False}
    state = {"type": "state", "version": 1, "stamp_ns": 1}
    with ExitStack() as stack:
        writer = stack.enter_context(closing(HardwareSendWorker())) if shared_writer else None
        link = stack.enter_context(closing(HardwareLink("127.0.0.1", 0, send_worker=writer, **options)))
        stalled = stack.enter_context(socket.create_connection(link.address, timeout=2))
        context = client("blue_1")
        context.minimum_version = context.maximum_version = tls_version
        with _tls(link, context) as peer:
            # Only the simulator can promote the authenticated socket to connected.
            assert not link.connected
            link.publish({"type": "state", "stamp_ns": 0})
            _until(lambda: not link.receive() and link.connected)
            link.publish(state)
            link.flush()
            with peer.makefile("rb") as stream:
                (size,) = HEADER.unpack(stream.read(HEADER.size))
                assert msgpack.unpackb(stream.read(size), raw=False) == state
            peer.sendall(_frame(command))
            _until(lambda: link.receive() == [command])

            # A partial command must never carry over to the next connection.
            peer.sendall(_frame(command)[:5])
            _until(lambda: not link.receive() and len(link._incoming) == 5)
            previous_session = peer.session
        assert stalled.recv(1) == b""
        _until(lambda: not link.receive() and not link.connected)
        _rejected(link, client("red_1"), command)
        _until(lambda: link.diagnostics()["authentication_failures"] == 1)
        assert link.connections == 1
        with socket.create_connection(link.address, timeout=2) as raw:
            with context.wrap_socket(raw, server_hostname=SERVER_NAME, session=previous_session) as peer:
                assert not peer.session_reused
                peer.sendall(_frame(command))
                _until(lambda: link.receive() == [command])
        assert link.connections == 2


def test_handshake_candidates_expire_and_cannot_occupy_the_seat(identities, monkeypatch):
    options, client = identities
    monkeypatch.setattr(transport, "_MAX_TLS_HANDSHAKES", 2)
    monkeypatch.setattr(transport, "_TLS_HANDSHAKE_TIMEOUT_S", 0.1)
    with closing(HardwareLink("127.0.0.1", 0, **options)) as link:
        with socket.create_connection(link.address, timeout=2) as stalled:
            # Timeout runs even when physics is not polling receive().
            assert stalled.recv(1) == b""
        _until(lambda: link.diagnostics()["authentication_failures"] == 1)
        assert not link.connected
        monkeypatch.setattr(transport, "_TLS_HANDSHAKE_TIMEOUT_S", 3.0)
        with ExitStack() as stack:
            stalled = [stack.enter_context(socket.create_connection(link.address, timeout=2)) for _ in range(2)]
            stack.enter_context(_tls(link, client("blue_1")))
            _until(lambda: not link.receive() and link.connected)
            assert [raw.recv(1) for raw in stalled] == [b"", b""]

        # Closing the link also joins the worker while an unauthenticated socket is pending.
        link.disconnect()
        with socket.create_connection(link.address, timeout=2) as stalled:
            link.close()
            try:
                assert stalled.recv(1) == b""
            except ConnectionResetError:
                pass
        assert not link._admission._thread.is_alive()


def test_tls_writer_resumes_a_large_frame_after_backpressure(identities):
    options, client = identities
    with ExitStack() as stack:
        writer = stack.enter_context(closing(HardwareSendWorker()))
        link = stack.enter_context(closing(HardwareLink("127.0.0.1", 0, send_worker=writer, **options)))
        with _tls(link, client("blue_1")) as peer:
            _until(lambda: not link.receive() and link.connected)
            link._peer.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            camera = {"type": "camera", "data": b"x" * (1024 * 1024)}
            link.publish(camera)
            link.flush()
            _until(lambda: link.diagnostics()["write_stalls"] > 0)

            command = {"type": "cmd", "valid": False}
            peer.sendall(_frame(command))
            _until(lambda: link.receive() == [command])

            peer.setblocking(False)
            wire = bytearray()

            def read_frame():
                link.flush()
                try:
                    data = peer.recv(65536)
                except ssl.SSLWantReadError:
                    return False
                assert data
                wire.extend(data)
                return len(wire) >= HEADER.size and len(wire) == HEADER.size + HEADER.unpack_from(wire)[0]

            _until(read_frame)
            assert msgpack.unpackb(wire[HEADER.size:], raw=False) == camera


def test_tls_configuration_cannot_fall_back_to_insecure_admission():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with pytest.raises(ValueError, match="fingerprint"):
        HardwareLink("127.0.0.1", 0, tls_context=context)
    with pytest.raises(ValueError, match="requires client certificates"):
        HardwareLink("127.0.0.1", 0, tls_context=context, client_cert_sha256=b"x" * 32)
