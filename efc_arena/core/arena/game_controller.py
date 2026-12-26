"""Read and relay the official RoboCup v20 GameController player datagram.

Layout and little-endian encoding are from HSL GameController v7.0.0,
``game_controller_msgs/src/control_message.rs``. The official controller
owns match state and serializes the body; Arena only adds its send counter.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Mapping

from ..contracts.rules import MatchPhase

HEADER = b"RGme"
OFFICIAL_VERSION = 20
MAX_PLAYERS = 20

_MATCH = struct.Struct("<4s10Bhh")
_TEAM = struct.Struct("<6BHH")
_ROBOT_SIZE = 3
PACKET_SIZE = _MATCH.size + 2 * (_TEAM.size + MAX_PLAYERS * _ROBOT_SIZE)
_NO_PLAYER_VALUES = (0,) * MAX_PLAYERS

STATE_TO_PHASE = {
    0: MatchPhase.INITIAL,
    1: MatchPhase.READY,
    2: MatchPhase.SET,
    3: MatchPhase.PLAY,
    4: MatchPhase.FINISHED,
}


class GameControllerProtocolError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class GCTeamInfo:
    team_number: int = 0
    field_player_color: int = 0
    goalkeeper_color: int = 0
    goalkeeper: int = 0
    score: int = 0
    penalty_shot: int = 0
    single_shots: int = 0
    message_budget: int = 0
    penalties: tuple[int, ...] = _NO_PLAYER_VALUES
    secs_till_unpenalised: tuple[int, ...] = _NO_PLAYER_VALUES
    cautions: tuple[int, ...] = _NO_PLAYER_VALUES

    def __post_init__(self) -> None:
        if any(len(values) != MAX_PLAYERS for values in (
            self.penalties, self.secs_till_unpenalised, self.cautions,
        )):
            raise ValueError("GCTeamInfo requires exactly 20 player entries")


@dataclass(frozen=True, slots=True)
class GCPacket:
    version: int = OFFICIAL_VERSION
    packet_number: int = 0
    players_per_team: int = 5
    competition_type: int = 0
    stopped: bool = False
    game_phase: int = 0
    state: int = 0
    set_play: int = 0
    first_half: bool = True
    kicking_team: int = 255
    secs_remaining: int = 600
    secondary_time: int = 0
    teams: tuple[GCTeamInfo, GCTeamInfo] = (GCTeamInfo(), GCTeamInfo())

    @property
    def phase(self) -> MatchPhase:
        try:
            return STATE_TO_PHASE[self.state]
        except KeyError as exc:
            raise GameControllerProtocolError(f"unknown GC state {self.state}") from exc

    def control_snapshot(self) -> list:
        """Public referee fields that affect a robot decision, excluding continuously updated timers."""
        return [
            self.state, self.stopped, self.set_play, self.first_half, self.kicking_team,
            [[team.team_number, team.score, list(team.penalties)] for team in self.teams],
        ]


def validate_gc_packet(data: bytes) -> None:
    """Validate the header and exact length for an RGme player datagram."""
    if not isinstance(data, bytes) or data[:4] != HEADER:
        raise GameControllerProtocolError("bad GameController player header; expected RGme bytes")
    if len(data) < 5:
        raise GameControllerProtocolError("packet too short to contain a protocol version")
    if data[4] != OFFICIAL_VERSION:
        raise GameControllerProtocolError(f"unsupported GC version {data[4]}; expected {OFFICIAL_VERSION}")
    if len(data) != PACKET_SIZE:
        raise GameControllerProtocolError(f"v20 packet has {len(data)} bytes; expected {PACKET_SIZE}")


def parse_gc_packet(data: bytes) -> GCPacket:
    validate_gc_packet(data)
    (_, version, sequence, players_per_team, competition_type, stopped, game_phase,
     state, set_play, first_half, kicking_team, secs_remaining, secondary_time) = _MATCH.unpack_from(data)
    teams = []
    offset = _MATCH.size
    for _ in range(2):
        fields = _TEAM.unpack_from(data, offset)
        offset += _TEAM.size
        end = offset + _ROBOT_SIZE * MAX_PLAYERS
        teams.append(GCTeamInfo(
            *fields,
            penalties=tuple(data[offset:end:_ROBOT_SIZE]),
            secs_till_unpenalised=tuple(data[offset + 1:end:_ROBOT_SIZE]),
            cautions=tuple(data[offset + 2:end:_ROBOT_SIZE]),
        ))
        offset = end
    return GCPacket(
        version=version, packet_number=sequence, players_per_team=players_per_team,
        competition_type=competition_type, stopped=bool(stopped), game_phase=game_phase,
        state=state, set_play=set_play, first_half=bool(first_half), kicking_team=kicking_team,
        secs_remaining=secs_remaining, secondary_time=secondary_time, teams=(teams[0], teams[1]),
    )


def official_gc_packet(gc_state: Mapping[str, object] | None, number: int) -> bytes:
    """Set the broadcast counter and preserve the rest of the official packet."""
    payload = None if gc_state is None else gc_state.get("robot_packet_hex")
    if not isinstance(payload, str):
        raise GameControllerProtocolError("official referee state does not contain a robot packet")
    try:
        data = bytes.fromhex(payload)
    except ValueError as exc:
        raise GameControllerProtocolError("invalid robot packet encoding from official referee") from exc
    validate_gc_packet(data)
    return data[:5] + bytes((number % 256,)) + data[6:]
