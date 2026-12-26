"""Exercise one Arena seat on a test field. This is not a balance controller."""

import argparse
import json
from pathlib import Path
import socket
import ssl
import struct

import msgpack

HEADER = struct.Struct("!I")
MAX_FRAME = 16 * 1024 * 1024


def send_commands(peer, seat):
    # The handshake has a timeout. A paused simulation may be silent indefinitely.
    peer.settimeout(None)
    joints = seat["hardware"]["joints"]
    names = [joint["name"] for joint in joints]
    n = len(joints)
    kp = [joint["default_kp"] for joint in joints]
    kd = [joint["default_kd"] for joint in joints]
    previous = None
    reported = None
    with peer.makefile("rb") as stream:
        try:
            while True:
                header = stream.read(HEADER.size)
                if not header:
                    if reported is None:
                        raise EOFError("seat closed before sending state; check the endpoint and identity")
                    break
                if len(header) != HEADER.size:
                    raise EOFError("incomplete frame header")
                (size,) = HEADER.unpack(header)
                if not 0 < size <= MAX_FRAME:
                    raise ValueError("invalid frame size")
                body = stream.read(size)
                if len(body) != size:
                    raise EOFError("incomplete message body")
                state = msgpack.unpackb(body, raw=False)
                if state["type"] != "state":
                    continue
                if state["version"] != 1 or state["joint_names"] != names or len(state["q"]) != n:
                    raise ValueError("state does not match this seat's hardware description")
                generation = state["generation"]
                key = generation, state.get("permission_epoch", -1), state["stamp_ns"]
                if previous is not None and key <= previous:
                    continue
                previous = key
                cmd = {
                    "type": "cmd", "version": 1, "valid": True, "cmd_type": 1,
                    "generation": generation, "q": state["q"], "dq": [0.0] * n,
                    "tau": [0.0] * n, "kp": kp, "kd": kd,
                    "mode": [1] * n, "weight": [1.0] * n,
                }
                if "permission_epoch" in state:
                    cmd.update(permission_epoch=state["permission_epoch"],
                               restricted=state["restricted"], source_stamp_ns=state["stamp_ns"])
                encoded = msgpack.packb(cmd, use_bin_type=True)
                peer.sendall(HEADER.pack(len(encoded)) + encoded)
                progress = generation, state["warmup"]
                if progress != reported:
                    print(f"joints={n}, generation={generation}, warmup={state['warmup']}", flush=True)
                    reported = progress
        except (BrokenPipeError, ConnectionResetError, ssl.SSLEOFError):
            # A match host may close its socket without TLS close_notify.
            if reported is None:
                raise
    print("Seat disconnected. Check match_result.json for the outcome.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("endpoints", type=Path)
    parser.add_argument("robot_id")
    parser.add_argument("--identity", type=Path)
    args = parser.parse_args()
    seat = json.loads(args.endpoints.read_text(encoding="utf-8"))[args.robot_id]
    context = None
    if seat.get("transport") == "mtls":
        if args.identity is None:
            parser.error("this seat requires --identity CLIENT_DIR")
        context = ssl.create_default_context(cafile=str(args.identity / "ca.pem"))
        context.load_cert_chain(args.identity / "cert.pem", args.identity / "key.pem")
    elif args.identity is not None or "transport" in seat:
        parser.error("the selected endpoint does not advertise mTLS")
    with socket.create_connection((seat["host"], seat["port"]), timeout=5) as tcp:
        tcp.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if context is None:
            send_commands(tcp, seat)
        else:
            with context.wrap_socket(tcp, server_hostname="arena.local") as peer:
                send_commands(peer, seat)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
