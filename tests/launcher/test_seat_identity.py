from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys

import pytest

from efc_arena.private_paths import require_private
from launcher.seat_identity import SERVER_NAME, issue, server_options

_SEATS = ("blue_1", "red_1")


@pytest.fixture
def match_identity(tmp_path):
    directory = tmp_path / "identity"
    issue(directory, _SEATS)
    return directory


def _client(ca, seat=None):
    context = ssl.create_default_context(cafile=ca)
    if seat is not None:
        context.load_cert_chain(seat / "cert.pem", seat / "key.pem")
    return context


def _handshake(server, client, server_name=SERVER_NAME):
    with ThreadPoolExecutor(max_workers=1) as pool:
        inbound, outbound = socket.socketpair()
        with inbound, outbound:
            inbound.settimeout(3)
            outbound.settimeout(3)

            def accept():
                with server.wrap_socket(inbound, server_side=True) as connection:
                    cert = connection.getpeercert(binary_form=True)
                    connection.sendall(b"\0")
                    return hashlib.sha256(cert).digest()

            future = pool.submit(accept)
            try:
                with client.wrap_socket(outbound, server_hostname=server_name) as connection:
                    ack = connection.recv(1)
                    leaf = connection.getpeercert() if ack else None
            except (ssl.SSLError, ConnectionResetError, ConnectionAbortedError) as client_error:
                # Winsock can reset the client before it reads the TLS 1.3 alert.
                # Require an actual TLS rejection, never accept a reset alone.
                server_error = future.exception()
                if isinstance(server_error, ssl.SSLError):
                    raise server_error from client_error
                assert isinstance(server_error, (ConnectionResetError, ConnectionAbortedError))
                raise
            if not ack:
                future.result()  # Propagate a server-side TLS rejection on EOF.
            assert ack == b"\0"
            return future.result(), leaf


def test_match_ca_requires_a_client_identity_and_returns_the_issued_seat_pin(match_identity, tmp_path):
    paths = match_identity / "clients"
    blue, red = (paths / seat for seat in _SEATS)
    options = server_options(match_identity, _SEATS)
    blue_server = options["blue_1"]["tls_context"]
    peer, leaf = _handshake(blue_server, _client(blue / "ca.pem", blue))
    assert peer == options["blue_1"]["client_cert_sha256"]
    assert 0 < ssl.cert_time_to_seconds(leaf["notAfter"]) - ssl.cert_time_to_seconds(leaf["notBefore"]) <= 86_400

    peer, _ = _handshake(blue_server, _client(red / "ca.pem", red))
    assert peer == options["red_1"]["client_cert_sha256"]
    assert peer != options["blue_1"]["client_cert_sha256"]

    with pytest.raises(ssl.SSLError):
        _handshake(blue_server, _client(blue / "ca.pem"))
    with pytest.raises(ssl.SSLError):
        _handshake(blue_server, _client(blue / "ca.pem", blue), "different.local")

    other_match = tmp_path / "other-match"
    issue(other_match, _SEATS)
    other_blue = other_match / "clients" / "blue_1"
    # Give the client the right host CA; the host must still reject its foreign certificate.
    with pytest.raises(ssl.SSLError):
        _handshake(blue_server, _client(blue / "ca.pem", other_blue))


def test_server_roster_is_fixed_at_issuance_and_private(match_identity, tmp_path):
    options = server_options(match_identity, reversed(_SEATS))
    assert options.keys() == set(_SEATS)
    with pytest.raises(ValueError, match="roster"):
        server_options(match_identity, ("blue_1",))
    with pytest.raises(ValueError, match="roster"):
        server_options(match_identity, (*_SEATS, "blue_2"))

    require_private(match_identity, directory=True)
    for path in match_identity.rglob("*"):
        require_private(path, directory=path.is_dir())
    assert not list(match_identity.rglob("ca-key.pem"))
    assert not list(match_identity.glob(".issuing-*"))

    # Distribution can move cert bundles, and changes there cannot change host pins.
    (match_identity / "clients").rename(tmp_path / "dispatched")
    reloaded = server_options(match_identity, _SEATS)
    assert all(reloaded[seat]["client_cert_sha256"] == options[seat]["client_cert_sha256"] for seat in _SEATS)
    host_key = match_identity / "server/key.pem"
    if os.name == "nt":
        subprocess.run(["icacls", host_key, "/grant", "*S-1-1-0:(R)"],
                       check=True, capture_output=True, timeout=10)
    else:
        host_key.chmod(0o644)
    with pytest.raises(ValueError, match="private"):
        server_options(match_identity, _SEATS)


def test_issue_cli_creates_only_a_new_directory(tmp_path):
    script = Path(__file__).resolve().parents[2] / "launcher/seat_identity.py"
    directory = tmp_path / "match"
    command = (sys.executable, script, "issue", directory, *_SEATS)
    subprocess.run(command, check=True, capture_output=True, timeout=20)
    pin_file = directory / "server/client-pins.json"
    original = pin_file.read_bytes()
    result = subprocess.run(command, capture_output=True, timeout=20)
    assert result.returncode != 0
    assert pin_file.read_bytes() == original

    for invalid in (("blue_1", "../other"), ("blue_1", "BLUE_1"), ("/tmp/blue_1",)):
        rejected = tmp_path / "invalid"
        with pytest.raises(ValueError, match="seat IDs"):
            issue(rejected, invalid)
        assert not os.path.lexists(rejected)
