"""Issue one match's short-lived native hardware TLS identities."""

from __future__ import annotations

import argparse
from collections.abc import Iterable
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import ssl
import stat
import subprocess
from tempfile import TemporaryDirectory

SERVER_NAME = "arena.local"
_SEAT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}")
_FINGERPRINT = re.compile(r"[0-9a-f]{64}")
_OPENSSL_CONFIG = f"""\
[req]
distinguished_name = subject
[subject]
[authority]
basicConstraints = critical,CA:TRUE,pathlen:0
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
[server]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid:always
subjectAltName = DNS:{SERVER_NAME}
[client]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature
extendedKeyUsage = clientAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid:always
"""


def _seats(robot_ids: Iterable[str]) -> tuple[str, ...]:
    ids = tuple(robot_ids)
    if not ids or any(not isinstance(seat, str) or not _SEAT_ID.fullmatch(seat) for seat in ids):
        raise ValueError("Provide valid hardware seat IDs (letters, digits, underscores or hyphens)")
    if len({seat.lower() for seat in ids}) != len(ids):
        raise ValueError("Hardware seat IDs must be unique, including on case-insensitive filesystems")
    return ids


def _private_dir(path: Path) -> None:
    path.mkdir(mode=0o700)
    path.chmod(0o700)


def _private_write(path: Path, data: bytes) -> None:
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(data)


def issue(directory: Path | str, robot_ids: Iterable[str]) -> None:
    """Create a fresh private directory; hand out only the matching clients/<seat>."""
    ids = _seats(robot_ids)
    openssl = shutil.which("openssl")
    if openssl is None:
        raise RuntimeError("Issuing hardware seat identities requires openssl on PATH")

    def run(*args: str | Path, data: bytes | None = None) -> bytes:
        try:
            return subprocess.run(
                [openssl, *args], input=data if data is not None else b"",
                check=True, capture_output=True, timeout=15,
            ).stdout
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"openssl {args[0]} failed: {exc.stderr.decode(errors='replace').strip()}") from exc

    def key(path: Path) -> None:
        _private_write(path, run(
            "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256",
            "-pkeyopt", "ec_param_enc:named_curve",
        ))

    def serial() -> str:
        return f"0x{secrets.randbits(127) | (1 << 127):x}"

    directory = Path(directory)
    directory.mkdir(mode=0o700)
    try:
        directory.chmod(0o700)
        host, clients = directory / "server", directory / "clients"
        _private_dir(host)
        _private_dir(clients)
        pins = {}
        with TemporaryDirectory(prefix=".issuing-", dir=directory) as staging:
            config, ca_key = Path(staging) / "openssl.cnf", Path(staging) / "ca-key.pem"
            _private_write(config, _OPENSSL_CONFIG.encode("ascii"))
            key(ca_key)
            ca = run(
                "req", "-new", "-x509", "-sha256", "-days", "1", "-set_serial", serial(),
                "-config", config, "-extensions", "authority", "-key", ca_key,
                "-subj", f"/CN=Arena match {secrets.token_hex(8)}",
            )
            _private_write(host / "ca.pem", ca)

            def leaf(folder: Path, subject: str, role: str) -> bytes:
                private_key = folder / "key.pem"
                key(private_key)
                csr = run("req", "-new", "-sha256", "-key", private_key, "-config", config,
                          "-subj", f"/CN={subject}")
                cert = run(
                    "x509", "-req", "-sha256", "-days", "1", "-set_serial", serial(),
                    "-CA", host / "ca.pem", "-CAkey", ca_key, "-extfile", config, "-extensions", role,
                    data=csr,
                )
                _private_write(folder / "cert.pem", cert)
                return cert

            leaf(host, SERVER_NAME, "server")
            for seat in ids:
                folder = clients / seat
                _private_dir(folder)
                _private_write(folder / "ca.pem", ca)
                cert = leaf(folder, seat, "client")
                pins[seat] = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.decode("ascii"))).hexdigest()
        _private_write(host / "client-pins.json", (json.dumps(pins, sort_keys=True) + "\n").encode("ascii"))
    except BaseException:
        shutil.rmtree(directory)
        raise


def _require_private(path: Path, *, directory: bool = False) -> None:
    info = path.lstat()
    kind, mode = (stat.S_ISDIR, 0o700) if directory else (stat.S_ISREG, 0o600)
    if not kind(info.st_mode) or stat.S_IMODE(info.st_mode) != mode or info.st_uid != os.geteuid():
        raise ValueError(f"Hardware identity path must be owned by the host and private: {path}")


def server_options(directory: Path | str, robot_ids: Iterable[str]) -> dict[str, dict[str, ssl.SSLContext | bytes]]:
    """Load the host credentials and match the issuance-time pins to the exact roster."""
    ids = _seats(robot_ids)
    directory = Path(directory)
    host = directory / "server"
    for folder in (directory, host):
        _require_private(folder, directory=True)
    ca, cert, key, pin_file = (host / name for name in ("ca.pem", "cert.pem", "key.pem", "client-pins.json"))
    for file in (ca, cert, key, pin_file):
        _require_private(file)
    pins = json.loads(pin_file.read_text(encoding="ascii"))
    if not isinstance(pins, dict) or set(pins) != set(ids):
        raise ValueError("Issued hardware identities do not match the selected seat roster")
    if (any(not isinstance(pin, str) or not _FINGERPRINT.fullmatch(pin) for pin in pins.values())
            or len(set(pins.values())) != len(ids)):
        raise ValueError("Issued hardware seat fingerprints must be valid and unique")

    results = {}
    for seat in ids:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.verify_mode = ssl.CERT_REQUIRED
        context.options |= ssl.OP_NO_TICKET | ssl.OP_NO_RENEGOTIATION
        context.num_tickets = 0
        context.load_verify_locations(cafile=ca)
        context.load_cert_chain(cert, key)
        results[seat] = {"tls_context": context, "client_cert_sha256": bytes.fromhex(pins[seat])}
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    issuer = commands.add_parser("issue", help="create a new private identity directory")
    issuer.add_argument("directory", type=Path)
    issuer.add_argument("robot_ids", nargs="+")
    args = parser.parse_args()
    try:
        issue(args.directory, args.robot_ids)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
