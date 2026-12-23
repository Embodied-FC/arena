"""Official RoboCup GameController wire format (v19) -> arena admin commands.

The referee machine stays authoritative; this module only translates.  It is
pure Python structs so it can run in a headless runner, a test, or a fake
GameController without ROS.

Layout is the vendored header (``RoboCupGameControlData.h``), big-endian on the
wire::

    header[4] version packetNumber playersPerTeam competitionType
    stopped gamePhase state setPlay firstHalf kickingTeam
    secsRemaining:int16 secondaryTime:int16
    teams[2]  (TeamInfo: 6 bytes + singleShots/messageBudget + 20 x RobotInfo)
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Mapping

from ..contracts.rules import AdminCommand, AdminVerb, MatchPhase
from .engine import AdminResult, MatchEngine


HEADER = b"RGme"
SUPPORTED_VERSIONS = (19,)
PACKET_SIZE = 198
TEAM_OFFSET = 18
TEAM_SIZE = 90
ROBOT_SIZE = 4
ROBOT_OFFSET = 10
MAX_PLAYERS = 20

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
    score: int = 0
    penalty_shot: int = 0
    single_shots: int = 0
    message_budget: int = 0
    penalties: tuple[int, ...] = (0,) * MAX_PLAYERS
    secs_till_unpenalised: tuple[int, ...] = (0,) * MAX_PLAYERS

    def __post_init__(self) -> None:
        if len(self.penalties) != MAX_PLAYERS or len(self.secs_till_unpenalised) != MAX_PLAYERS:
            raise ValueError("GCTeamInfo requires exactly 20 player entries")


@dataclass(frozen=True, slots=True)
class GCPacket:
    version: int = 19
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


def parse_gc_packet(data: bytes) -> GCPacket:
    if len(data) < PACKET_SIZE:
        raise GameControllerProtocolError(f"packet too short: {len(data)} < {PACKET_SIZE}")
    if data[0:4] != HEADER:
        raise GameControllerProtocolError(f"bad header {data[0:4]!r}")
    version = int(data[4])
    if version not in SUPPORTED_VERSIONS:
        raise GameControllerProtocolError(
            f"unsupported GC version {version}; supported {SUPPORTED_VERSIONS}"
        )
    secs_remaining, secondary_time = struct.unpack_from(">hh", data, 14)
    teams = []
    for index in range(2):
        base = TEAM_OFFSET + TEAM_SIZE * index
        single_shots, message_budget = struct.unpack_from(">HH", data, base + 6)
        penalties = []
        secs = []
        for player in range(MAX_PLAYERS):
            robot = base + ROBOT_OFFSET + ROBOT_SIZE * player
            penalties.append(int(data[robot]))
            secs.append(int(data[robot + 1]))
        teams.append(
            GCTeamInfo(
                team_number=int(data[base]),
                score=int(data[base + 4]),
                penalty_shot=int(data[base + 5]),
                single_shots=int(single_shots),
                message_budget=int(message_budget),
                penalties=tuple(penalties),
                secs_till_unpenalised=tuple(secs),
            )
        )
    return GCPacket(
        version=version,
        packet_number=int(data[5]),
        players_per_team=int(data[6]),
        competition_type=int(data[7]),
        stopped=bool(data[8]),
        game_phase=int(data[9]),
        state=int(data[10]),
        set_play=int(data[11]),
        first_half=bool(data[12]),
        kicking_team=int(data[13]),
        secs_remaining=int(secs_remaining),
        secondary_time=int(secondary_time),
        teams=(teams[0], teams[1]),
    )


def encode_gc_packet(packet: GCPacket, *, native_little_endian: bool = False) -> bytes:
    """Symmetric encoder, used by tests and by the fake referee."""

    data = bytearray(PACKET_SIZE)
    endian = "<" if native_little_endian else ">"
    data[0:4] = HEADER
    data[4] = packet.version
    data[5] = packet.packet_number
    data[6] = packet.players_per_team
    data[7] = packet.competition_type
    data[8] = int(packet.stopped)
    data[9] = packet.game_phase
    data[10] = packet.state
    data[11] = packet.set_play
    data[12] = int(packet.first_half)
    data[13] = packet.kicking_team
    struct.pack_into(f"{endian}hh", data, 14, packet.secs_remaining, packet.secondary_time)
    for index, team in enumerate(packet.teams):
        base = TEAM_OFFSET + TEAM_SIZE * index
        data[base] = team.team_number
        data[base + 4] = team.score
        data[base + 5] = team.penalty_shot
        struct.pack_into(f"{endian}HH", data, base + 6, team.single_shots, team.message_budget)
        for player in range(MAX_PLAYERS):
            robot = base + ROBOT_OFFSET + ROBOT_SIZE * player
            data[robot] = team.penalties[player]
            data[robot + 1] = team.secs_till_unpenalised[player]
    return bytes(data)


class GameControllerAdapter:
    """Applies official GC packets to a :class:`MatchEngine`."""

    def __init__(self, engine: MatchEngine, *, issuer: str = "game_controller") -> None:
        self.engine = engine
        self.issuer = issuer
        self.last_phase: MatchPhase | None = None
        self.last_set_play = 0

    def parse(self, datagram: bytes) -> GCPacket:
        return parse_gc_packet(datagram)

    def apply(
        self,
        datagram: bytes,
        *,
        seat_by_player: Mapping[tuple[int, int], str],
    ) -> tuple[AdminResult, ...]:
        packet = self.parse(datagram)
        results: list[AdminResult] = []

        if packet.phase is not self.engine.phase:
            results.extend(self._resync_phase(packet.phase))
        for team_index in range(2):
            target_score = packet.teams[team_index].score
            if target_score != self.engine.score[team_index]:
                results.append(self._referee({"action": "set_score", "team": team_index, "value": target_score}))
        results.extend(self._sync_penalties(packet, seat_by_player))
        self.last_phase = packet.phase
        self.last_set_play = packet.set_play
        return tuple(results)

    # -- helpers ---------------------------------------------------------
    def _resync_phase(self, target: MatchPhase) -> list[AdminResult]:
        """Walk the phase machine so a skipped datagram cannot wedge the match."""

        order = list(STATE_TO_PHASE.values())
        current = order.index(self.engine.phase)
        wanted = order.index(target)
        if wanted < current:
            results = [self._referee({"action": "set_phase", "phase": "initial"})]
            current = 0
            if target is MatchPhase.INITIAL:
                return results
        else:
            results = []
        for phase in order[current + 1 : wanted + 1]:
            results.append(self._referee({"action": "set_phase", "phase": phase.value}))
        return results

    def _sync_penalties(
        self, packet: GCPacket, seat_by_player: Mapping[tuple[int, int], str]
    ) -> list[AdminResult]:
        results: list[AdminResult] = []
        for team_index, team in enumerate(packet.teams):
            for player_index, penalty in enumerate(team.penalties, start=1):
                if player_index > packet.players_per_team:
                    break
                seat = seat_by_player.get((team_index, player_index))
                if seat is None:
                    continue
                was_penalized = seat in self.engine.penalties
                if penalty and not was_penalized:
                    results.append(
                        self._referee({"action": "penalize", "seat": seat, "code": f"gc_penalty_{penalty}"})
                    )
                elif not penalty and was_penalized:
                    results.append(self._referee({"action": "unpenalize", "seat": seat}))
        return results

    def _referee(self, params: dict[str, object]) -> AdminResult:
        return self.engine.apply_admin(
            AdminCommand(AdminVerb.REFEREE, params, issuer=self.issuer),
            issuer_kind=self.issuer,
        )
