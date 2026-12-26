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
    JointTarget,
    ProprioState,
    RefereeResettable,
    RobotPlant,
    WorldPose,
)
from .pose import Pose2D
from .observation import BallObservation, BallSource, PublicMatchState, RobotObservation, VisibleRobot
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
    "JointTarget",
    "MatchPhase",
    "PilotIdentity",
    "PilotKind",
    "ProprioState",
    "PublicMatchState",
    "RefereeResettable",
    "RobotCapabilities",
    "RobotPlant",
    "RobotObservation",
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
    "Pose2D",
    "WorldSnapshot",
]
