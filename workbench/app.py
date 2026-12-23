"""Composition root: MuJoCo scene + arena + seats + console + spectator + renderer.

The workbench is the only place that knows about *all* seats.  The kernel keeps
serving one seat per gateway, unchanged.  Autopilots live here too: they are
just another Pilot (a scripted one), so the kernel cannot tell an AI seat from a
human or another external Pilot.
"""

from __future__ import annotations

import math
import time
import xml.etree.ElementTree as ET
from collections import deque
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Callable, Mapping

from robocup_core.arena import (
    ArenaConfig,
    ArenaSeatProvider,
    AutoReferee,
    AdminResult,
    FieldSpec,
    MatchEngine,
    MatchRecorder,
    MatchRunner,
    SeatSpec,
    TickReport,
)
from robocup_core.backends.mujoco import (
    CameraPerception,
    MujocoScene,
    SceneSensorProvider,
    TouchTracker,
)
from robocup_core.contracts import (
    AdminCommand,
    AdminVerb,
    BackendKind,
    ControlSource,
    MatchPhase,
    PilotKind,
    SessionMode,
    SkillCommand,
    WorldPose,
)
from robocup_core.robot.assets.registry import RobotAsset

from .analysis import MatchAnalysis
from .console import PilotWebConsole
from .match_view import MatchView
from .official_gc import DEFAULT_GC_BINARY, OfficialGameControllerBridge, OfficialMatchMirror
from .pitch import (
    BEIJING, FIFA, FieldDimensions, build_pitch_only_xml, demo_field_dimensions, field_for_mode, tinted_robot_xml,
)
from .playtest_clock import PlaytestClock
from .spectator import SpectatorServer, capture_inspection, capture_match
from .team_plugins import SeatPilotContext, SeatPilotFactory
from .trials import REST_S, TrialRun, TrialStart

if TYPE_CHECKING:
    from robocup_core.robot.gateway import RobotGateway

AUTOPILOTS = ("none", "chase", "walk")
AI_MODES = ("none", "red", "all")
QUICK_GAME_SEAT = "blue_1"
ROOM_MAX_PLAYERS_PER_TEAM = 11

# Static restart slots for a 22-seat physical match.
OPENING_FIFA = ((-49, 0), (-27, 19), (-31, 6), (-31, -6), (-27, -19),
              (-19, 0), (-11, 8), (-11, -8), (-10, 0), (-5, 20), (-5, -20))
OPENING_FIVE = ((-10.1, 0), (-1.8, 0), (-3.2, -2.9), (-6.2, 2.6), (-6.2, -2.6))


def kickoff_pose(number: int, team: int, owner: int, *, five: bool = False) -> WorldPose:
    if five:
        x, y = (-2.6, 0) if number == 2 and team != owner else OPENING_FIVE[number-1]
    else:
        x, y = (-1.8, 0) if number == 9 and team == owner else OPENING_FIFA[number-1]
    return WorldPose(x, y, 0.0) if team == 1 else WorldPose(-x, -y, math.pi)


@dataclass(frozen=True, slots=True)
class SeatSetup:
    """One occupied seat: who plays it and what drives it by default."""

    seat: str
    team_id: int
    pose: WorldPose
    auto: str = "none"

    def __post_init__(self) -> None:
        if self.auto not in AUTOPILOTS:
            raise ValueError(f"unknown autopilot {self.auto!r}; expected {AUTOPILOTS}")


DEFAULT_SEATS: tuple[SeatSetup, ...] = (
    SeatSetup("blue_1", 1, WorldPose(-1.2, 0.0, 0.0)),
    SeatSetup("red_1", 2, WorldPose(1.2, 0.8, math.pi)),
)

QUICK_GAME_SEATS: tuple[SeatSetup, ...] = (
    SeatSetup(QUICK_GAME_SEAT, 1, WorldPose(-1.8, 0.0, 0.0)),
    SeatSetup("blue_2", 1, WorldPose(-4.0, -2.1, 0.0), "chase"),
    SeatSetup("red_1", 2, WorldPose(3.0, 0.6, math.pi), "chase"),
    SeatSetup("red_2", 2, WorldPose(4.0, 2.1, math.pi), "chase"),
)


def _quick_game_kickoff_poses(owner: int) -> dict[str, WorldPose]:
    """The original layout gives blue kickoff; rotate and swap teams for red."""
    if owner == 0:
        return {seat.seat: seat.pose for seat in QUICK_GAME_SEATS}
    poses = {}
    for seat in QUICK_GAME_SEATS:
        number = seat.seat.split("_", 1)[1]
        side, yaw = ("red", math.pi) if seat.team_id == 1 else ("blue", 0.0)
        poses[f"{side}_{number}"] = WorldPose(-seat.pose.x, -seat.pose.y, yaw)
    return poses


def _room_roster(per_team: int) -> dict[str, int]:
    return {f"{side}_{number}": team for side, team in (("blue", 1), ("red", 2))
            for number in range(1, per_team + 1)}


def _small_room_kickoff_poses(per_team: int, field: FieldDimensions, owner: int) -> dict[str, WorldPose]:
    """Keep the familiar room formation for 1v1 and 2v2."""
    poses = _quick_game_kickoff_poses(owner)
    scale_x = min(1.0, field.length / 22.0)
    # The defending pair starts 1.5 m apart across the pitch. Keep at least
    # a metre of side-to-side clearance when compacting the formation.
    scale_y = min(1.0, max(2.0 / 3.0, field.width / 14.0))
    opening_side = "blue" if owner == 0 else "red"
    return {
        seat: WorldPose(
            x=pose.x * scale_x if seat.startswith(opening_side) else math.copysign(
                max(abs(pose.x) * scale_x, field.circle_radius + .3), pose.x,
            ),
            y=pose.y * scale_y,
            yaw=pose.yaw,
        )
        for seat, pose in poses.items()
        if int(seat.split("_")[1]) <= per_team
    }


def room_match_kickoff_poses(per_team: int, field: FieldDimensions, owner: int) -> dict[str, WorldPose]:
    """Return every seat's kickoff pose; owner is the zero-based team index."""
    if per_team <= 2:
        return _small_room_kickoff_poses(per_team, field, owner)
    roster = _room_roster(per_team)
    if (per_team, field) in ((5, BEIJING), (11, FIFA)):
        return {
            seat: kickoff_pose(int(seat.rsplit("_", 1)[1]), team, owner + 1, five=per_team == 5)
            for seat, team in roster.items()
        }

    # Reserve the front slot for kickoff. Each of the other rows holds at
    # most five T2s at least a metre apart on the narrowest custom pitch.
    front = max(.85, 1.8 * min(1., field.length / 22.))
    defending_front = max(front + .25, field.circle_radius + .35)
    first_row = max(defending_front + 1., .45 * field.half_length)
    last_row = field.half_length - .6
    rows = math.ceil((per_team - 1) / 5)
    depth = (last_row - first_row) / max(1, rows - 1)
    base_count, remainder = divmod(per_team - 1, rows)
    support = []
    for row in range(rows):
        count = base_count + (row < remainder)
        span = min(field.width - 1., max(1.25 * (count - 1), field.width * .35))
        support.extend(
            (-(first_row + depth * row), 0. if count == 1 else span * (index / (count - 1) - .5))
            for index in range(count)
        )

    poses = {}
    for side, team in (("blue", 1), ("red", 2)):
        striker_x = front if team == owner + 1 else defending_front
        for number, (x, y) in enumerate([(-striker_x, 0.), *support], 1):
            poses[f"{side}_{number}"] = WorldPose(x, y, 0.) if team == 1 else WorldPose(-x, -y, math.pi)
    return poses


def room_match_seats(per_team: int, field: FieldDimensions, owner: int) -> tuple[SeatSetup, ...]:
    poses = room_match_kickoff_poses(per_team, field, owner)
    return tuple(SeatSetup(seat, team, poses[seat], "chase") for seat, team in _room_roster(per_team).items())


def seats_for_match(
    per_team: int,
    *,
    field_length: float = 3.0,
    field_width: float = 2.4,
    ai: str = "none",
    pitch: str = "none",
    opening_team: int = 1,
    kickoff_formation: bool = False,
) -> tuple[SeatSetup, ...]:
    """Build a symmetric home/away roster (``per_team`` seats each side)."""

    if per_team <= 0:
        raise ValueError("per_team must be positive")
    if ai not in AI_MODES:
        raise ValueError(f"unknown ai mode {ai!r}; expected {AI_MODES}")
    if kickoff_formation and (per_team, pitch) != (5, "stadium"):
        raise ValueError("kickoff_formation requires 5 seats per team on the stadium pitch")
    if kickoff_formation or (per_team, pitch) in ((5, "beijing2026"), (11, "fifa")):
        def opening_pose(number: int, team: int) -> WorldPose:
            if kickoff_formation:
                # Mirror the neutral, pre-kickoff lineup on the demo stadium.
                return kickoff_pose(number, team, team, five=True)
            return kickoff_pose(number, team, opening_team, five=per_team == 5)

        return tuple(
            SeatSetup(f"{color}_{n}", team, opening_pose(n, team),
                      "chase" if ai == "all" or (ai == "red" and team == 2) else "none")
            for color, team in (("blue", 1), ("red", 2)) for n in range(1, per_team + 1)
        )
    half_length = field_length * 0.5
    spread = min(field_width * 0.5 - 0.4, 0.55 * max(1, per_team - 1))
    seats: list[SeatSetup] = []
    for index in range(per_team):
        offset = 0.0 if per_team == 1 else -spread + 2.0 * spread * index / (per_team - 1)
        auto = "chase" if ai == "all" else "none"
        seats.append(
            SeatSetup(f"blue_{index + 1}", 1, WorldPose(-half_length + 0.3, offset, 0.0), auto)
        )
    for index in range(per_team):
        offset = 0.0 if per_team == 1 else -spread + 2.0 * spread * index / (per_team - 1)
        auto = "chase" if ai in ("red", "all") else "none"
        seats.append(
            SeatSetup(
                f"red_{index + 1}", 2, WorldPose(half_length - 0.3, offset, math.pi), auto
            )
        )
    return tuple(seats)


@dataclass(frozen=True, slots=True)
class WorkbenchConfig:
    field_length: float = 3.0
    field_width: float = 2.4
    goal_width: float = 1.2
    seats: tuple[SeatSetup, ...] = DEFAULT_SEATS
    ball_position: tuple[float, float, float] | None = None
    ai: str = "none"  # legacy switch: applies autopilots on top of seats
    record: Path | None = None
    host: str = "127.0.0.1"
    port: int = 0
    push_hz: float = 20.0
    decimation: int | None = None
    dt_s: float = 0.02
    pitch: str = "none"
    wait_for_pilot: bool = False
    duration_s: float = 600.0
    team_radio: bool = True
    team_policies: Mapping[int, SeatPilotFactory] = field(default_factory=dict)
    opening_team: int = 1
    pose_seats: tuple[str, ...] = ()
    external_seats: frozenset[str] = frozenset()
    record_analysis: bool = False
    hardware_only: bool = False
    referee_controls: bool = True
    quick_game: bool = False
    room_match: bool = False
    playtest: bool = False
    official_gc: bool = False
    gc_binary: Path = DEFAULT_GC_BINARY

    def __post_init__(self) -> None:
        if self.opening_team not in (1, 2):
            raise ValueError("opening_team must be 1 or 2")
        if self.ball_position is None:
            object.__setattr__(self, "ball_position", (
                0. if self.pitch in ("fifa", "beijing2026", "custom") else -.3, 0., .11,
            ))
        if not self.seats:
            raise ValueError("workbench needs at least one seat")
        if self.ai not in AI_MODES:
            raise ValueError(f"unknown ai mode {self.ai!r}; expected {AI_MODES}")
        if self.pitch not in ("none", "compact", "stadium", "beijing2026", "fifa", "custom"):
            raise ValueError(f"unknown pitch mode {self.pitch!r}")
        if self.pitch == "custom":
            field_for_mode(self.pitch, self.field_length, self.field_width, self.goal_width)
        if len({seat.seat for seat in self.seats}) != len(self.seats):
            raise ValueError("duplicate seat names in WorkbenchConfig.seats")
        resolved = {seat.seat: seat for seat in self.resolved_seats()}
        if set(self.pose_seats) - (resolved.keys() - self.external_seats):
            raise ValueError("leg pose requires a software seat in the roster")
        if self.external_seats - resolved.keys():
            raise ValueError("external motion requires a seat in the roster")
        policies = dict(self.team_policies)
        if policies.keys() - set(self.teams.values()) or not all(callable(p) for p in policies.values()):
            raise ValueError("team policies must map roster team IDs to seat pilot factories")
        object.__setattr__(self, "team_policies", MappingProxyType(policies))
        if any(resolved[seat].auto != "none" or resolved[seat].team_id in policies
               for seat in self.external_seats):
            raise ValueError("external seats cannot run an autopilot")
        all_external = self.external_seats == resolved.keys()
        if self.hardware_only and not all_external:
            raise ValueError("hardware_only requires an entirely external roster")
        if all_external and not self.hardware_only:
            raise ValueError("an entirely external roster requires hardware_only")
        if self.hardware_only and self.wait_for_pilot:
            raise ValueError("hardware_only cannot wait for a Pilot")
        if self.official_gc:
            if (self.host != "127.0.0.1" or self.hardware_only or self.external_seats
                    or self.quick_game or self.playtest or self.wait_for_pilot):
                raise ValueError("official GameController requires a local software match with referee kickoff")
            counts = [sum(s.team_id == team for s in self.seats) for team in (1, 2)]
            if set(self.teams.values()) != {1, 2} or not all(1 <= count <= 20 for count in counts):
                raise ValueError("official GameController requires blue and red rosters of 1–20 players")
            object.__setattr__(self, "referee_controls", False)
        if self.playtest:
            if (self.host != "127.0.0.1" or self.hardware_only or self.external_seats
                    or self.quick_game or self.wait_for_pilot):
                raise ValueError("Playtest requires a local software match with immediate kickoff")
            object.__setattr__(self, "referee_controls", False)
        if self.quick_game:
            if (self.host != "127.0.0.1" or self.hardware_only or self.external_seats
                    or policies or self.wait_for_pilot or self.pitch != "stadium"
                    or tuple(resolved.values()) != QUICK_GAME_SEATS):
                raise ValueError("quick game requires the local 2v2 software roster on the stadium pitch")
            object.__setattr__(self, "referee_controls", False)
        if self.room_match:
            per_team = len(self.seats) // 2
            if (self.host != "127.0.0.1" or self.external_seats or self.pitch == "none"
                    or not 1 <= per_team <= ROOM_MAX_PLAYERS_PER_TEAM
                    or self.teams != _room_roster(per_team)):
                raise ValueError("room matches require a local software roster of 1–11 players per team on a pitch")

    @property
    def field(self) -> Mapping[str, float]:
        if self.pitch in ("fifa", "stadium", "beijing2026", "custom"):
            field = field_for_mode(self.pitch, self.field_length, self.field_width, self.goal_width)
            return {"half_length": field.half_length, "half_width": field.half_width,
                    "goal_width": field.goal_width}
        return {
            "half_length": self.field_length * 0.5,
            "half_width": self.field_width * 0.5,
            "goal_width": self.goal_width,
        }

    @property
    def teams(self) -> Mapping[str, int]:
        return {seat.seat: seat.team_id for seat in self.seats}

    def resolved_seats(self) -> tuple[SeatSetup, ...]:
        """Apply the legacy ``ai`` switch to the per-seat autopilot setting."""

        if self.ai == "none":
            return tuple(self.seats)
        resolved = []
        chase_team = 2 if self.ai == "red" else None
        for seat in self.seats:
            auto = seat.auto
            if auto == "none" and (chase_team is None or seat.team_id == chase_team):
                auto = "chase"
            resolved.append(replace(seat, auto=auto))
        return tuple(resolved)


class Workbench:
    """Owns the whole playable run: scene, match, seats, UI, renderer."""

    def __init__(
        self, asset: RobotAsset, config: WorkbenchConfig | None = None, *,
        configure_robot_spec: Callable | None = None,
    ) -> None:
        self.asset = asset
        self.config = config or WorkbenchConfig()
        if self.config.quick_game and asset.family != "t2":
            raise ValueError("quick game requires the T2 Three.js assets")
        self.seats: tuple[SeatSetup, ...] = self.config.resolved_seats()
        self.player_numbers: dict[str, int] = {}
        roster_counts: dict[int, int] = {}
        for seat in self.seats:
            roster_counts[seat.team_id] = roster_counts.get(seat.team_id, 0) + 1
            self.player_numbers[seat.seat] = roster_counts[seat.team_id]
        self.beijing = self.config.pitch == "beijing2026" and roster_counts == {1: 5, 2: 5}
        self.full_match = self.beijing or (self.config.pitch == "fifa" and roster_counts == {1: 11, 2: 11})
        if self.config.pose_seats and asset.key != "t2/v1p2-games-2026":
            raise ValueError("synthetic leg pose requires the T2 v1p2 model")
        self.pitch_dimensions = (
            None
            if self.config.pitch == "none"
            else field_for_mode(
                self.config.pitch,
                self.config.field_length,
                self.config.field_width,
                self.config.goal_width,
            )
        )
        if self.pitch_dimensions is not None:
            self.field_length = float(self.pitch_dimensions.length)
            self.field_width = float(self.pitch_dimensions.width)
            self.goal_width = float(self.pitch_dimensions.goal_width)
        else:
            self.field_length = self.config.field_length
            self.field_width = self.config.field_width
            self.goal_width = self.config.goal_width
        self.view_dimensions = self.pitch_dimensions or demo_field_dimensions(
            self.field_length, self.field_width, self.goal_width, goal_height=1.0,
        )
        self._scene_dir = (
            None if self.pitch_dimensions is None else TemporaryDirectory(prefix="touchline-scene-")
        )
        self.scene = self._build_scene(configure_robot_spec)
        self.external_motion: dict[str, Callable[[], None]] = {}
        self.external_sensors: dict[str, Callable[[], None]] = {}
        self.external_status: dict[str, Callable[[], str]] = {}
        step_s = float(self.scene.model.opt.timestep)
        self.decimation = (
            max(1, round(self.config.dt_s / step_s))
            if self.config.decimation is None else self.config.decimation
        )
        self.dt_s = self.decimation * step_s
        self.perception = CameraPerception(self.scene)
        specs = tuple(SeatSpec(seat.seat, seat.team_id, seat.seat) for seat in self.seats)
        self.engine = (
            OfficialMatchMirror(specs, self.config.duration_s) if self.config.official_gc else
            MatchEngine(specs, config=ArenaConfig(
                session_mode=SessionMode.INTERACTIVE, restrict_set_play=True,
                half_duration_s=self.config.duration_s,
            ))
        )
        self.gateways, self.pilots = self._build_seats()
        self.referee_calls: list = []
        self.match_events = deque(maxlen=20)
        self._restart_release_at = 0.0
        self._restart_owner_touched = False
        self._renderer = None
        self._player_renderer = None
        self.game = None
        self._autopilot_seq: dict[str, int] = {}
        self._quick_game_round = 0
        self._trial_round = 0
        self._trial: TrialRun | None = None
        self.official_gc: OfficialGameControllerBridge | None = None
        self.runner = self._build_runner()
        self.match_view = MatchView(
            analysis=MatchAnalysis(self) if self.config.record_analysis else None
        )
        self.console = PilotWebConsole(
            self.gateways,
            host=self.config.host,
            port=self.config.port,
            push_hz=self.config.push_hz,
            field={
                **self.view_dimensions.to_payload(),
                "half_length": self.field_length * 0.5,
                "half_width": self.field_width * 0.5,
            },
            teams=self.config.teams,
            autopilots={name: pilot.identity for name, pilot in self.pilots.items()},
            match_view=self.match_view,
            match_only=self.config.hardware_only,
            referee_controls=self.config.referee_controls,
            quick_game_seat=QUICK_GAME_SEAT if self.config.quick_game else None,
            quick_game_duration_s=self.config.duration_s if self.config.quick_game else None,
            playtest=self.config.playtest,
        )
        self.spectator: SpectatorServer | None = None
        self._waiting_for_pilot = self.config.wait_for_pilot
        self._hardware_started = False
        if self.config.official_gc:
            assert isinstance(self.engine, OfficialMatchMirror)
            try:
                self.official_gc = OfficialGameControllerBridge(self, self.engine, self.config.gc_binary)
                self.console.attach_official_gc(self.official_gc)
            except BaseException:
                self.stop()
                raise
        elif self.config.hardware_only or self.config.quick_game or self.config.room_match:
            self.runner.apply_admin(AdminCommand(AdminVerb.PAUSE, {"paused": True}))
        elif not self._waiting_for_pilot:
            self._kickoff()
        self.playtest_clock = PlaytestClock(self) if self.config.playtest else None
        self._playtest_reload: Callable[[], bool] | None = None
        self._publish_match()

    # -- building --------------------------------------------------------
    def _build_scene(self, configure_robot_spec: Callable | None = None) -> MujocoScene:
        base_xml = None
        robot_models: dict[str, Path] = {}
        if self._scene_dir is not None:
            cache_dir = Path(self._scene_dir.name)
            base_xml = build_pitch_only_xml(
                self.pitch_dimensions, cache_dir,
                physics_options=ET.parse(self.asset.model_path).find("option"),
            )
            by_team = {team: tinted_robot_xml(self.asset, team, cache_dir)
                       for team in {seat.team_id for seat in self.seats}}
            robot_models = {seat.seat: by_team[seat.team_id] for seat in self.seats}
        scene = (MujocoScene(base_xml=base_xml) if configure_robot_spec is None
                 else MujocoScene(base_xml=base_xml, configure_robot_spec=configure_robot_spec))
        for seat in self.seats:
            scene.add_robot(
                self.asset,
                robot_id=seat.seat,
                team_id=seat.team_id,
                pose=seat.pose,
                model_path=robot_models.get(seat.seat),
            )
        scene.add_ball(position=self.config.ball_position)
        return scene.build()

    def _build_seats(self) -> tuple[dict[str, RobotGateway], dict[str, ControlSource]]:
        if self.config.hardware_only:
            return {}, {}

        from robocup_core.robot.authority import SingleSourceAuthority
        from robocup_core.robot.executor import SkillExecutor
        from robocup_core.robot.gates import MatchPhaseGate
        from robocup_core.robot.gateway import RobotGateway
        from robocup_core.robot.recovery_guard import RecoveryConfig, RecoveryGuard
        from robocup_core.robot.sensors.registry import default_sensor_registry
        from robocup_core.robot.skill_registry import default_skill_registry
        from robocup_core.testing import ScriptedPilot

        from .team_radio import RadioSensors, TeamRadio

        registry = default_skill_registry()
        sensors = default_sensor_registry("mujoco").capabilities()
        gateways: dict[str, RobotGateway] = {}
        pilots: dict[str, ControlSource] = {}
        rosters = {
            team: MappingProxyType(
                {s.seat: self.player_numbers[s.seat] for s in self.seats if s.team_id == team}
            )
            for team in self.config.team_policies
        }
        channels = {team: TeamRadio(roster) for team, roster in rosters.items() if self.config.team_radio}
        for seat in self.engine.seats:
            if seat.seat in self.config.external_seats:
                continue
            specs = registry.specs(self.asset, backend=BackendKind.MUJOCO)
            capabilities = self.asset.capabilities(
                backend=BackendKind.MUJOCO, skills=specs, sensors=sensors, robot_id=seat.seat
            )
            provider = ArenaSeatProvider(self.engine, SceneSensorProvider(
                self.scene, perception=self.perception, leg_poses=seat.seat in self.config.pose_seats))
            channel = channels.get(seat.team_id)
            lease_clock = (lambda: self.scene.sim_time) if self.config.playtest else time.monotonic
            gateway = RobotGateway(
                plant=self.scene.plant(seat.seat),
                sensors=RadioSensors(provider, channel) if channel else provider,
                capabilities=capabilities,
                authority=SingleSourceAuthority(capabilities, lease_timeout_s=120.0, clock=lease_clock),
                executor=SkillExecutor(
                    capabilities=capabilities,
                    packs=registry.build(self.asset, backend=BackendKind.MUJOCO, device="cpu"),
                    gate=(
                        MatchPhaseGate(ready_motion=True, recover_in_set=True, exempt_skills=("hold",))
                        if self.config.official_gc else MatchPhaseGate()
                    ),
                    guard=RecoveryGuard(RecoveryConfig(fallen_latch_s=.15, retry_after_cooldown=True)),
                ),
            )
            gateways[seat.seat] = gateway
            factory = self.config.team_policies.get(seat.team_id)
            if factory is not None:
                pilots[seat.seat] = factory(SeatPilotContext(
                    seat=seat.seat, team_id=seat.team_id, roster=rosters[seat.team_id],
                    pitch=self.config.pitch, robot_family=self.asset.family,
                    half_length=self.field_length/2, half_width=self.field_width/2,
                    goal_width=self.goal_width,
                    transmit=partial(channel.send, seat.seat) if channel else None,
                ))
            else:
                pilots[seat.seat] = ScriptedPilot(f"scripted:{seat.seat}", PilotKind.SCRIPTED)
        return gateways, pilots

    def _build_runner(self) -> MatchRunner:
        recorder = None
        if self.config.record is not None:
            recorder = MatchRecorder(
                self.config.record,
                nq=self.scene.model.nq,
                seats=[
                    {"seat": spec.seat, "robot_id": spec.robot_id, "team_id": spec.team_id}
                    for spec in self.engine.seats
                ],
                decimation=self.decimation,
                dt_s=self.dt_s,
            )
        self._touch = TouchTracker(self.scene)
        self.touches: list[tuple[str, float]] = []
        self._referee = AutoReferee(
            FieldSpec.from_dimensions(self.view_dimensions),
            team_for_positive_x=0,
            team_of=self.engine.team_index,
        )
        holder: dict[str, Any] = {}

        def on_referee_call(call) -> bool | None:
            if self.official_gc is not None:
                return self.official_gc.observe_call(call)
            if self.game:
                self.game.highlight(self.scene.data, self.engine, call)
            self.referee_calls.append(call)
            self.match_events.append({**call.to_payload(), "source": "auto"})
            if self._trial is not None:
                self._trial.call = call
                return
            restart_at = call.restart_position or (0.0, 0.0, 0.11)
            if call.kind == "goal":
                poses = None
                if self.config.quick_game:
                    poses = _quick_game_kickoff_poses(call.restart_team)
                elif self.config.room_match:
                    poses = room_match_kickoff_poses(len(self.seats) // 2, self.view_dimensions, call.restart_team)
                elif self.full_match:
                    poses = {s.seat: kickoff_pose(self.player_numbers[s.seat], s.team_id,
                                                 call.restart_team + 1, five=self.beijing) for s in self.seats}
                if poses is not None:
                    self.scene.reset(poses)
                    for gateway in self.gateways.values():
                        gateway.reset_motion()
            self.scene.place_ball(tuple(restart_at))
            self._touch.reset()
            self._restart_release_at = self.scene.sim_time + 10.0
            holder["runner"].apply_admin(
                AdminCommand(
                    AdminVerb.REFEREE,
                    {"action": "set_phase", "phase": "play", "preserve_set_play": True},
                    issuer="auto_referee",
                ),
                issuer_kind="auto_referee",
            )

        runner = MatchRunner(
            engine=self.engine,
            gateways=self.gateways,
            step_world=self._step_world,
            decimation=self.decimation,
            dt_s=self.dt_s,
            recorder=recorder,
            capture=lambda: self.scene.data.qpos,
            ball=self.scene.ball_position,
            clock=lambda: self.scene.sim_time,
            referee=self._referee,
            on_referee_call=on_referee_call,
            last_touch=self._last_touch,
            external_seats=self.config.external_seats,
            apply_physics_calls=not self.config.official_gc,
        )
        holder["runner"] = runner
        return runner

    def _step_world(self, count: int) -> None:
        self._begin_world_step()
        self._integrate_world(count)

    def _begin_world_step(self) -> None:
        assigned = self.config.external_seats
        if self.external_motion.keys() != assigned or self.external_sensors.keys() != assigned:
            raise RuntimeError("each external seat needs its hardware motion and sensor callbacks")
        for update in self.external_motion.values():
            update()
        # The runner has just sampled all seats, but has not advanced qpos yet.
        if self.match_view.analysis is not None:
            self.match_view.analysis.capture(self)
        if self._player_renderer is not None and not self.config.playtest:
            self._player_renderer.publish(self.scene.data)
        self._restart_owner_touched = False

    def _integrate_world(self, count: int) -> None:
        owner = self.engine.set_play_team

        def record_touch():
            touch = self._touch.update()
            if self.official_gc is not None:
                self.official_gc.observe_robot_contacts()
                self.official_gc.observe_ball()
            if touch:
                self.touches.append(touch)
                if self._trial is not None:
                    self._trial.contact(touch[0])
            if self.game and touch and self.engine.phase is MatchPhase.PLAY:
                self.game.contact(touch)
            if owner is not None and touch is not None and self.engine.team_index(touch[0]) == owner:
                self._restart_owner_touched = True
            for update in self.external_sensors.values():
                update()

        self.scene.step(count, after_step=record_touch)

    def _last_touch(self):
        if self.official_gc is not None:
            return self.official_gc.last_touch()
        if self.engine.set_play != "none" and (
            self.scene.sim_time >= self._restart_release_at
            or self._restart_owner_touched
        ):
            self.runner.apply_admin(AdminCommand(
                AdminVerb.REFEREE, {"action": "set_play", "play": "none"},
                issuer="auto_referee",
            ))
        return self._touch.last

    def _referee_action(self, action: str, seat: str | None) -> AdminResult:
        if not self.config.referee_controls:
            return AdminResult(False, "referee_read_only")
        if self.config.hardware_only:
            if not self._hardware_started:
                return AdminResult(False, "hardware_start_pending")
            if action in ("start", "resume") and self._pending_hardware():
                return AdminResult(False, "hardware_not_ready")
        phase = self.engine.phase
        issuer = "human_referee"

        def apply(verb, **params):
            return self.runner.apply_admin(AdminCommand(verb, params, issuer=issuer))

        if action == "pause" and phase is MatchPhase.PLAY and not self.engine.paused:
            return apply(AdminVerb.PAUSE, paused=True)
        if action == "resume" and phase is MatchPhase.SET:
            result = apply(AdminVerb.REFEREE, action="set_phase", phase="play")
            if result.accepted and self.full_match:
                self._award_opening()
            return result
        if action == "resume" and phase is MatchPhase.PLAY and self.engine.paused:
            return apply(AdminVerb.PAUSE, paused=False)
        if action == "start" and phase in (MatchPhase.INITIAL, MatchPhase.READY):
            self._kickoff(issuer=issuer)
            self._waiting_for_pilot = False
            return AdminResult(True, "kickoff")
        if action in self.match_view.seat_actions and phase in (MatchPhase.SET, MatchPhase.PLAY):
            if seat not in self.player_numbers:
                return AdminResult(False, "unknown_seat")
            if (seat in self.engine.penalties) == (action == "penalize"):
                return AdminResult(False, "invalid_match_state")
            return apply(AdminVerb.REFEREE, action=action, seat=seat, code="manual")
        if action == "new_match" and phase in (MatchPhase.INITIAL, MatchPhase.FINISHED):
            result = apply(AdminVerb.RESET_EPISODE)
            if result.accepted:
                apply(AdminVerb.REFEREE, action="set_phase", phase="set")
        elif action == "restart" and phase in (MatchPhase.SET, MatchPhase.PLAY):
            result = apply(AdminVerb.REFEREE, action="restart")
        else:
            return AdminResult(False, "invalid_match_state")

        if result.accepted:
            self._waiting_for_pilot = False
            apply(AdminVerb.REFEREE, action="set_play", play="kickoff")
            apply(AdminVerb.PAUSE, paused=True)
            self._reset_field(fresh=action == "new_match")
            self.scene.place_ball((0.0, 0.0, self._referee.field.ball_radius))
        return result

    def _reset_field(self, *, fresh: bool) -> None:
        if fresh and self.match_view.analysis is not None:
            self.match_view.analysis.clear()
        if self.game:
            self.game.restart(fresh)
        self.scene.reset()
        for gateway in self.gateways.values():
            gateway.reset_motion()
        self._touch.reset()
        self._referee.reset()
        self._restart_release_at = 0.0
        self._restart_owner_touched = False

    def _quick_play(self, generation: int) -> AdminResult:
        if self._trial is not None:
            return AdminResult(False, "trial_in_progress")
        phase = self.engine.phase
        if phase is MatchPhase.PLAY:
            # A goal or out restarts the play generation. Rejoining still
            # resumes this game even if the browser saw the previous one.
            return AdminResult(True, "already_playing")
        if generation != self.engine.generation:
            return AdminResult(False, "stale_generation")
        if phase not in (MatchPhase.INITIAL, MatchPhase.FINISHED):
            return AdminResult(False, "invalid_match_state")
        if phase is MatchPhase.FINISHED:
            self.runner.apply_admin(AdminCommand(AdminVerb.RESET_EPISODE, issuer="quick_game"))
            self._reset_field(fresh=True)
            self.referee_calls.clear()
            self.match_events.clear()
        self._quick_game_round += 1
        self._kickoff(issuer="quick_game")
        self.match_events.append({"kind": "start", "source": "human", "sim_time_s": self.scene.sim_time})
        return AdminResult(True, "kickoff")

    def _reset_trial_match(self) -> None:
        self.runner.apply_admin(AdminCommand(AdminVerb.RESET_EPISODE, issuer="trial"))
        self.runner.apply_admin(AdminCommand(AdminVerb.REFEREE, {"action": "set_play", "play": "none"},
                                             issuer="trial"))
        self._reset_field(fresh=True)
        self.referee_calls.clear()
        self.match_events.clear()

    def _start_trial(self, request: TrialStart, seat: str, generation: int,
                     authorize: Callable[[], bool]) -> AdminResult:
        spec = request.spec
        if generation != self.engine.generation:
            return AdminResult(False, "stale_generation")
        if self._trial is not None and self._trial.finished_at is None:
            same = self._trial.spec == spec and self._trial.setup == request.setup
            return AdminResult(same, "already_playing" if same else "trial_in_progress")
        self._reset_trial_match()
        # Each drill owns its clock. A short quick-game preset must not end
        # a drill early or make a keeper attempt a normal half-time.
        drill_duration = (spec.target * (spec.attempt_s + REST_S) + 1) if request.setup else 90.0
        self.engine.config = replace(
            self.engine.config, half_duration_s=max(self.config.duration_s, 90.0, drill_duration),
        )
        self._trial_round += 1
        now = self.scene.sim_time
        self._trial = TrialRun(spec, seat, self._trial_round, authorize, now, now, setup=request.setup)
        self._trial.prepare(self, first=True)
        self._kickoff(issuer="trial")
        self._trial.start_generation = self.engine.generation
        return AdminResult(True, "trial_started")

    def _end_trial(self) -> None:
        self._trial = None
        self.engine.config = replace(self.engine.config, half_duration_s=self.config.duration_s)
        self._reset_trial_match()
        self.runner.apply_admin(AdminCommand(AdminVerb.PAUSE, {"paused": True}, issuer="trial"))

    def _place_trial_attempt(self, poses, ball, *, first: bool) -> None:
        self.scene.reset(poses)
        self.scene.place_ball(ball)
        self._touch.reset()
        self._referee.reset()
        for gateway in self.gateways.values():
            gateway.reset_motion()
        if not first:
            self.runner.apply_admin(AdminCommand(AdminVerb.REFEREE, {"action": "restart"}, issuer="trial"))
            self.runner.apply_admin(AdminCommand(AdminVerb.REFEREE, {"action": "set_phase", "phase": "play"},
                                                 issuer="trial"))

    def _kickoff(self, *, issuer: str = "auto_referee") -> None:
        for params in (
            {"action": "set_phase", "phase": "ready"},
            {"action": "kickoff"},
            {"action": "set_phase", "phase": "play"},
        ):
            self.runner.apply_admin(AdminCommand(AdminVerb.REFEREE, params, issuer=issuer))
        if self.config.room_match or (self.full_match and self.scene.ball_position()[:2] == (0., 0.)):
            self._award_opening()

    def _award_opening(self):
        self.runner.apply_admin(AdminCommand(
            AdminVerb.REFEREE, {"action": "set_play", "play": "kickoff", "team": self.config.opening_team-1},
            issuer="auto_referee",
        ))
        self._restart_release_at = self.scene.sim_time + 10.0

    # -- lifecycle -------------------------------------------------------
    def attach_renderer(self, factory: Callable[[MujocoScene], Any]) -> Any:
        """Attach a renderer built from the scene; it only receives state."""

        self._renderer = factory(self.scene)
        return self._renderer

    def enable_player_3d(self, renderer="filament") -> None:
        if self.config.hardware_only:
            raise RuntimeError("hardware_only does not support a player renderer")
        if self.config.quick_game and renderer != "three":
            raise ValueError("quick game requires the Three.js renderer")
        if renderer == "three":
            from .game import GameRenderer

            if self.asset.family != "t2":
                raise ValueError("Three.js game assets require T2")
            self.game = self.console.game = GameRenderer(self)
            self._player_renderer = self.game
            if self.config.quick_game:
                self.console.enable_local_hub(self.asset)
            self._publish_match()
            return
        from .render import PlayerRenderer

        self._player_renderer = PlayerRenderer(
            self.scene, self.gateways, self.field_length,
            lambda robot_id: self.perception.ground_footprint(
                robot_id, self.field_length / 2, self.field_width / 2
            ),
            self.player_numbers,
        )
        self.console.player_renderer = self._player_renderer

    @property
    def renderer(self):
        return self._renderer

    @property
    def render_url(self) -> str | None:
        """Browser URL of the MuJoCo Studio/Filament 3D view, if attached."""

        if self._renderer is None:
            return None
        try:
            status = self._renderer.status()
        except Exception:  # pragma: no cover - renderer died
            return None
        port = status.get("port") if isinstance(status, dict) else None
        return None if port is None else f"http://127.0.0.1:{int(port)}/"

    def start(self) -> str:
        if self.config.quick_game and self.game is None:
            raise RuntimeError("enable the Three.js renderer before starting a quick game")
        url = self.console.start()
        for seat in self.seats:
            if self.autopilot_kind(seat) != "none":
                self.gateways[seat.seat].claim(self.pilots[seat.seat])
        return url

    def autopilot_kind(self, seat: SeatSetup) -> str:
        return "policy" if seat.team_id in self.config.team_policies else seat.auto

    def external_seat_status(self, seat: str) -> str:
        source = self.external_status.get(seat)
        status = source() if source is not None else "connecting"
        if status not in ("connecting", "ready", "active", "hold", "disconnected"):
            raise ValueError(f"Invalid external status for {seat}: {status!r}")
        return status

    def _pending_hardware(self) -> list[str]:
        return [
            seat for seat in sorted(self.config.external_seats)
            if self.external_seat_status(seat) not in ("ready", "active")
        ]

    def start_hardware_match(self) -> None:
        """Kick off on the match thread after the runner verifies fleet readiness."""
        if not self.config.hardware_only or self._hardware_started:
            raise RuntimeError("no hardware match is waiting for kickoff")
        if any(callbacks.keys() != self.config.external_seats for callbacks in (
                self.external_motion, self.external_sensors, self.external_status)):
            raise RuntimeError("each hardware seat needs motion, sensor and status callbacks")
        pending = self._pending_hardware()
        if pending:
            raise RuntimeError(f"hardware not ready: {', '.join(pending)}")
        self._kickoff()
        self._hardware_started = True
        self._publish_match()

    def start_spectator(self, *, port: int = 0) -> str:
        """Start the read-only global stream (separate port from pilots)."""

        if self.config.hardware_only:
            raise RuntimeError("hardware_only requires the authorized match view")
        if self.spectator is None:
            self.spectator = SpectatorServer(self, port=port)
        return self.spectator.start()

    def tick(self) -> TickReport:
        if self.playtest_clock is not None:
            return self._tick_playtest()
        self.touches.clear()
        if self.official_gc is not None:
            self.official_gc.apply_operator_action()
        if self._trial is not None and not self._trial.owner():
            self._end_trial()
        pending = self.match_view.take()
        if pending is not None:
            action, seat, generation, authorize, completion = pending
            final_score = self.engine.score if self.engine.phase is MatchPhase.FINISHED else None
            is_trial = isinstance(action, TrialStart) or action == "trial_exit"
            if action == "quick_play":
                result = (self._quick_play(generation) if self.config.quick_game and authorize and authorize()
                          else AdminResult(False, "not_authority"))
            elif is_trial:
                if not self.config.quick_game or seat != QUICK_GAME_SEAT or not authorize or not authorize():
                    result = AdminResult(False, "not_authority")
                elif isinstance(action, TrialStart):
                    result = self._start_trial(action, seat, generation, authorize)
                elif self._trial is None:
                    result = AdminResult(True, "already_exited")
                elif generation is None or not self._trial.start_generation <= generation <= self.engine.generation:
                    result = AdminResult(False, "stale_generation")
                else:
                    self._end_trial()
                    result = AdminResult(True, "trial_exited")
            elif generation is not None and generation != self.engine.generation:
                result = AdminResult(False, "stale_generation")
            else:
                result = self._referee_action(action, seat)
            if result.accepted and action != "quick_play" and not is_trial:
                event = {
                    "kind": action, "seat": seat, "source": "human", "sim_time_s": self.scene.sim_time,
                }
                if action == "new_match" and final_score is not None:
                    event["previous_score"] = list(final_score)
                self.match_events.append(event)
        if self._waiting_for_pilot and any(
            self._ready_to_play(seat, gateway.active_pilot)
            for seat, gateway in self.gateways.items()
        ):
            self._kickoff()
            self._waiting_for_pilot = False
        # INITIAL disallows commands but waiting seats still need a heartbeat.
        if self._trial is not None:
            self._trial.before_tick(self)
        self._drive_autopilots()
        report = self.runner.tick()
        if self.official_gc is not None:
            self.official_gc.observe_automatic_calls()
            self.official_gc.tick(self.dt_s)
            report = self.runner.report(report.referee_call)
        if self._trial is not None and self._trial.finished_at is None:
            self._trial.after_tick(self)
            new_phase = (
                "finished" if self._trial.finished_at is not None
                else "set" if self._trial.ready_next is not None and self.engine.phase is MatchPhase.PLAY
                else None
            )
            if new_phase is not None:
                self.runner.apply_admin(AdminCommand(
                    AdminVerb.REFEREE, {"action": "set_phase", "phase": new_phase}, issuer="trial",
                ))
                report = replace(report, phase=self.engine.phase,
                                 can_act={seat.seat: self.engine.can_act(seat.seat) for seat in self.seats})
        if (self.config.quick_game or self.config.room_match) and self.engine.phase is MatchPhase.FINISHED \
                and not self.engine.paused:
            self.runner.apply_admin(AdminCommand(
                AdminVerb.PAUSE, {"paused": True}, issuer="quick_game" if self.config.quick_game else "room_match",
            ))
        if self.engine.paused and self._player_renderer is not None:
            self._player_renderer.publish(self.scene.data)
        if self._renderer is not None:
            self._renderer.publish(self.scene.data)
        self._publish_match()
        if self.game:
            self.game.publish_spectator(
                self.scene.data, self.engine,
                playing=self.engine.phase is MatchPhase.PLAY and not self.engine.paused,
            )
        elif self._player_renderer is not None:
            self._player_renderer.publish_spectator(self.scene.data, self.engine.generation)
        if pending is not None:
            completion.set_result((result, self.match_view.snapshot))
        return report

    def _tick_playtest(self) -> TickReport:
        clock = self.playtest_clock
        assert clock is not None
        if (self._playtest_reload is not None and self.engine.phase is not MatchPhase.FINISHED
                and self._playtest_reload()):
            clock.invalidate_decisions()
        pending = self.match_view.take()
        if pending is not None:
            action, unit, _, _, completion = pending
            result = clock.command(action.removeprefix("playtest_"), unit) if action.startswith(
                "playtest_"
            ) else AdminResult(False, "referee_read_only")
        if clock.mode != "paused":
            self.touches.clear()
        report, advanced = clock.advance()
        if advanced or pending is not None:
            if self._renderer is not None:
                self._renderer.publish(self.scene.data)
            if self._player_renderer is not None:
                self._player_renderer.publish(self.scene.data)
            if self.game:
                self.game.publish_spectator(
                    self.scene.data, self.engine,
                    playing=clock.mode == "running" and self.engine.phase is MatchPhase.PLAY,
                    recorded=clock.recorded,
                )
            elif self._player_renderer is not None:
                self._player_renderer.publish_spectator(self.scene.data, self.engine.generation)
            self._publish_match()
        if pending is not None:
            completion.set_result((result, self.match_view.snapshot))
        return report

    def set_playtest_reload(self, callback: Callable[[], bool]) -> None:
        """Service a strategy reload on the match thread, even while paused."""
        if self.playtest_clock is None:
            raise RuntimeError("strategy reload requires Playtest")
        self._playtest_reload = callback

    def _publish_match(self) -> None:
        state = capture_match(self)
        if self.official_gc is not None:
            state["referee_mode"] = "official_gc"
        if self.playtest_clock is not None:
            state["playtest_clock"] = self.playtest_clock.snapshot()
            state["paused"] = self.playtest_clock.mode == "paused"
        if self.config.quick_game:
            state["quick_game_round"] = self._quick_game_round
            state["trial"] = self._trial.payload(self) if self._trial is not None else None
        if self.game:
            state["game"] = self.game.description
            state["stats"] = self.game.stats()
        self.match_view.snapshot = state, capture_inspection(self, state)

    def _ready_to_play(self, seat, pilot) -> bool:
        if pilot in (None, self.pilots[seat].identity):
            return False
        if self._player_renderer is not None and pilot.pilot_id.startswith("human:web:"):
            return self._player_renderer.ready_pilots.get(seat) == pilot
        return True

    def run_for(self, seconds: float, *, realtime: bool = True) -> int:
        ticks = max(1, int(round(seconds / self.dt_s)))
        for _ in range(ticks):
            started = time.monotonic()
            self.tick()
            if realtime:
                time.sleep(max(0, self.dt_s - (time.monotonic() - started)))
        return ticks

    def stop(self) -> None:
        def finish_recording() -> None:
            self.runner.close()
            if self.config.record is not None and self.match_view.analysis is not None:
                self.match_view.analysis.save(self.config.record)

        try:
            with ExitStack() as cleanup:
                if self._scene_dir is not None:
                    cleanup.callback(self._scene_dir.cleanup)
                if self._player_renderer is not None:
                    cleanup.callback(self._player_renderer.close)
                if self._renderer is not None:
                    cleanup.callback(self._renderer.close)
                cleanup.callback(finish_recording)
                if self.official_gc is not None:
                    cleanup.callback(self.official_gc.close)
                if self.spectator is not None:
                    cleanup.callback(self.spectator.stop)
                self.console.stop()
        finally:
            self.spectator = None
            self._renderer = None
            self._player_renderer = self.console.player_renderer = None
            self.game = self.console.game = None
            self._scene_dir = None

    # -- autopilots ------------------------------------------------------
    def _drive_autopilots(self) -> None:
        for seat in self.seats:
            kind = self.autopilot_kind(seat)
            if kind == "none":
                continue
            gateway = self.gateways[seat.seat]
            pilot = self.pilots[seat.seat]
            if gateway.active_pilot is None:
                gateway.claim(pilot)
            if gateway.active_pilot != pilot.identity:
                continue
            gateway.heartbeat()
            if (
                self._trial is not None or kind == "policy" or not self.engine.can_act(seat.seat)
                or (self.config.official_gc and self.engine.phase is not MatchPhase.PLAY)
            ):
                continue
            receipt = gateway.latest_receipt
            seq = self._autopilot_seq.get(seat.seat, 1000) + 1
            self._autopilot_seq[seat.seat] = seq
            if kind == "walk":
                pilot.push_command(SkillCommand("walk", seq, {"vx": 0.35}))
                continue
            # chase: kick when close, otherwise keep chasing the ball.
            if (
                receipt is not None and receipt.skill in ("chase", "shoot")
                and gateway.active_skill == receipt.skill and not receipt.terminal
            ):
                continue
            observation = gateway.observation
            ball = None if observation is None else observation.ball
            if (
                receipt is not None
                and receipt.reason == "in_kick_range"
                and ball is not None
                and ball.visible
            ):
                heading = math.atan2(ball.position_array[1], ball.position_array[0])
                pilot.push_command(
                    SkillCommand("shoot", seq, {"heading_robot": heading, "speed": 6.0, "duration_s": 0.8})
                )
            else:
                pilot.push_command(SkillCommand("chase", seq, {}))
