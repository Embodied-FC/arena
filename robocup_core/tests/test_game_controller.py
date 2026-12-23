"""GameController protocol tests: decode, encode and drive the arena."""

from __future__ import annotations

import pytest

from robocup_core.arena import (
    ArenaConfig,
    GCPacket,
    GCTeamInfo,
    GameControllerAdapter,
    GameControllerProtocolError,
    MatchEngine,
    SeatSpec,
    encode_gc_packet,
    parse_gc_packet,
)
from robocup_core.contracts import MatchPhase, SessionMode


SEATS = (
    SeatSpec("blue_1", 1, "blue_1"),
    SeatSpec("blue_2", 1, "blue_2"),
    SeatSpec("red_1", 2, "red_1"),
)
SEAT_BY_PLAYER = {(0, 1): "blue_1", (0, 2): "blue_2", (1, 1): "red_1"}


def make_packet(**overrides) -> GCPacket:
    blue = GCTeamInfo(team_number=1, score=0)
    red = GCTeamInfo(team_number=2, score=0)
    payload = {
        "version": 19,
        "packet_number": 7,
        "players_per_team": 5,
        "state": 0,
        "secs_remaining": 600,
        "teams": (blue, red),
    }
    payload.update(overrides)
    return GCPacket(**payload)


def team_with(team_number: int, *, score: int = 0, penalties=None) -> GCTeamInfo:
    values = list(penalties or ([0] * 20))
    return GCTeamInfo(team_number=team_number, score=score, penalties=tuple(values))


def test_packet_roundtrip():
    packet = make_packet(
        state=3,
        secs_remaining=412,
        teams=(
            team_with(1, score=2, penalties=[0, 9] + [0] * 18),
            team_with(2, score=1),
        ),
    )
    decoded = parse_gc_packet(encode_gc_packet(packet))
    assert decoded.version == 19
    assert decoded.phase is MatchPhase.PLAY
    assert decoded.secs_remaining == 412
    assert decoded.teams[0].score == 2
    assert decoded.teams[0].penalties[1] == 9
    assert decoded.teams[1].score == 1


def test_bad_header_and_version_are_rejected():
    data = bytearray(encode_gc_packet(make_packet()))
    data[0:4] = b"XXXX"
    with pytest.raises(GameControllerProtocolError, match="header"):
        parse_gc_packet(bytes(data))

    data = bytearray(encode_gc_packet(make_packet()))
    data[4] = 17
    with pytest.raises(GameControllerProtocolError, match="version"):
        parse_gc_packet(bytes(data))


def test_short_packet_is_rejected():
    with pytest.raises(GameControllerProtocolError, match="too short"):
        parse_gc_packet(b"RGme\x13")


def engine(mode: SessionMode = SessionMode.INTERACTIVE) -> MatchEngine:
    return MatchEngine(SEATS, config=ArenaConfig(session_mode=mode))


def test_adapter_resyncs_skipped_phases():
    arena = engine()
    adapter = GameControllerAdapter(arena)
    assert arena.phase is MatchPhase.INITIAL

    results = adapter.apply(encode_gc_packet(make_packet(state=3)), seat_by_player=SEAT_BY_PLAYER)
    assert arena.phase is MatchPhase.PLAY
    assert all(result.accepted for result in results)


def test_adapter_resyncs_backwards():
    arena = engine()
    arena.set_phase("ready")
    arena.set_phase("set")
    arena.set_phase("play")
    adapter = GameControllerAdapter(arena)

    adapter.apply(encode_gc_packet(make_packet(state=2)), seat_by_player=SEAT_BY_PLAYER)
    assert arena.phase is MatchPhase.SET


def test_adapter_syncs_the_score():
    arena = engine()
    adapter = GameControllerAdapter(arena)
    packet = make_packet(
        state=3,
        teams=(team_with(1, score=2), team_with(2, score=1)),
    )
    adapter.apply(encode_gc_packet(packet), seat_by_player=SEAT_BY_PLAYER)
    assert arena.score == (2, 1)


def test_adapter_maps_penalties_to_seats():
    arena = engine()
    adapter = GameControllerAdapter(arena)
    penalized = make_packet(
        state=3,
        teams=(team_with(1, penalties=[0, 9] + [0] * 18), team_with(2)),
    )
    adapter.apply(encode_gc_packet(penalized), seat_by_player=SEAT_BY_PLAYER)
    assert arena.penalties.get("blue_2") == "gc_penalty_9"
    assert arena.public_state("blue_2").can_act is False
    assert arena.public_state("blue_1").can_act is True

    cleared = make_packet(state=3, teams=(team_with(1), team_with(2)))
    adapter.apply(encode_gc_packet(cleared), seat_by_player=SEAT_BY_PLAYER)
    assert "blue_2" not in arena.penalties


def test_adapter_ignores_unmapped_players():
    arena = engine()
    adapter = GameControllerAdapter(arena)
    packet = make_packet(
        state=3,
        teams=(team_with(1, penalties=[0, 0, 9] + [0] * 17), team_with(2)),
    )
    results = adapter.apply(encode_gc_packet(packet), seat_by_player={(0, 1): "blue_1"})
    assert arena.penalties == {}
    assert all(result.accepted for result in results)


def test_official_match_accepts_the_game_controller():
    arena = engine(SessionMode.OFFICIAL_MATCH)
    adapter = GameControllerAdapter(arena)
    results = adapter.apply(encode_gc_packet(make_packet(state=1)), seat_by_player=SEAT_BY_PLAYER)
    assert arena.phase is MatchPhase.READY
    assert all(result.accepted for result in results)


def test_stopped_flag_does_not_stop_action():
    """The GC ``stopped`` flag stops the match clock, not the robots."""

    arena = engine()
    adapter = GameControllerAdapter(arena)
    adapter.apply(encode_gc_packet(make_packet(state=3, stopped=True)), seat_by_player=SEAT_BY_PLAYER)
    assert arena.phase is MatchPhase.PLAY
    assert arena.paused is False
    assert arena.public_state("blue_1").can_act is True
