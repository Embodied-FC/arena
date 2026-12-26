"""Control one Arena execution through its runner's existing tick boundary."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from hashlib import file_digest
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler
import json
import math
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock, Thread
from typing import Any

from ..private_paths import require_private

if os.name != "nt":
    from socketserver import UnixStreamServer


CONTROL_ENV = (
    "EFC_MATCH_CONTROL_DIR", "EFC_MATCH_ID",
    "EFC_MATCH_ATTEMPT_ID", "EFC_MATCH_CONTROL_TOKEN",
)
TERMINAL_STATES = frozenset(("finished", "failed", "cancelled"))
RESULT_NAME = "match_result.json"
_SOURCE_STATES = {"start": "ready", "pause": "running", "resume": "paused"}
_TARGET_STATES = {"start": "running", "pause": "paused", "resume": "running"}
_RESPONSE_STATUS = {
    "forbidden": 403, "stale_attempt": 409, "request_conflict": 409,
    "stale_revision": 409, "invalid_state": 409, "not_terminal": 409,
    "invalid_request": 400,
}


class MatchCancelled(InterruptedError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class MatchControlError(RuntimeError):
    def __init__(self, code: str, message: str, snapshot: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.snapshot = snapshot

    def payload(self) -> dict:
        return {"error": self.code, "message": str(self), **(
            {} if self.snapshot is None else {"snapshot": self.snapshot}
        )}


@dataclass(frozen=True)
class _Request:
    operation: str
    request_id: str
    reason: str | None = None

    def payload(self) -> dict:
        return {"operation": self.operation, "request_id": self.request_id}


BoundaryAction = Callable[[], Sequence[str] | None]


def _text(value: Any, limit: int) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


def _json(value: Any, *, sort_keys: bool = False) -> str:
    return json.dumps(value, allow_nan=False, sort_keys=sort_keys, separators=(",", ":"))


def _number(value: Any) -> bool:
    return type(value) in (int, float) and value >= 0 and math.isfinite(value)


def _artifacts(root: Path, entries: Mapping[str, str | Path]) -> list[dict]:
    manifest = []
    for kind, relative in entries.items():
        path = root / relative
        if Path(relative).is_absolute() or ".." in Path(relative).parts or not path.resolve().is_relative_to(root):
            raise ValueError(f"artifact must be inside the match output: {relative}")
        files = sorted(path.rglob("*")) if path.is_dir() else [path]
        for item in files:
            if item.is_symlink() or not item.resolve().is_relative_to(root):
                raise ValueError(f"invalid match artifact: {item}")
            if item.is_dir():
                continue
            if not item.is_file() or item == root / RESULT_NAME:
                raise ValueError(f"invalid match artifact: {item}")
            with item.open("rb") as stream:
                size = os.fstat(stream.fileno()).st_size
                sha256 = file_digest(stream, "sha256").hexdigest()
            manifest.append({
                "type": kind, "ref": item.relative_to(root).as_posix(), "size": size, "sha256": sha256,
            })
    return manifest


def _publish_result(root: Path, result: dict) -> None:
    """Publish the same immutable result available on the control channel."""
    staged = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=root, delete=False) as stream:
            staged = Path(stream.name)
            stream.write(_json(result) + "\n")
        (root / RESULT_NAME).hardlink_to(staged)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


class MatchControl:
    """The worker can request a transition; only the Arena runner can apply it.

    The control channel and its receipt cache live for this attempt only.
    Launchers publish actual GC and connection state from their match thread.
    """

    def __init__(self, directory: Path, match_id: str, attempt_id: str, token: str) -> None:
        self.directory = Path(directory)
        self.path = self.directory / "control.sock"
        if not all(_text(value, 128) for value in (match_id, attempt_id)):
            raise ValueError("match and attempt identifiers must be non-empty strings of up to 128 characters")
        if (not isinstance(token, str) or not 16 <= len(token) <= 256
                or not token.isascii() or not token.isprintable() or any(c.isspace() for c in token)):
            raise ValueError("a private Match control token is required")
        self._token = f"Bearer {token}".encode("ascii")
        self._lock = Lock()
        self._configuration: dict | None = None
        self._result: dict | None = None
        self._pending: _Request | None = None
        self._receipts: dict[str, tuple[str, dict | MatchControlError]] = {}
        self._snapshot = {
            "match_id": match_id, "attempt_id": attempt_id, "revision": 0, "state": "preparing",
            "generation": 0, "sim_time_s": 0.0, "half": None, "gc": None, "teams": [], "robots": [],
            "blockers": ["preparing_arena"], "pending": None, "last_operation": None,
        }
        self._server: UnixStreamServer | None = None
        self._thread: Thread | None = None
        self._pipe = None

    @classmethod
    def from_environment(cls, env: Mapping[str, str] | None = None) -> MatchControl | None:
        env = os.environ if env is None else env
        values = [env.get(name) for name in CONTROL_ENV]
        if all(value is None for value in values):
            return None
        if not all(values):
            raise ValueError("set all four Match control environment variables")
        directory, match_id, attempt_id, token = values
        return cls(Path(directory), match_id, attempt_id, token)

    def __enter__(self) -> MatchControl:
        if not self.directory.is_absolute():
            raise ValueError("Match control directory must be absolute, private, and owned by the runner")
        require_private(self.directory, directory=True, exact=False)
        if os.name == "nt":
            from .._windows_match_pipe import MatchPipe

            token = self._token.removeprefix(b"Bearer ").decode("ascii")
            self._pipe = MatchPipe(self._snapshot["attempt_id"], token, self._pipe_reply)
            return self
        if len(os.fsencode(self.path)) > 103:
            raise ValueError("Match control socket path is too long; use a short temporary directory")
        self._server = UnixStreamServer(os.fspath(self.path), _ControlHandler)
        self._server.control = self
        self._thread = Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05},
                              name="arena-match-control", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        try:
            if self.state not in TERMINAL_STATES:
                reason = (str(exc) or type(exc).__name__) if exc is not None else "runner exited before completion"
                self.fail(reason)
        finally:
            if self._pipe is not None:
                self._pipe.close()
                self._pipe = None
            if self._server is not None:
                self._server.shutdown()
                self._server.server_close()
                self.path.unlink(missing_ok=True)
                self._server = None
                self._thread = None

    def _pipe_reply(self, data: bytes) -> bytes:
        try:
            try:
                envelope = json.loads(data)
                if not isinstance(envelope, dict) or envelope.keys() != {"authorization", "payload"}:
                    raise ValueError("invalid request envelope")
                authorization = envelope["authorization"]
                if not isinstance(authorization, str) or not authorization.isascii():
                    raise ValueError("invalid authorization")
            except (ValueError, RecursionError) as exc:
                raise MatchControlError("invalid_request", "expected a bounded JSON request") from exc
            response, status = self.dispatch(envelope["payload"], authorization), 200
        except MatchControlError as exc:
            response, status = exc.payload(), _RESPONSE_STATUS[exc.code]
        return _json({"status": status, "response": response}).encode("utf-8")

    @property
    def state(self) -> str:
        with self._lock:
            return self._snapshot["state"]

    def status(self) -> dict:
        with self._lock:
            return deepcopy(self._snapshot)

    def prepare(self, configuration: Mapping) -> None:
        """Commit the actual launch parameters once the launcher has validated them."""
        actual = json.loads(_json(dict(configuration)))
        if not actual:
            raise ValueError("Match preparation requires the actual launch configuration")
        with self._lock:
            if self._configuration is not None or self._result is not None:
                raise self._error("invalid_state", "Match execution is already configured")
            self._configuration = actual
            self._change(blockers=["waiting_for_readiness"])

    def update(
        self, *, generation: int | None = None, sim_time_s: float | None = None,
        half: int | None = None,
        gc: Mapping | None = None, teams: Sequence[Mapping] | None = None,
        robots: Sequence[Mapping] | None = None, blockers: Sequence[str] | None = None,
        paused: bool | None = None,
    ) -> None:
        """Project runner data without exposing Robot credentials or legal GC actions."""
        fields = {}
        if half is not None:
            if type(half) is not int or half not in (1, 2):
                raise ValueError("invalid Match half")
            fields["half"] = half
        if generation is not None:
            if type(generation) is not int or generation < 0:
                raise ValueError("invalid Match generation")
            fields["generation"] = generation
        if sim_time_s is not None:
            if not _number(sim_time_s):
                raise ValueError("invalid Match simulation time")
            fields["sim_time_s"] = sim_time_s
        if gc is not None:
            if not all(_text(gc.get(key), 80) for key in ("phase", "state")) or not _number(gc.get("clock_s")):
                raise ValueError("invalid GameController clock snapshot")
            fields["gc"] = {key: gc[key] for key in ("phase", "state", "clock_s")}
        if teams is not None:
            if any(type(team.get("team_id")) is not int or not 1 <= team["team_id"] <= 254
                   or type(team.get("score")) is not int or team["score"] < 0
                   or ("side" in team and team["side"] not in ("blue", "red")) for team in teams):
                raise ValueError("invalid Match team snapshot")
            sides = [team["side"] for team in teams if "side" in team]
            if len({team["team_id"] for team in teams}) != len(teams) or len(set(sides)) != len(sides):
                raise ValueError("duplicate Match team identity")
            fields["teams"] = [
                {key: team[key] for key in ("team_id", "score", "side") if key in team} for team in teams
            ]
        if robots is not None:
            if any(not _text(robot.get("robot_id"), 128) or type(robot.get("connected")) is not bool
                   or ("status" in robot and robot["status"] not in
                       ("connecting", "ready", "active", "hold", "disconnected"))
                   or type(robot.get("team_id")) is not int or not 1 <= robot["team_id"] <= 254
                   or type(robot.get("player_id")) is not int or robot["player_id"] <= 0 for robot in robots):
                raise ValueError("invalid Match robot snapshot")
            identities = {(robot["team_id"], robot["player_id"]) for robot in robots}
            if len(identities) != len(robots) or len({robot["robot_id"] for robot in robots}) != len(robots):
                raise ValueError("duplicate Match robot identity")
            fields["robots"] = [
                {key: robot[key] for key in ("robot_id", "team_id", "player_id", "connected", "status")
                 if key in robot}
                for robot in robots
            ]
        if blockers is not None:
            if isinstance(blockers, str) or not all(_text(item, 800) for item in blockers):
                raise ValueError("invalid Match blockers")
            fields["blockers"] = list(blockers)
        with self._lock:
            if self._result is not None:
                return
            if fields.get("generation", self._snapshot["generation"]) < self._snapshot["generation"]:
                raise ValueError("Match generation cannot decrease")
            if (blockers is not None and self._configuration is not None
                    and self._snapshot["state"] in ("preparing", "ready")):
                fields["state"] = "preparing" if blockers else "ready"
            if paused is not None and self._snapshot["state"] in ("running", "paused"):
                fields["state"] = "paused" if paused else "running"
            self._change(**fields)

    def observe_match(
        self, match, *, connected: Mapping[str, bool], blockers: Sequence[str] | None = None,
        paused: bool | None = None, statuses: Mapping[str, str] | None = None,
    ) -> None:
        """Read the shared engine projection; connection evidence stays with the runner."""
        state = match.engine.gc_state
        team_ids = dict(zip((1, 2), match.config.gc_team_numbers, strict=True))
        sides = {team_ids[1]: "blue", team_ids[2]: "red"}
        self.update(
            generation=match.engine.generation, sim_time_s=match.scene.sim_time, half=match.engine.half,
            gc=None if state is None else {
                "phase": state["phase"], "state": state["state"], "clock_s": match.engine.clock_s,
            },
            teams=None if state is None else [
                {"team_id": row["id"], "score": row["score"], "side": sides[row["id"]]}
                for row in state["teams"]
            ],
            robots=[
                {"robot_id": robot_id, "team_id": team_ids[match.config.teams[robot_id]],
                 "player_id": number, "connected": connected.get(robot_id, False),
                 **({"status": statuses[robot_id]} if statuses is not None else {})}
                for robot_id, number in match.player_numbers.items()
            ],
            blockers=blockers,
            paused=paused,
        )

    def check_cancelled(self) -> None:
        with self._lock:
            self._check_cancelled()

    def _check_cancelled(self) -> None:
        if self._pending is not None and self._pending.operation == "cancel":
            raise MatchCancelled(self._pending.reason)

    def poll(
        self, *, start: BoundaryAction, pause: BoundaryAction, resume: BoundaryAction, auto_start: bool = False,
    ) -> None:
        """Apply an accepted request in the match thread before advancing physics.

        A callback may return fresh blockers instead of applying the action.
        It must make no physical changes when returning blockers.
        """
        with self._lock:
            self._check_cancelled()
            request = self._pending
            if auto_start and request is None and self._snapshot["state"] == "ready":
                request = _Request("start", f"local-{self._snapshot['revision']}")
            if request is None:
                return
            operation = request.operation
            blockers = self._snapshot["blockers"]
            if self._snapshot["state"] == _SOURCE_STATES[operation]:
                action = {"start": start, "pause": pause, "resume": resume}[operation]
                blockers = list(action() or ())
            elif not blockers:
                blockers = ["state_changed"]
            self._pending = None
            changes = {
                "pending": None, "last_operation": {**request.payload(), "applied": not blockers},
                "blockers": blockers,
            }
            if not blockers:
                changes["state"] = _TARGET_STATES[operation]
            elif operation == "start":
                changes["state"] = "preparing"
            self._change(**changes)

    def finish(self, *, root: Path, artifacts: Mapping[str, str | Path]) -> dict:
        return self._finalize("finished", None, root, artifacts)

    def fail(self, reason: str, *, root: Path | None = None, artifacts: Mapping | None = None) -> dict:
        return self._finalize("failed", reason, root, artifacts)

    def cancelled(self, reason: str, *, root: Path | None = None, artifacts: Mapping | None = None) -> dict:
        return self._finalize("cancelled", reason, root, artifacts)

    def _finalize(
        self, state: str, reason: str | None, root: Path | None, artifacts: Mapping | None,
    ) -> dict:
        if artifacts and root is None:
            raise ValueError("Match artifacts require an output directory")
        if root is not None:
            root = Path(root).resolve(strict=True)
        manifest = [] if not artifacts else _artifacts(root, artifacts)
        with self._lock:
            if self._result is not None:
                raise self._error("invalid_state", "the Match result is already sealed")
            if state == "finished":
                gc = self._snapshot["gc"]
                if self._pending is not None and self._pending.operation == "cancel":
                    state, reason = "cancelled", self._pending.reason
                elif self._snapshot["state"] not in ("running", "paused") or (
                    gc is None or gc["state"] != "finished"
                ):
                    raise self._error("invalid_state", "only a running execution can finish at the final whistle")
                elif self._configuration.get("halves") == 2 and gc["phase"] != "second_half":
                    raise self._error("invalid_state", "the full two-half match has not finished")
            result = {
                **{key: self._snapshot[key] for key in ("match_id", "attempt_id", "teams", "gc", "sim_time_s", "half")},
                "state": state, "complete": state == "finished", "reason": reason,
                "configuration": self._configuration, "artifacts": manifest,
            }
            if root is not None:
                _publish_result(root, result)
            last = self._snapshot["last_operation"]
            if self._pending is not None:
                last = {**self._pending.payload(), "applied": (
                    state == "cancelled" and self._pending.operation == "cancel"
                )}
            self._pending = None
            self._result = result
            self._change(state=state, pending=None, last_operation=last, blockers=[])
            return deepcopy(result)

    def dispatch(self, payload: Any, authorization: str) -> dict:
        """Validate the attempt and accept a request without operating the runner."""
        if not compare_digest(authorization.encode("utf-8"), self._token):
            raise MatchControlError("forbidden", "Match control authorization failed")
        if not isinstance(payload, dict) or not isinstance(payload.get("operation"), str):
            raise MatchControlError("invalid_request", "expected a Match operation")
        operation = payload["operation"]
        fields = {"operation", "match_id", "attempt_id"}
        with self._lock:
            if any(payload.get(key) != self._snapshot[key] for key in ("match_id", "attempt_id")):
                raise MatchControlError("stale_attempt", "Match attempt does not match this runner")
            if operation in ("status", "result") and payload.keys() == fields:
                if operation == "status":
                    return deepcopy(self._snapshot)
                if self._result is None:
                    raise self._error("not_terminal", "Match execution has no final result")
                return deepcopy(self._result)
            if operation not in (*_SOURCE_STATES, "cancel", "prepare"):
                raise self._error("invalid_request", "unknown Match operation or unexpected fields")
            optional = {"expected_revision"}
            if operation == "prepare":
                optional.add("configuration")
            if operation == "cancel":
                fields.add("reason")
            fields.add("request_id")
            request_id = payload.get("request_id")
            revision = payload.get("expected_revision")
            reason = payload.get("reason")
            if (not fields <= payload.keys() <= fields | optional or not _text(request_id, 128)
                    or ("expected_revision" in payload and (type(revision) is not int or revision < 0))
                    or (operation == "cancel" and not _text(reason, 800))):
                raise self._error("invalid_request", "invalid Match write parameters")
            try:
                fingerprint = _json(payload, sort_keys=True)
            except (ValueError, TypeError) as exc:
                raise self._error("invalid_request", "Match request is not valid JSON") from exc
            if request_id in self._receipts:
                previous, receipt = self._receipts[request_id]
                if fingerprint != previous:
                    raise self._error("request_conflict", "request_id already has different content")
                if isinstance(receipt, MatchControlError):
                    raise MatchControlError(receipt.code, str(receipt), deepcopy(receipt.snapshot))
                return deepcopy(receipt)
            try:
                receipt = self._accept(payload, _Request(operation, request_id, reason))
            except MatchControlError as error:
                self._receipts[request_id] = (
                    fingerprint, MatchControlError(error.code, str(error), deepcopy(error.snapshot)),
                )
                raise
            self._receipts[request_id] = (fingerprint, receipt)
            return deepcopy(receipt)

    def _accept(self, payload: dict, request: _Request) -> dict:
        revision = payload.get("expected_revision")
        operation = request.operation
        state = self._snapshot["state"]
        if revision is not None and revision != self._snapshot["revision"]:
            raise self._error("stale_revision", "Match revision changed")
        if self._result is not None:
            raise self._error("invalid_state", "Match execution is terminal")
        if operation == "prepare":
            if self._configuration is None or state not in ("preparing", "ready"):
                raise self._error("invalid_state", "runner has no available preparation")
            if "configuration" in payload and payload["configuration"] != self._configuration:
                raise self._error("invalid_request", "request does not match the launch configuration")
            applied = True
        else:
            if self._pending is not None and (operation != "cancel" or self._pending.operation == "cancel"):
                raise self._error("invalid_state", "another Match operation is pending")
            if operation in _SOURCE_STATES and state != _SOURCE_STATES[operation]:
                raise self._error("invalid_state", f"cannot {operation} while the Match is {state}")
            self._pending = request
            self._change(pending=request.payload())
            applied = False
        return {**request.payload(), "accepted": True, "applied": applied, "snapshot": deepcopy(self._snapshot)}

    def _change(self, **fields: Any) -> None:
        if any(self._snapshot[key] != value for key, value in fields.items()):
            self._snapshot.update(fields)
            self._snapshot["revision"] += 1

    def _error(self, code: str, message: str) -> MatchControlError:
        return MatchControlError(code, message, deepcopy(self._snapshot))


class _ControlHandler(BaseHTTPRequestHandler):
    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(2)

    def log_message(self, format, *args) -> None:
        pass

    def do_POST(self) -> None:
        try:
            if self.path != "/match":
                self.send_error(404)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 65_536:
                    raise ValueError("invalid request size")
                payload = json.loads(self.rfile.read(size))
            except (ValueError, RecursionError, TimeoutError) as exc:
                raise MatchControlError("invalid_request", "expected a bounded JSON request") from exc
            response = self.server.control.dispatch(payload, self.headers.get("Authorization", ""))
            status = 200
        except MatchControlError as exc:
            response, status = exc.payload(), _RESPONSE_STATUS[exc.code]
        body = _json(response).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
