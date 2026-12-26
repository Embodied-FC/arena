import json
from pathlib import Path
import sys

import pytest

from efc_arena.server.match_control import MatchControl

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "launcher"))
from match import MatchRunner, ROBOT_IDS


def test_debug_dispatcher_reports_a_paused_match_as_live_without_printing_tokens(tmp_path, monkeypatch):
    active = tmp_path / "match"
    active.mkdir()
    (active / "hardware_endpoints.json").write_text(json.dumps({
        name: {"host": "127.0.0.1", "port": 5000 + i} for i, name in enumerate(ROBOT_IDS)
    }))
    view_path = active / "view.json"
    watch_url = "http://127.0.0.1:8080/watch"
    view_path.write_text(json.dumps({
        "watch_url": f"{watch_url}#watch-secret",
        "referee_url": "http://127.0.0.1:8080/referee#control-secret",
    }))
    runner = MatchRunner(tmp_path, debug=True)
    runner._out = tmp_path
    runner._state = "starting"
    observed = []
    final = False

    def wait(duration):
        nonlocal final
        observed.append(runner.snapshot())
        final = True

    monkeypatch.setattr(runner._stop, "wait", wait)

    class Process:
        returncode = 0

        def poll(self):
            return self.returncode if final else None

    class Control:
        def call(self, operation):
            assert operation == "status"
            return {
                "state": "paused", "gc": {"state": "playing"}, "blockers": [], "last_operation": None,
                "robots": [{"robot_id": name, "connected": True} for name in ROBOT_IDS],
            }

        def check_identity(self, snapshot):
            pass

        def final_progress(self, directory):
            assert directory == active

    runner._supervise(tmp_path, Control(), Process())
    [state] = observed
    assert state["state"] == "running" and state["url"] == watch_url
    assert state["view_file"] == str(view_path)
    assert "secret" not in json.dumps(state)


def test_match_control_projects_debug_pause_only_after_kickoff(tmp_path):
    token = "control-secret-for-this-match"
    control = MatchControl(tmp_path, "match", "attempt", token)
    control.prepare({"mode": "debug"})
    control.update(blockers=["waiting_for_robot:blue_1"], paused=True)
    assert control.state == "preparing"
    control.update(blockers=[], paused=True)
    assert control.state == "ready"

    control.dispatch({
        "operation": "start", "match_id": "match", "attempt_id": "attempt", "request_id": "start",
    }, f"Bearer {token}")
    control.poll(start=lambda: (), pause=lambda: (), resume=lambda: ())
    assert control.state == "running"

    control.update(paused=True, sim_time_s=2.0)
    assert control.state == "paused" and control.status()["sim_time_s"] == pytest.approx(2.0)
    control.update(paused=False)
    assert control.state == "running"
