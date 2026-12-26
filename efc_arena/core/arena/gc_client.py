"""Bounded, synchronous JSON transport to the official Arena GameController."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import json
import os
import select
import shutil
import subprocess
import time
import weakref
from pathlib import Path
from threading import Lock
from typing import Any

_ROOT = Path(__file__).resolve().parents[3]
_SOURCE_BINARY = _ROOT / "gc" / "target" / "release" / "arena-gc"
_MAX_REPLY_BYTES = 1_048_576


def resolve_gc_binary(binary: Path | None = None) -> Path:
    if binary is not None:
        return Path(binary)
    if override := os.environ.get("EFC_ARENA_GC_BINARY"):
        return Path(override)
    for candidate in (_ROOT / "bin" / "arena-gc", _SOURCE_BINARY):
        if candidate.is_file():
            return candidate
    on_path = shutil.which("arena-gc")
    return Path(on_path) if on_path else _SOURCE_BINARY


DEFAULT_GC_BINARY = resolve_gc_binary()


class GameControllerUnavailable(RuntimeError):
    """No valid reply was received; the match must stop."""


class GameControllerRejected(ValueError):
    """The rule authority declined a command and is still available."""


def _close_process(process: subprocess.Popen) -> None:
    if process.stdin is not None:
        process.stdin.close()
    try:
        # The GC keeps its official sender alive for a final UDP heartbeat on EOF.
        process.wait(timeout=1.5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    finally:
        if process.stdout is not None:
            process.stdout.close()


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
        self._reap = weakref.finalize(self, _close_process, self.process)

    def request(self, op: str, **params: Any) -> dict[str, Any]:
        with self._lock:
            if not self._reap.alive or self.process.poll() is not None:
                raise GameControllerUnavailable("official GameController stopped")
            self._id += 1
            assert self.process.stdin is not None and self.process.stdout is not None
            raw = json.dumps({"id": self._id, "op": op, **params}, allow_nan=False).encode() + b"\n"
            deadline = time.monotonic() + 2.0
            reply = bytearray()
            try:
                self.process.stdin.write(raw)
                while not reply.endswith(b"\n"):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not select.select([self.process.stdout], [], [], remaining)[0]:
                        raise GameControllerUnavailable(f"official GameController timed out during {op}")
                    chunk = os.read(self.process.stdout.fileno(), 65_536)
                    if not chunk or len(reply) + len(chunk) > _MAX_REPLY_BYTES:
                        raise GameControllerUnavailable(f"official GameController interrupted during {op}")
                    reply.extend(chunk)
                result = json.loads(reply)
            except (OSError, ValueError) as exc:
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
