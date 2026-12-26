"""Local client for Arena's private match control endpoint."""
from contextlib import contextmanager
import http.client
import json
import math
import os
import secrets
import socket


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class MatchRequestError(RuntimeError):
    def __init__(self, operation, code, message):
        self.code = code
        super().__init__(f"Arena Match {operation}: {message}")


class MatchControl:
    """One private Arena control connection for one local match."""

    @classmethod
    @contextmanager
    def open(cls, job_id):
        from efc_arena.private_paths import private_temporary_directory

        # AF_UNIX addresses must stay short even when evidence is in a deep path.
        with private_temporary_directory(prefix="efc-match-", dir=None if os.name == "nt" else "/tmp") as path:
            yield cls(path, str(job_id))

    def __init__(self, directory, match_id):
        self.path = directory / "control.sock"
        self.match_id = match_id
        self.attempt_id = secrets.token_hex(16)
        self.token = secrets.token_urlsafe(32)

    def environment(self, env):
        return {**env, "EFC_MATCH_CONTROL_DIR": str(self.path.parent), "EFC_MATCH_ID": self.match_id,
                "EFC_MATCH_ATTEMPT_ID": self.attempt_id, "EFC_MATCH_CONTROL_TOKEN": self.token}

    def call(self, operation, **fields):
        data = {"operation": operation, "match_id": self.match_id, "attempt_id": self.attempt_id, **fields}
        if os.name == "nt":
            from efc_arena._windows_match_pipe import exchange

            raw = exchange(self.attempt_id, self.token, json.dumps({
                "authorization": f"Bearer {self.token}", "payload": data,
            }).encode("utf-8"), 1)
            envelope = json.loads(raw)
            if not isinstance(envelope, dict) or type(envelope.get("status")) is not int:
                raise ValueError("Arena Match control returned an invalid response")
            return self._response(operation, envelope["status"], envelope.get("response"))

        conn = UnixConnection(str(self.path), 1)
        try:
            conn.request("POST", "/match", json.dumps(data), {
                "Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
            })
            reply = conn.getresponse()
            body = reply.read(1024 * 1024 + 1)
            if len(body) > 1024 * 1024:
                raise ValueError("Arena Match control response too large")
            return self._response(operation, reply.status, json.loads(body))
        finally:
            conn.close()

    @staticmethod
    def _response(operation, status, response):
        if not isinstance(response, dict):
            raise ValueError("Arena Match control returned an invalid response")
        if status != 200:
            raise MatchRequestError(operation, response.get("error"), response.get("message", status))
        return response

    def cancel(self, reason):
        try:
            reply = self.call("cancel", request_id=secrets.token_hex(16), reason=reason)
            return reply.get("accepted") is True
        except (OSError, ValueError, RuntimeError, http.client.HTTPException):
            return False

    def check_identity(self, data):
        if (not isinstance(data, dict) or data.get("match_id") != self.match_id
                or data.get("attempt_id") != self.attempt_id):
            raise ValueError("Arena Match evidence has the wrong match or attempt ID")

    def final_progress(self, directory):
        data = json.loads((directory / "match_result.json").read_text(encoding="utf-8"))
        self.check_identity(data)
        point = match_progress(data)
        if point is None or data.get("state") != "finished" or data.get("complete") is not True:
            raise RuntimeError("Arena did not produce a completed Match result")
        return point


def match_progress(data):
    gc, teams = data.get("gc"), data.get("teams")
    if not isinstance(gc, dict) or not isinstance(teams, list):
        return None
    scores = {team["side"]: team.get("score") for team in teams
              if isinstance(team, dict) and team.get("side") in ("blue", "red")}
    clock = gc.get("clock_s")
    score = [scores.get(side) for side in ("blue", "red")]
    if (type(clock) not in (int, float) or not 0 <= clock < math.inf
            or any(type(value) is not int or value < 0 for value in score)):
        return None
    return clock, score
