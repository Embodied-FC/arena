"""Bounded, synchronous JSON transport to the official Arena GameController."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from io import BufferedReader
import json
import os
from queue import Empty, SimpleQueue
import shutil
import subprocess
import weakref
from pathlib import Path
from threading import Lock, Thread
from typing import Any

_ROOT = Path(__file__).resolve().parents[3]
_BINARY_NAME = "arena-gc.exe" if os.name == "nt" else "arena-gc"
_SOURCE_BINARY = _ROOT / "gc" / "target" / "release" / _BINARY_NAME
_MAX_REPLY_BYTES = 1_048_576


def resolve_gc_binary(binary: Path | None = None) -> Path:
    if binary is not None:
        return Path(binary)
    if override := os.environ.get("EFC_ARENA_GC_BINARY"):
        return Path(override)
    bundled = _ROOT / ("gc" if os.name == "nt" else "bin") / _BINARY_NAME
    for candidate in (bundled, _SOURCE_BINARY):
        if candidate.is_file():
            return candidate
    on_path = shutil.which(_BINARY_NAME)
    return Path(on_path) if on_path else _SOURCE_BINARY


DEFAULT_GC_BINARY = resolve_gc_binary()


class GameControllerUnavailable(RuntimeError):
    """No valid reply was received; the match must stop."""


class GameControllerRejected(ValueError):
    """The rule authority declined a command and is still available."""


def _close_process(process: subprocess.Popen, send: SimpleQueue, io_thread: Thread) -> None:
    try:
        if process.stdin is not None:
            process.stdin.close()
        # The GC keeps its official sender alive for a final UDP heartbeat on EOF.
        process.wait(timeout=1.5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    finally:
        send.put(None)
        # A custom command could leave another process holding its pipes.
        # Do not allow an out-of-contract child to block host cleanup.
        io_thread.join(timeout=0.25)


def _exchange(stdin, stdout, send, receive):
    # Windows select works only with sockets. The I/O thread keeps anonymous
    # pipes and the same bounded request time on every supported platform.
    with BufferedReader(stdout) as stream:
        while (raw := send.get()) is not None:
            try:
                remaining = memoryview(raw)
                while remaining:
                    sent = stdin.write(remaining)
                    if not sent:
                        raise OSError("could not send a complete GameController request")
                    remaining = remaining[sent:]
                reply = stream.readline(_MAX_REPLY_BYTES + 1)
                if not reply.endswith(b"\n") or len(reply) > _MAX_REPLY_BYTES:
                    raise OSError("missing or oversized GameController reply")
            except (OSError, ValueError) as exc:
                receive.put(exc)
                return
            receive.put(reply)


class ControllerProcess:
    """One outstanding request per child, with automatic process reaping."""

    def __init__(self, binary: Path | None = None, *, command: Sequence[str] | None = None) -> None:
        if command is None:
            command = [str(resolve_gc_binary(binary).expanduser().resolve())]
        elif isinstance(command, (str, bytes)) or not command:
            raise ValueError("GC command must be a nonempty argument list")
        try:
            self.process = subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0,
            )
        except OSError as exc:
            raise GameControllerUnavailable(
                f"cannot start official GameController with {command[0]}: {exc}; "
                "build with ./tools/build_game_controller.sh or set EFC_ARENA_GC_BINARY"
            ) from exc
        self._id = 0
        self._lock = Lock()
        self._send, self._receive = SimpleQueue(), SimpleQueue()
        io_thread = Thread(
            target=_exchange, args=(self.process.stdin, self.process.stdout, self._send, self._receive),
            daemon=True, name="official-gc-transport",
        )
        io_thread.start()
        self._reap = weakref.finalize(self, _close_process, self.process, self._send, io_thread)

    def request(self, op: str, **params: Any) -> dict[str, Any]:
        with self._lock:
            if not self._reap.alive or self.process.poll() is not None:
                raise GameControllerUnavailable("official GameController stopped")
            self._id += 1
            raw = json.dumps({"id": self._id, "op": op, **params}, allow_nan=False).encode() + b"\n"
            self._send.put(raw)
            try:
                reply = self._receive.get(timeout=2.0)
                if isinstance(reply, Exception):
                    raise reply
                result = json.loads(reply)
            except Empty as exc:
                # A late reply cannot be mistaken for the next request.
                self.process.kill()
                self._reap()
                raise GameControllerUnavailable(f"official GameController timed out during {op}") from exc
            except (OSError, ValueError) as exc:
                self._reap()
                raise GameControllerUnavailable(f"official GameController transport failed during {op}: {exc}") from exc
            if (
                not isinstance(result, dict) or result.get("id") != self._id
                or type(result.get("ok")) is not bool
                or not isinstance(result.get("actions"), list)
            ):
                raise GameControllerUnavailable(f"invalid official GameController reply during {op}")
            if not result["ok"]:
                raise GameControllerRejected(str(result.get("error") or f"{op} rejected by GameController"))
            if not isinstance(result.get("state"), dict):
                raise GameControllerUnavailable(f"official GameController returned no state during {op}")
            return result

    def configure_network(
        self, *, targets: Iterable[str], team_interfaces: Mapping[int, str] | None = None,
        include_actions: bool = True,
    ) -> dict[str, Any]:
        """Set official UDP destinations and the local interface for each team listener."""
        return self.request(
            "network", targets=list(targets), team_interfaces=dict(team_interfaces or {}),
            include_actions=include_actions,
        )

    def close(self) -> None:
        with self._lock:
            self._reap()
