from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
import socket
from tempfile import TemporaryDirectory

import pytest

from efc_arena.server.match_control import MatchCancelled, MatchControl, MatchControlError, RESULT_NAME


class UnixConnection(HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=2)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


@pytest.fixture
def attempt():
    with TemporaryDirectory(dir="/tmp", prefix="efcm-") as directory:
        token = "worker-token-for-this-attempt"
        path = Path(directory)
        with MatchControl(path, "42", "a2", token) as control:
            def call(operation, *, match_id="42", attempt_id="a2", auth=token, **params):
                client = UnixConnection(str(control.path))
                try:
                    payload = {"operation": operation, "match_id": match_id, "attempt_id": attempt_id, **params}
                    client.request("POST", "/match", json.dumps(payload), {"Authorization": f"Bearer {auth}"})
                    response = client.getresponse()
                    return response.status, json.load(response)
                finally:
                    client.close()

            yield control, call
        assert not (path / "control.sock").exists()


def poll(control, *, start=lambda: None, pause=lambda: None, resume=lambda: None):
    control.poll(start=start, pause=pause, resume=resume)


def test_worker_controls_one_attempt_at_tick_boundaries(attempt, tmp_path):
    control, call = attempt
    config = {"runtime": "strategy", "duration_s": 8, "players_per_team": 1}
    control.prepare(config)
    teams = [{"team_id": 117, "score": 0, "side": "blue"}, {"team_id": 118, "score": 0, "side": "red"}]
    robots = [
        {"team_id": team["team_id"], "player_id": 1, "robot_id": f"r{i}",
         "connected": i == 0, "token": "robot-secret"}
        for i, team in enumerate(teams)
    ]
    control.update(teams=teams, robots=robots, blockers=["r1:connecting"],
                   gc={"phase": "first_half", "state": "initial", "clock_s": 0})
    assert call("status", auth="robot-secret")[0] == 403
    assert call("status", attempt_id="a1") == (
        409, {"error": "stale_attempt", "message": "Match attempt does not match this runner"},
    )
    assert call("prepare", request_id="verify", configuration=config)[1]["applied"]
    assert call("start", request_id="premature")[1]["error"] == "invalid_state"
    assert "robot-secret" not in json.dumps(call("status"))

    robots[1]["connected"] = True
    control.update(robots=robots, blockers=[])
    ready = call("status")[1]
    assert ready["state"] == "ready"
    assert call("start", request_id="stale", expected_revision=ready["revision"] - 1)[1]["error"] == "stale_revision"
    tripped = []
    reply = call("start", request_id="start", expected_revision=ready["revision"])
    assert reply[0] == 200
    assert reply[1]["accepted"] and not reply[1]["applied"]
    assert control.state == "ready" and not tripped
    poll(control, start=lambda: tripped.append("start"))
    assert tripped == ["start"]
    assert call("start", request_id="start", expected_revision=ready["revision"]) == reply
    assert call("pause", request_id="start")[1]["error"] == "request_conflict"
    running = call("status")[1]
    assert running["state"] == "running" and running["gc"]["state"] == "initial"
    assert running["last_operation"] == {"operation": "start", "request_id": "start", "applied": True}
    assert ready["revision"] < running["revision"]

    assert call("pause", request_id="pause")[0] == 200
    poll(control, pause=lambda: tripped.append("pause"))
    assert control.state == "paused"
    assert call("resume", request_id="resume-first")[0] == 200
    poll(control, resume=lambda: ["r1:disconnected", "gc_unavailable"])
    status = call("status")[1]
    assert status["state"] == "paused" and not status["last_operation"]["applied"]
    assert status["blockers"] == ["r1:disconnected", "gc_unavailable"]
    assert call("resume", request_id="resume-next")[0] == 200
    poll(control, resume=lambda: tripped.append("resume"))
    assert control.state == "running" and tripped == ["start", "pause", "resume"]
    assert call("result")[1]["error"] == "not_terminal"

    teams[0]["score"] = 1
    control.update(teams=teams, sim_time_s=9.33, gc={"phase": "first_half", "state": "finished", "clock_s": 8})
    summary = b'{"score":[1,0]}'
    (tmp_path / "summary.json").write_bytes(summary)
    result = control.finish(root=tmp_path, artifacts={"summary": "summary.json"})
    assert result["complete"] and result["state"] == "finished"
    assert result["teams"] == teams and result["configuration"] == config
    assert result["sim_time_s"] == 9.33 and result["gc"]["clock_s"] == 8
    assert result["artifacts"] == [
        {"type": "summary", "ref": "summary.json", "size": len(summary), "sha256": sha256(summary).hexdigest()},
    ]
    assert call("result") == (200, result)
    assert json.loads((tmp_path / RESULT_NAME).read_text()) == result
    control.update(teams=[{"team_id": 117, "score": 99}])
    assert call("result") == (200, result)
    assert call("cancel", request_id="late", reason="lease lost")[1]["error"] == "invalid_state"
    with pytest.raises(MatchControlError, match="sealed"):
        control.fail("late failure", root=tmp_path)


def test_ready_rollback_and_cancel_supersede_start(attempt, tmp_path):
    control, call = attempt
    control.prepare({"runtime": "robot"})
    control.update(blockers=[])
    call("start", request_id="initial")
    control.update(blockers=["r2:disconnected"])
    poll(control, start=lambda: pytest.fail("cannot start after readiness was lost"))
    status = call("status")[1]
    assert status["state"] == "preparing"
    assert status["last_operation"]["applied"] is False

    control.update(blockers=[])
    call("start", request_id="second")
    poll(control, start=lambda: ["gc_unavailable"])
    assert call("status")[1]["blockers"] == ["gc_unavailable"]

    control.update(blockers=[])
    call("start", request_id="third")
    receipt = call("cancel", request_id="stop", reason="lease lost")
    assert receipt[0] == 200 and receipt[1]["accepted"]
    with pytest.raises(MatchCancelled, match="lease lost") as interrupted:
        poll(control, start=lambda: pytest.fail("cancel superseded start"))
    assert call("result")[1]["error"] == "not_terminal"
    result = control.cancelled(interrupted.value.reason, root=tmp_path)
    assert not result["complete"] and result["reason"] == "lease lost"
    assert call("cancel", request_id="stop", reason="lease lost") == receipt
    assert call("result") == (200, result)
    assert call("status")[1]["last_operation"]["applied"] is True


def test_half_time_cannot_produce_a_completed_two_half_result(attempt, tmp_path):
    control, call = attempt
    control.prepare({"runtime": "robot", "halves": 2})
    control.update(blockers=[])
    assert call("start", request_id="start")[0] == 200
    poll(control)
    control.update(gc={"phase": "first_half", "state": "finished", "clock_s": 45})
    with pytest.raises(MatchControlError, match="full two-half match"):
        control.finish(root=tmp_path, artifacts={})
    assert not (tmp_path / RESULT_NAME).exists()
    assert call("result")[1]["error"] == "not_terminal"

    control.update(gc={"phase": "second_half", "state": "finished", "clock_s": 45})
    assert control.finish(root=tmp_path, artifacts={})["complete"]
