"""WebSocket connection used by the browser player.

This server keeps one :class:`PilotSessionManager`
session per connection and pushes the seat observation at ``push_hz`` while
accepting commands on the same socket.

Protocol (JSON text frames)::

    client -> {"type": "claim", "seat": ..., "pilot_id": ..., "kind": ..., "force": bool}
    server -> {"type": "hello", "token": ..., "capabilities": ...}

    client -> {"type": "command", "id": 7, "command": {"skill": ..., "seq": 7}}
    server -> {"type": "result", "id": 7, "data": {"accepted": true, "seq": 7}}
    server -> {"type": "observation", "data": {...}}   # pushed every 1/push_hz
    server -> {"type": "receipt", "data": {...}}       # pushed when it changes
    server -> {"type": "error", "error": {"code": ..., "message": ...}}

``websockets`` is an optional dependency: only this module needs it.
"""

from __future__ import annotations

import json
import socket
import threading
from typing import Any

from ._player_payloads import observation_payload, receipt_payload
from ._player_session import PilotSessionManager, SessionError

try:  # pragma: no cover - exercised by the import test
    from websockets.exceptions import ConnectionClosed
    from websockets.sync.server import serve
except ImportError:  # pragma: no cover - optional dependency
    ConnectionClosed = Exception  # type: ignore[assignment,misc]
    serve = None  # type: ignore[assignment]


class WebSocketUnavailable(RuntimeError):
    pass


class PilotWebSocketServer:
    """Push-based pilot transport over localhost WebSocket."""

    def __init__(
        self,
        manager: PilotSessionManager,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        push_hz: float = 20.0,
        claim_timeout_s: float = 10.0,
        max_message_bytes: int = 1 << 20,
    ) -> None:
        if serve is None:
            raise WebSocketUnavailable("the 'websockets' package is required for the WS transport")
        if push_hz <= 0.0:
            raise ValueError("push_hz must be positive")
        self._manager = manager
        self._host = host
        self._port = int(port)
        self._period = 1.0 / float(push_hz)
        self._claim_timeout = float(claim_timeout_s)
        self._max_message = int(max_message_bytes)
        self._server = None
        self._thread: threading.Thread | None = None
        self._sock: socket.socket | None = None

    # -- lifecycle -------------------------------------------------------
    @property
    def port(self) -> int:
        return self._port

    @property
    def url(self) -> str:
        return f"ws://{self._host}:{self._port}"

    def start(self, *, origins=None) -> str:
        if self._server is not None:
            return self.url
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self._host, self._port))
        sock.listen()
        self._port = int(sock.getsockname()[1])
        self._sock = sock
        self._server = serve(
            self._handle,
            sock=sock,
            compression=None,
            max_size=self._max_message,
            origins=origins,
        )
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="pilot-ws", daemon=True
        )
        self._thread.start()
        return self.url

    def stop(self) -> None:
        if self._server is None:
            return
        self._server.shutdown()
        self._server = None
        self._manager.clear()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        self._thread = None
        self._sock = None

    # -- connection handler ----------------------------------------------
    def _handle(self, connection) -> None:
        token: str | None = None
        session = None
        try:
            server = self._server
            claim = self._read_claim(connection)
            if server is None or self._server is not server:
                return
            session, hello = self._manager.open(
                str(claim["seat"]),
                pilot_id=str(claim["pilot_id"]),
                kind=str(claim.get("kind", "llm_agent")),
                display_name=str(claim.get("display_name", "")),
                force=bool(claim.get("force", False)),
            )
            token = session.token
            if self._server is not server:
                return
            self._send(connection, {"type": "hello", "token": token, **hello})
            last_receipt: tuple[str, int, str] | None = None
            while True:
                try:
                    raw = connection.recv(timeout=self._period)
                except TimeoutError:
                    raw = None
                if raw is not None:
                    message = self._parse(raw)
                    if message.get("type") == "release":
                        self._manager.close(token, str(message.get("reason", "client_release")))
                        self._send(
                            connection, {"type": "result", "id": message.get("id"), "data": {"released": True}}
                        )
                        break
                    try:
                        result = self._manager.handle(token, message)
                        self._send(
                            connection,
                            {"type": "result", "id": message.get("id"), "data": result},
                        )
                    except SessionError as exc:
                        self._send(connection, {"type": "error", "id": message.get("id"), "error": exc.to_payload()})
                        if exc.code in ("unauthorized", "not_authority"):
                            break
                self._manager.validate(token)
                observation = session.gateway.observation
                if observation is not None:
                    self._send(
                        connection,
                        {"type": "observation", "data": observation_payload(observation)},
                    )
                receipt = session.gateway.latest_receipt
                if receipt is not None:
                    signature = (receipt.skill, receipt.seq, receipt.phase.value)
                    if signature != last_receipt:
                        last_receipt = signature
                        self._send(connection, {"type": "receipt", "data": receipt_payload(receipt)})
        except ConnectionClosed:
            pass
        except SessionError as exc:
            self._safe_error(connection, exc)
        except Exception as exc:  # pragma: no cover - defensive
            self._safe_error(connection, SessionError("internal_error", str(exc)))
        finally:
            if token is not None:
                self._manager.close(token, "connection_closed")

    # -- helpers ---------------------------------------------------------
    def _read_claim(self, connection) -> dict[str, Any]:
        try:
            raw = connection.recv(timeout=self._claim_timeout)
        except TimeoutError as exc:
            raise SessionError("claim_timeout", "no claim message received") from exc
        message = self._parse(raw)
        if message.get("type") != "claim":
            raise SessionError("expected_claim", "first message must be a claim")
        for field_name in ("seat", "pilot_id"):
            if not isinstance(message.get(field_name), str) or not message[field_name]:
                raise SessionError("invalid_claim", f"claim.{field_name} is required")
        return message

    @staticmethod
    def _parse(raw: str | bytes) -> dict[str, Any]:
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise SessionError("invalid_json", str(exc)) from exc
        if not isinstance(payload, dict):
            raise SessionError("invalid_json", "message must be an object")
        return payload

    @staticmethod
    def _send(connection, payload: dict[str, Any]) -> None:
        connection.send(json.dumps(payload, allow_nan=False))

    def _safe_error(self, connection, error: SessionError) -> None:
        try:
            self._send(connection, {"type": "error", "error": error.to_payload()})
        except Exception:  # pragma: no cover - socket already gone
            pass
