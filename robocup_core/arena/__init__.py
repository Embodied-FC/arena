"""Arena layer: match state machine, refereeing, GameController, runner and replay."""

from __future__ import annotations

from .binding import ArenaSeatProvider
from .engine import AdminResult, ArenaConfig, MatchEngine, SeatSpec
from .game_controller import (
    GCPacket,
    GCTeamInfo,
    GameControllerAdapter,
    GameControllerProtocolError,
    encode_gc_packet,
    parse_gc_packet,
)
from .recording import MatchRecorder
from .referee import AutoReferee, FieldSpec, RefereeCall
from .replay import (
    ReplayBundle,
    ReplayError,
    ReplayFrame,
    apply_frame,
    load_bundle,
    summary,
)
from .runner import MatchRunner, TickReport

__all__ = [
    "AdminResult",
    "AutoReferee",
    "ArenaConfig",
    "ArenaSeatProvider",
    "FieldSpec",
    "GCPacket",
    "GCTeamInfo",
    "GameControllerAdapter",
    "GameControllerProtocolError",
    "MatchEngine",
    "MatchRecorder",
    "MatchRunner",
    "RefereeCall",
    "ReplayBundle",
    "ReplayError",
    "ReplayFrame",
    "SeatSpec",
    "TickReport",
    "apply_frame",
    "encode_gc_packet",
    "load_bundle",
    "parse_gc_packet",
    "summary",
]
