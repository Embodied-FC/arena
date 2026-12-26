"""Exercise real sidecar HTTP, native TCP, software policies and private recording."""

from contextlib import ExitStack
import gzip
import json
import socket
import stat
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import pytest

from efc_arena.server import MatchHost, MatchConfig
from efc_arena.server.app import DEFAULT_ROBOTS
from efc_arena.integrations.debug_telemetry import TelemetryError, normalize_channels
from efc_arena.server.console import MatchConsole
from efc_arena.server.match_view import MatchView
from efc_arena.server.telemetry import DebugTelemetry
from efc_arena.core.hardware.virtual import VirtualHardware, configure_virtual_hardware


ROUTE = "api/debug/telemetry"
LIVE = "api/referee/telemetry"
CHANNELS = {
    "team/test/target": {"type": "arrow", "value": [[0, 0], [1, 2]]},
    "team/test/plan": {"type": "json", "value": {"intent": "test-marker"}},
    "team/test/field": {"type": "vector_field", "value": {"width": 2, "height": 1, "values": [[1, -2], [0, 0]]}},
    "team/test/marker": {"type": "marker", "value": {"point": [1, 2], "label": "目标"}},
}


def request(base, route, token=None, body=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = Request(base + route, headers=headers,
                  data=None if body is None else json.dumps(body).encode())
    try:
        response = urlopen(req, timeout=3)
    except HTTPError as exc:
        response = exc
    with response:
        return response.status, json.load(response)


def test_seat_annotations_reject_unpaired_surrogates_before_queueing():
    robot_id = "blue_1"
    mailbox = DebugTelemetry((robot_id,), (robot_id,), signals=True)
    mailbox.set_boundary(3, 1.0, True, {robot_id: 1})
    console = MatchConsole(match_view=MatchView(telemetry=mailbox), debug_clock=True)
    with ExitStack() as stack:
        stack.callback(console.stop)
        base = console.start()
        token = mailbox.hardware_credentials(base + ROUTE)["robots"][robot_id]["token"]
        packet = {"generation": 3, "connection": 1, "sim_time": 1.0}
        for malformed in (
            {"outcome": {"command": {"skill": "walk", "issuer": "\ud800"}}},
            {"decision": {"seq": 1, "inputs": {"\udfff": 1}}},
        ):
            assert request(base, ROUTE, token, packet | malformed | {"telemetry": CHANNELS}) == (
                400, {"error": "invalid_telemetry"},
            )
            assert not list(mailbox.drain_signals())
            assert not mailbox.live()["players"]
        decision = {"seq": 1, "intent": "守门🥅"}
        outcome = {"command": {"skill": "walk", "issuer": "蓝队"}}
        assert request(base, ROUTE, token, packet | {"decision": decision, "outcome": outcome})[0] == 200
        (seat, signal), = mailbox.drain_signals()
        assert (seat, signal.decision_seq, signal.outcome) == (robot_id, decision["seq"], outcome)


def test_native_hardware_telemetry_rejects_old_connection_and_records_privately(fixture_robot_asset, tmp_path):
    robots = DEFAULT_ROBOTS
    roster = frozenset(setup.robot_id for setup in robots)
    path = tmp_path / "record"
    app = MatchHost(fixture_robot_asset, MatchConfig(
        robots=robots, hardware_only=True, external_robots=roster, record=path,
        record_analysis=True, debug_telemetry=True,
    ), configure_robot_spec=configure_virtual_hardware)
    with ExitStack() as stack:
        stack.callback(app.stop)
        links, connections = {}, {}
        for setup in robots:
            name = setup.robot_id
            link = VirtualHardware(app.scene.plant(name), team_id=setup.team_id, camera_hz=0)
            stack.callback(link.close)
            links[name] = link
            connections[name] = stack.enter_context(socket.create_connection(link.address, timeout=2))
            app.external_motion[name] = lambda link=link: link.before_step(enabled=False)
            app.external_sensors[name] = link.after_step
            app.external_status[name] = lambda link=link: "ready" if link.connected else "disconnected"
            app.external_telemetry[name] = lambda link=link: link.telemetry_connection

        base = app.start()
        auth = app.debug_telemetry.hardware_credentials(base + ROUTE)
        robot_id = "blue_1"
        token = auth["robots"][robot_id]["token"]
        observer = urlsplit(app.console.watch_access_url).fragment
        referee = app.match_view.token
        assert request(base, ROUTE, token)[0] == 409
        assert request(base, ROUTE, observer)[0] == 403
        deadline = time.monotonic() + 2
        while not all(link.connected for link in links.values()):
            assert time.monotonic() < deadline
            for link in links.values():
                link.warmup(clock_s=0.0)
            time.sleep(.005)
        app.start_hardware_match()
        status, binding = request(base, ROUTE, token)
        assert (status, binding["robot_id"], binding["connection"]) == (200, robot_id, 1)
        packet = {k: binding[k] for k in ("generation", "connection")}
        packet["telemetry"] = CHANNELS
        assert request(base, ROUTE, token, packet)[0] == 200
        app.tick()
        assert request(base, LIVE, referee)[1]["players"][robot_id]["telemetry"] == CHANNELS
        assert request(base, LIVE + "?robot_id=blue_1", referee)[1]["players"][robot_id]["telemetry"] == CHANNELS
        assert request(base, LIVE + "?robot_id=red_1", referee)[1]["players"] == {}
        assert request(base, LIVE + "?robot_id=red_1&robot_id=blue_1", referee)[0] == 400
        assert request(base, LIVE + "?robot_id=blue_1", observer)[0] == 403
        assert request(base, "api/match/state", referee)[1]["telemetry_available"]
        assert "telemetry_available" not in request(base, "api/match/state", observer)[1]
        assert request(base, LIVE, token)[0] == request(base, LIVE, observer)[0] == 403
        assert request(base, "api/referee/analysis", observer)[0] == 403
        assert "test-marker" not in json.dumps(request(base, "api/match/state", observer)[1])
        assert request(base, ROUTE, token, packet | {"generation": packet["generation"] + 1})[0] == 409
        assert request(base, ROUTE, token, packet | {"robot_id": "red_1"})[0] == 400

        connections[robot_id].close()
        deadline = time.monotonic() + 2
        while links[robot_id].connected:
            assert time.monotonic() < deadline
            app.tick()
        assert request(base, ROUTE, token)[0] == 409
        assert request(base, LIVE, referee)[1]["players"] == {}
        stack.enter_context(socket.create_connection(links[robot_id].address, timeout=2))
        deadline = time.monotonic() + 2
        while not links[robot_id].connected:
            assert time.monotonic() < deadline
            app.tick()
        assert request(base, ROUTE, token)[1]["connection"] == 2
        assert request(base, ROUTE, token, packet)[0] == 409

    archive = path / "analysis.json.gz"
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600
    with gzip.open(archive, "rt") as stream:
        replay = json.load(stream)
    first = replay["frames"][0]["players"]
    assert first[robot_id]["telemetry"] == CHANNELS
    assert first[robot_id]["telemetry_sim_time"] == binding["sim_time"]
    assert all("telemetry" not in player for name, player in first.items() if name != robot_id)
    assert token not in json.dumps(replay)


def test_debug_sample_lifetime_and_quota_are_independent_of_control():
    wall = [1.0]
    mailbox = DebugTelemetry(["blue_1"], clock=lambda: wall[0])
    mailbox.set_boundary(5, 3.0, True, {"blue_1": 2})
    mailbox.submit("blue_1", 5, 3.0, 2, CHANNELS, sim_time=3.0)
    with pytest.raises(TelemetryError, match="telemetry_rate_limited"):
        mailbox.submit("blue_1", 5, 3.0, 2, {}, sim_time=3.0)
    assert mailbox.live()["players"]["blue_1"]["sim_time"] == 3.0
    mailbox.set_boundary(5, 3.0, True, {"blue_1": 2}, paused=True)
    assert mailbox.live()["paused"]
    with pytest.raises(TelemetryError, match="stale_telemetry"):
        mailbox.submit("blue_1", 5, 3.0, 2, {}, sim_time=3.1)
    wall[0] += .2
    mailbox.submit("blue_1", 5, 3.0, 2, {}, sim_time=3.0)
    assert not mailbox.live()["players"]
    wall[0] += .2
    mailbox.submit("blue_1", 5, 3.0, 2, CHANNELS, sim_time=3.0)
    mailbox.set_boundary(5, 3.52, True, {"blue_1": 2})
    assert not mailbox.live()["players"]
    mailbox.set_boundary(6, 3.2, True, {"blue_1": 2})
    assert not mailbox.live()["players"]


@pytest.mark.parametrize("item", [
    {"type": "scalar", "value": float("nan")},
    {"type": "arrow", "value": [[0, 0], [1, 2], [3, 4]]},
    {"type": "heatmap", "value": {"width": 2, "height": 2, "values": [0]}},
    {"type": "vector_field", "value": {"width": 0, "height": 1, "values": []}},
    {"type": "vector_field", "value": {"width": True, "height": 1, "values": [[0, 0]]}},
    {"type": "vector_field", "value": {"width": 65, "height": 1, "values": [[0, 0]] * 65}},
    {"type": "vector_field", "value": {"width": 17, "height": 16, "values": [[0, 0]] * 272}},
    {"type": "vector_field", "value": {"width": 2, "height": 1, "values": [[0, 0]]}},
    {"type": "vector_field", "value": {"width": 1, "height": 1, "values": [[1001, 0]]}},
    {"type": "vector_field", "value": {"width": 1, "height": 1, "values": [[float('nan'), 0]]}},
    {"type": "vector_field", "value": {"width": 1, "height": 1, "values": [[0, 0]], "extra": 1}},
    {"type": "marker", "value": {"point": [0, 0], "label": "界" * 22}},
    {"type": "marker", "value": {"point": [0, 0], "label": "bad\nlabel"}},
    {"type": "marker", "value": {"point": [0, 0], "label": "bad\x7f"}},
    {"type": "marker", "value": {"point": [0, 0], "extra": 1}},
    {"type": "marker", "value": {"point": [0, 0, 0]}},
    {"type": "json", "value": {"key": [float("inf")]}},
    {"type": "json", "value": "\ud800"},
    {"type": "unknown", "value": {}},
])
def test_invalid_debug_shapes_fail_closed(item):
    with pytest.raises(TelemetryError, match="invalid_telemetry"):
        normalize_channels({"team/test/sample": item})


def test_new_shapes_accept_boundaries_and_detach():
    channels = {
        "team/test/field": {"type": "vector_field", "value": {
            "width": 64, "height": 4, "values": [[-1000, 1000]] * 256,
        }},
        "team/test/marker": {"type": "marker", "value": {"point": [-1000, 1000], "label": "界" * 21 + "a"}},
        "team/test/empty": {"type": "marker", "value": {"point": [0, 0]}},
    }
    result, _ = normalize_channels(channels)
    assert result == channels
    channels["team/test/field"]["value"]["values"][0][0] = 0
    assert result["team/test/field"]["value"]["values"][0] == [-1000, 1000]
