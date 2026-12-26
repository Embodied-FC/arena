"""Local capability-protected spectator truth, sampled on the simulation thread.

This separates interfaces, not OS users: processes under the same user are not
security-isolated. Do not pass the endpoint or token to player processes.
"""
from __future__ import annotations

import hmac
import json
import secrets
import socketserver
import threading
import time
from typing import Any, Mapping


def capture_truth(scene: Any, *, generation: int, player_numbers: Mapping[str, int]) -> dict:
    """Capture consistent physical state; call only from the simulation thread."""
    ball = scene.ball_position()
    velocity = scene.ball_velocity()
    robots = {}
    for spec in scene.robots:
        plant = scene.plant(spec.robot_id)
        position = plant.body_position()
        pose = scene.robot_pose(spec.robot_id)
        robots[spec.robot_id] = {
            "team_id": spec.team_id,
            "player_number": player_numbers.get(spec.robot_id),
            "position": list(position),
            "yaw": pose.yaw,
        }
    return {
        "schema_version": 1,
        "kind": "spectator_truth",
        "sim_time_s": scene.sim_time,
        "wall_time_ns": time.time_ns(),
        "generation": generation,
        "ball": None if ball is None else {
            "position": list(ball),
            "velocity": None if velocity is None else list(velocity),
        },
        "seats": robots,
    }


class _TCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = False
    daemon_threads = True


class TruthServer:
    """Stream the latest published snapshot to authenticated local clients."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._token = secrets.token_urlsafe(32)
        self._revision = 0
        self._payload: bytes | None = None
        self._closed = False
        self._server: _TCPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> tuple[str, int, str]:
        if self._server is not None or self._closed:
            raise RuntimeError("truth server already started or stopped")
        owner = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                self.connection.settimeout(3.0)
                try:
                    line = self.rfile.readline(4097)
                    if len(line) > 4096 or not line.endswith(b"\n"):
                        return
                    request = json.loads(line)
                    token = request.get("token") if isinstance(request, dict) else None
                    if not isinstance(token, str) or not hmac.compare_digest(token, owner._token):
                        return
                    revision = 0
                    while True:
                        with owner._condition:
                            owner._condition.wait_for(lambda: owner._closed or owner._revision != revision)
                            if owner._closed:
                                return
                            revision = owner._revision
                            payload = owner._payload
                        self.wfile.write(payload)
                        self.wfile.flush()
                except (OSError, TypeError, ValueError, UnicodeError):
                    return

        self._server = _TCPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True, name="spectator-truth")
        self._thread.start()
        host, port = self._server.server_address
        return host, port, self._token

    def publish(self, snapshot: Mapping[str, Any]) -> None:
        payload = (json.dumps(snapshot, allow_nan=False, separators=(",", ":")) + "\n").encode()
        with self._condition:
            if self._server is None or self._closed:
                raise RuntimeError("truth server is not running")
            self._payload = payload
            self._revision += 1
            self._condition.notify_all()

    def stop(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            if self._thread is not None:
                self._thread.join()
            self._server = None
