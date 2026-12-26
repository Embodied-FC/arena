"""Arena layer: match state machine, refereeing, GameController, runner and replay."""

from __future__ import annotations

from .binding import ArenaRobotProvider
from .engine import AdminResult, ArenaConfig, MatchEngine, RobotSpec
from .game_controller import (
    GCPacket,
    GCTeamInfo,
    GameControllerProtocolError,
    official_gc_packet,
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
    "ArenaRobotProvider",
    "FieldSpec",
    "GCPacket",
    "GCTeamInfo",
    "GameControllerProtocolError",
    "MatchEngine",
    "MatchRecorder",
    "MatchRunner",
    "RefereeCall",
    "ReplayBundle",
    "ReplayError",
    "ReplayFrame",
    "RobotSpec",
    "TickReport",
    "apply_frame",
    "load_bundle",
    "official_gc_packet",
    "parse_gc_packet",
    "summary",
]
