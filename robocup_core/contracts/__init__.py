"""Pure contracts shared by every layer.

Nothing in this package imports MuJoCo, torch, ROS or a web framework: importing
it must stay cheap enough to run inside a headless referee process or a browser
backend.
"""

from __future__ import annotations

from .control import ControlAuthority, ControlSource, PilotIdentity, PilotKind, RobotCapabilities
from .embodiment import (
    ActuatorCommand,
    BackendKind,
    HighLevelPassthrough,
    JointTarget,
    ProprioState,
    RefereeResettable,
    RobotPlant,
    WorldPose,
)
from .observation import BallObservation, BallSource, PublicMatchState, SeatObservation, VisibleRobot
from .rules import (
    AdminCommand,
    AdminVerb,
    ArenaAdminSource,
    CommandRuleGate,
    GateDecision,
    MatchPhase,
    SessionMode,
    WorldSnapshot,
)
from .sensors import (
    CameraFrame,
    CameraFrameSource,
    DetectionResult,
    FrameDetector,
    SensorCapability,
    SensorFeed,
    SensorKind,
    SensorProvider,
    SensorSample,
    SensorSpec,
)
from .skills import (
    Affordance,
    SkillCommand,
    SkillKind,
    SkillPack,
    SkillParamError,
    SkillPhase,
    SkillReceipt,
    SkillSpec,
)

__all__ = [
    "ActuatorCommand",
    "AdminCommand",
    "AdminVerb",
    "Affordance",
    "ArenaAdminSource",
    "BackendKind",
    "BallObservation",
    "CameraFrame",
    "CameraFrameSource",
    "BallSource",
    "CommandRuleGate",
    "ControlAuthority",
    "DetectionResult",
    "ControlSource",
    "FrameDetector",
    "GateDecision",
    "HighLevelPassthrough",
    "JointTarget",
    "MatchPhase",
    "PilotIdentity",
    "PilotKind",
    "ProprioState",
    "PublicMatchState",
    "RefereeResettable",
    "RobotCapabilities",
    "RobotPlant",
    "SeatObservation",
    "SensorCapability",
    "SensorFeed",
    "SensorKind",
    "SensorProvider",
    "SensorSample",
    "SensorSpec",
    "SessionMode",
    "SkillCommand",
    "SkillKind",
    "SkillPack",
    "SkillParamError",
    "SkillPhase",
    "SkillReceipt",
    "SkillSpec",
    "VisibleRobot",
    "WorldPose",
    "WorldSnapshot",
]
