"""Browser player socket tests: push observations, command acks, takeover."""

from __future__ import annotations

import json
import os
import time
from contextlib import ExitStack

import pytest
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

from robocup_core.contracts import BackendKind, MatchPhase, PublicMatchState
from robocup_core.robot.authority import SingleSourceAuthority
from robocup_core.robot.executor import SkillExecutor
from robocup_core.robot.gates import AllowAllGate
from robocup_core.robot.gateway import RobotGateway
from robocup_core.robot.sensors.providers import ScriptedSensorProvider
from robocup_core.robot.skill_registry import default_skill_registry
from robocup_core.testing import FakePlant
from workbench._player_session import PilotSessionManager
from workbench._player_ws import PilotWebSocketServer


def send_frame(socket, **message):
    socket.send(json.dumps(message))


def send_command(socket, skill, seq, *, params=None, timeout_s=None):
    send_frame(socket, type="command", id=seq, command={
        "skill": skill, "seq": seq, "params": params or {}, "timeout_s": timeout_s,
    })


def recv_frame(socket, frame_type, *, timeout=2.0, matches=lambda frame: True):
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"no {frame_type!r} frame")
        try:
            frame = json.loads(socket.recv(timeout=remaining))
        except TimeoutError as exc:
            raise TimeoutError(f"no {frame_type!r} frame") from exc
        if frame["type"] == frame_type:
            if matches(frame):
                return frame
        else:
            assert frame["type"] in {"observation", "receipt"}, frame


@pytest.fixture(scope="module")
def seat_packs(t2_asset):
    return default_skill_registry().build(t2_asset, backend=BackendKind.MUJOCO, device="cpu")


@pytest.fixture
def match_provider():
    return ScriptedSensorProvider(match=PublicMatchState(phase=MatchPhase.PLAY, can_act=True))


@pytest.fixture
def server(request, t2_asset, capability_factory, seat_packs, match_provider):
    for pack in seat_packs.values():
        pack.reset()
    capabilities = capability_factory()
    plant = FakePlant(t2_asset.profile)
    gateway = RobotGateway(
        plant=plant,
        sensors=match_provider,
        capabilities=capabilities,
        authority=SingleSourceAuthority(capabilities, lease_timeout_s=60.0),
        executor=SkillExecutor(capabilities=capabilities, packs=seat_packs, gate=AllowAllGate()),
    )
    manager = PilotSessionManager({"blue_1": gateway}, command_rate_limit_hz=getattr(request, "param", 200))
    ws = PilotWebSocketServer(manager, push_hz=50.0)
    url = ws.start()
    try:
        with ExitStack() as sockets:
            def open_socket(pilot_id, **fields):
                socket = sockets.enter_context(connect(url, open_timeout=2))
                send_frame(socket, type="claim", pilot_id=pilot_id, **{"seat": "blue_1", "kind": "human", **fields})
                return socket

            yield open_socket, gateway, plant
    finally:
        ws.stop()


def test_claim_returns_hello_and_capabilities(server):
    open_socket, _gateway, _plant = server
    socket = open_socket("agent:ws")
    hello = recv_frame(socket, "hello")
    assert hello["token"]
    assert hello["seat"] == "blue_1"
    assert hello["robot_id"] == "blue_1"
    assert "walk" in hello["capabilities"]["skills"]


def test_observation_is_pushed_without_polling(server):
    open_socket, gateway, plant = server
    socket = open_socket("human:ws", kind="human")
    recv_frame(socket, "hello")

    plant.advance(0.02)
    gateway.tick()
    observation = recv_frame(socket, "observation")["data"]
    assert observation["seat"] == "blue_1"
    assert observation["match"]["phase"] == "play"
    assert observation["self"]["upright_cos"] == pytest.approx(1.0)


def test_command_is_acked_and_executed(server):
    open_socket, gateway, plant = server
    socket = open_socket("agent:ws")
    recv_frame(socket, "hello")

    send_command(socket, "hold", 1)
    ack = recv_frame(socket, "result")
    assert ack["id"] == 1
    assert ack["data"] == {"accepted": True, "seq": 1, "skill": "hold"}
    plant.advance(0.02)
    gateway.tick()
    assert gateway.active_skill == "hold"

    receipt = recv_frame(socket, "receipt")["data"]
    assert receipt["skill"] == "hold"


def test_stale_sequence_is_rejected_over_ws(server):
    open_socket, _gateway, _plant = server
    socket = open_socket("agent:ws")
    recv_frame(socket, "hello")
    send_command(socket, "hold", 5)
    assert recv_frame(socket, "result")["data"]["accepted"]
    send_command(socket, "hold", 2)
    stale = recv_frame(socket, "error")
    assert stale["id"] == 2 and stale["error"]["code"] == "stale_seq"
    send_command(socket, "hold", 6)
    assert recv_frame(socket, "result")["data"]["accepted"]


def test_ping_round_trip(server):
    open_socket, _gateway, _plant = server
    socket = open_socket("agent:ws")
    recv_frame(socket, "hello")
    send_frame(socket, type="ping")
    assert recv_frame(socket, "result") == {"type": "result", "id": None, "data": {"alive": True}}


def test_pipelined_ping_and_release_return_distinct_results(server):
    open_socket, gateway, _plant = server
    socket = open_socket("agent:ws")
    recv_frame(socket, "hello")
    send_frame(socket, type="ping")
    send_frame(socket, type="release", id=2)
    assert recv_frame(socket, "result") == {"type": "result", "id": None, "data": {"alive": True}}
    assert recv_frame(socket, "result") == {"type": "result", "id": 2, "data": {"released": True}}
    assert gateway.active_pilot is None


def test_forced_takeover_cuts_the_old_client(server):
    open_socket, gateway, _plant = server
    first = open_socket("human:alice", kind="human")
    recv_frame(first, "hello")
    second = open_socket("agent:qwen", force=True)
    recv_frame(second, "hello")
    assert gateway.active_pilot is not None
    assert gateway.active_pilot.pilot_id == "agent:qwen"
    assert recv_frame(first, "error")["error"]["code"] == "unauthorized"
    with pytest.raises(ConnectionClosed):
        first.recv(timeout=2.0)


def test_release_frees_the_seat_for_another_client(server):
    open_socket, gateway, _plant = server
    first = open_socket("human:alice", kind="human")
    recv_frame(first, "hello")
    send_frame(first, type="release", id=1, reason="done")
    assert recv_frame(first, "result")["data"]["released"]

    second = open_socket("agent:qwen")
    recv_frame(second, "hello")
    assert gateway.active_pilot is not None
    assert gateway.active_pilot.pilot_id == "agent:qwen"


def test_busy_claim_can_retry_without_stale_session(server):
    open_socket, gateway, _plant = server
    first = open_socket("human:alice", kind="human")
    recv_frame(first, "hello")
    busy = open_socket("agent:qwen")
    assert recv_frame(busy, "error")["error"]["code"] == "seat_controlled"
    with pytest.raises(ConnectionClosed):
        busy.recv(timeout=2.0)
    send_frame(first, type="release", id=1)
    assert recv_frame(first, "result")["data"]["released"]
    second = open_socket("agent:qwen")
    recv_frame(second, "hello")
    assert gateway.active_pilot.pilot_id == "agent:qwen"


def test_same_id_takeover_stops_old_motion_and_revokes_idle_socket(server):
    open_socket, gateway, plant = server
    first = open_socket("human:alice", kind="human")
    recv_frame(first, "hello")
    send_command(first, "walk", 1, params={"vx": 0.3})
    assert recv_frame(first, "result")["data"]["accepted"]
    gateway.tick()
    assert gateway.active_skill == "walk"
    second = open_socket("human:alice", kind="human", force=True)
    recv_frame(second, "hello")
    assert gateway.active_skill is None
    assert recv_frame(first, "error")["error"]["code"] == "unauthorized"
    with pytest.raises(ConnectionClosed):
        first.recv(timeout=2.0)
    plant.advance(0.02)
    gateway.tick()
    assert gateway.active_skill == "hold"
    send_frame(second, type="release", id=1)
    assert recv_frame(second, "result")["data"]["released"]
    reconnected = open_socket("human:alice", kind="human")
    recv_frame(reconnected, "hello")


@pytest.mark.parametrize("server", [1], indirect=True)
def test_command_rate_limit_keeps_ping_available(server):
    open_socket, _gateway, _plant = server
    socket = open_socket("human:ws")
    recv_frame(socket, "hello")

    send_command(socket, "walk", 1, params={"vx": 0.4})
    assert recv_frame(socket, "result")["data"]["accepted"]
    send_command(socket, "walk", 2, params={"vx": 0.3})
    assert recv_frame(socket, "error")["error"]["code"] == "rate_limited"
    send_frame(socket, type="ping")
    assert recv_frame(socket, "result")["data"]["alive"]
