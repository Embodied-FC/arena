import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "launcher"))
import match as runner


def test_start_waits_for_endpoints_and_all_ten_live_commands(tmp_path, monkeypatch):
    match = runner.MatchRunner(tmp_path)
    rows = [{"robot_id": name, "connected": True} for name in runner.ROBOT_IDS]
    (tmp_path / "match").mkdir()
    ready = []
    finished = []
    process = type("Process", (), {"poll": lambda self: 0 if finished else None, "returncode": 0})()

    class Control:
        calls = 0

        def call(self, op, **fields):
            if op == "start":
                assert self.calls == 3
                assert fields["expected_revision"] == 3
                ready.append(match.snapshot())
                finished.append(True)
                return {"accepted": True}
            self.calls += 1
            if self.calls == 1:
                # Hardware can report ready before endpoint publication.
                (tmp_path / "match/hardware_endpoints.json").write_text(json.dumps({k: {"host": "127.0.0.1", "port": 5000+i} for i,k in enumerate(runner.ROBOT_IDS)}))
            waiting = self.calls == 2
            return {"state": "preparing" if waiting else "ready", "robots": rows,
                    "blockers": ["waiting_for_robot:red_5"] if waiting else [],
                    "revision": self.calls, "pending": None, "last_operation": None}

        def check_identity(self, status):
            pass

        def final_progress(self, directory):
            assert directory == tmp_path / "match"

    match._supervise(tmp_path, Control(), process)
    assert len(ready) == 1
    assert ready[0]["endpoints"]["blue_1"] == {"host": "127.0.0.1", "port": 5000, "gc_port": 3838}
    assert all(robot["ready"] and robot["connected"] for robot in ready[0]["robots"])


def test_stop_before_readiness_does_not_request_start(tmp_path, monkeypatch):
    match = runner.MatchRunner(tmp_path)
    cancelled = []

    class Control:
        def call(self, op, **fields):
            assert op == "status"
            match.stop()
            return {"state": "ready", "robots": [], "blockers": [], "revision": 1,
                    "pending": None, "last_operation": None}

        def check_identity(self, status):
            pass

        def cancel(self, reason):
            cancelled.append(reason)
            return True

    class Process:
        returncode = None

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            self.returncode = 130

    (tmp_path / "match").mkdir()
    match._state = "starting"
    process, control = Process(), Control()
    match._supervise(tmp_path, control, process)
    match._cleanup(control, process)
    assert len(cancelled) == 1 and match.snapshot()["state"] == "stopping"


@pytest.mark.parametrize("cancel", [False, True])
def test_host_exits_between_polls_and_only_complete_replays_are_published(tmp_path, monkeypatch, cancel):
    match = runner.MatchRunner(tmp_path)
    out = tmp_path / "run"
    snapshots = []

    def host(*args):
        match._state, match._url = "running", "http://127.0.0.1/watch"

    class Export:
        returncode = 0

        def __init__(self, cmd, **kwargs):
            self.output = Path(cmd[cmd.index("--html") + 1])

        def __enter__(self):
            self.output.write_text("partial")
            snapshots.append((match.snapshot(), (out / "replay.html").exists()))
            if cancel:
                match.stop()
            else:
                self.output.write_text("complete")
            return self

        def __exit__(self, *args):
            pass

        def poll(self):
            return None if cancel else self.returncode

        def kill(self):
            self.returncode = -9

    monkeypatch.setattr(match, "_host", host)
    monkeypatch.setattr(runner.subprocess, "Popen", Export)
    match._run(match.snapshot()["defaults"], out)
    [(state, visible)] = snapshots
    assert state["state"] == "stopping" and state["url"] is None
    assert not visible
    assert match.snapshot()["state"] == "idle"
    if cancel:
        assert not list(out.rglob("replay.html"))
    else:
        assert (out / "replay.html").read_text() == "complete"


def test_round_trip_and_invalid_bindings():
    data = runner.load_config((runner.ROOT / "config/match.yaml").read_text())
    assert runner.load_config(runner.MatchRunner.export(data)) == data
    with pytest.raises(ValueError, match="Duplicate"):
        runner.load_config(runner.MatchRunner.export(data) + "version: 1\n")
    with pytest.raises(ValueError, match="fields"):
        runner.validate(data | {"network": {"gc": {"loss_pct": 100}}})
    for invalid in ({"robots": {}}, {"preset": "unknown"}, {"field": "fifa"},
                    {"referee_balance": 1}, {"referee_balance": "false"}, {"duration_s": True}):
        with pytest.raises(ValueError):
            runner.validate(data | invalid)
    custom = data | {"field": "stadium", "referee_balance": False}
    assert runner.load_config(runner.MatchRunner.export(custom)) == custom


def test_v2_roster_config_and_credentials_requirement(tmp_path):
    defaults = runner.load_config((runner.ROOT / "config/match.yaml").read_text())
    config = defaults | {"version": 2, "preset": "t2", "roster": {"blue": 0, "red": 1}}
    assert runner.load_config(runner.MatchRunner.export(config)) == config
    for bad_roster in (
        {"blue": 0, "red": 0}, {"blue": 6, "red": 1}, {"blue": 1, "red": True},
        {"blue": 1}, {"blue": 1, "red": 1, "green": 1},
    ):
        with pytest.raises(ValueError, match="roster"):
            runner.validate(config | {"roster": bad_roster})
    with pytest.raises(ValueError, match="requires --identity-dir"):
        runner.MatchRunner(tmp_path).start(config)
    for invalid in ({"halves": 2}, {"opening_team": "blue"}, {"halves": True}, {"halves": 0},
                    {"perception": "vision"}, {"perception": "vision", "sensors": {"rgbd_hz": 1, "observation_hz": 2}},
                    {"perception": "truth"}, {"referee_balance": True, "sensors": {"state_hz": 5}}):
        with pytest.raises(ValueError):
            runner.validate(config | invalid)
    assert runner.validate(config | {"referee_balance": False, "sensors": {"state_hz": 5}})


def test_stamped_state_budget_follows_physics_and_ignores_pauses():
    from hardware_match import RuntimePace

    for debug in (False, True):
        pace = RuntimePace(10, debug=debug, stamped=True)
        pace.tick(.2, 1.)
        pace.tick(0., 30.)
        pace.tick(1., 1., final=True)
        timing = pace.snapshot()
        assert timing["active_wall_s"] == 2 and timing["realtime_factor"] == pytest.approx(.6)
        assert timing["state_deadline_risk_windows"] == (0 if debug else 1)


def test_v3_explicit_body_roster_round_trips_and_checks_identity(tmp_path):
    config = {
        "version": 3, "duration_s": 15, "field": "stadium", "referee_balance": True,
        "roster": {"red_1": "t1/current", "blue_1": "t2/v1p2-games-2026"},
    }
    parsed = runner.load_config(runner.MatchRunner.export(config))
    assert parsed == config
    assert list(parsed["roster"]) == ["blue_1", "red_1"]
    with_metadata = {**config, "roster": {"blue_1": "unitree-g1/1.0.0+preview.2"}}
    assert runner.load_config(runner.MatchRunner.export(with_metadata)) == with_metadata
    with pytest.raises(ValueError, match="requires --identity-dir"):
        runner.MatchRunner(tmp_path).start(config)
    for roster, match in (
        ({}, "Expected roster"),
        ({"blue": 1, "red": 1}, "roster seat IDs"),
        ({"blue_2": "t1/current"}, "numbered consecutively"),
        ({f"blue_{player}": "t1/current" for player in range(1, 7)}, "roster counts from 0 to 5"),
        ({"blue_1": "../assets"}, "Invalid body ID"),
        ({"blue_1": 1}, "Invalid body ID"),
    ):
        with pytest.raises(ValueError, match=match):
            runner.validate({**config, "roster": roster})
    with pytest.raises(ValueError, match="Expected match fields"):
        runner.validate(config | {"preset": "t2"})
    with pytest.raises(ValueError, match="Duplicate YAML keys"):
        runner.load_config(runner.MatchRunner.export(parsed) + "  blue_1: t1/current\n")
    with pytest.raises(ValueError, match="red_1: unsupported robot profile"):
        runner.MatchRunner(tmp_path, identity_dir=tmp_path).start({
            **config, "roster": {"red_1": "invented/0.1"},
        })
