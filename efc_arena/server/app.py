"""Composition root for an Arena match and its local views."""

from __future__ import annotations

import math
import time
import xml.etree.ElementTree as ET
from collections import deque
from contextlib import AbstractContextManager, ExitStack, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType
from typing import Callable, Mapping

from efc_arena.core.arena import (
    AdminResult,
    ArenaConfig,
    AutoReferee,
    FieldSpec,
    MatchEngine,
    MatchRecorder,
    MatchRunner,
    RefereeCall,
    RobotSpec,
    TickReport,
)
from efc_arena.core.backends.mujoco import (
    CameraPerception,
    MujocoScene,
    TouchTracker,
)
from efc_arena.core.backends.mujoco.scene import MATCH_PHYSICS_OPTIONS
from efc_arena.core.contracts import (
    AdminCommand,
    AdminVerb,
    MatchPhase,
    SessionMode,
    WorldPose,
)
from efc_arena.core.field import (
    FieldDimensions,
    build_pitch_only_xml,
    demo_field_dimensions,
    field_for_mode,
    pitch_modes,
)
from efc_arena.core.robot.appearance import tinted_robot_xml
from efc_arena.core.robot.assets.registry import RobotAsset
from efc_arena.integrations.official_gc import DEFAULT_GC_BINARY, OfficialGameControllerBridge, OfficialMatchMirror

from .analysis import MatchAnalysis, observation_facts
from .analysis_assets import AnalysisPlugin
from .automatic_calls import LocalRecoveryRemoval
from .console import MatchConsole
from .game import BallTouchHistory, GameRenderer
from .match_view import MatchView
from .debug_clock import DebugClock
from .ready_positions import ReadyPositionsRejected, validate_formation_clearance
from .restart_law import RestartEvidence
from .spectator import capture_inspection, capture_match
from .telemetry import DebugTelemetry

# Static restart slots for a 22-robot physical match.
OPENING_FIFA = ((-49, 0), (-27, 19), (-31, 6), (-31, -6), (-27, -19),
              (-19, 0), (-11, 8), (-11, -8), (-10, 0), (-5, 20), (-5, -20))
OPENING_FIVE = ((-10.1, 0), (-1.8, 0), (-3.2, -2.9), (-6.2, 2.6), (-6.2, -2.6))


def kickoff_pose(slot: int, team: int, owner: int, *, five: bool = False, lineup_size: int = 5) -> WorldPose:
    if five:
        if lineup_size == 1:
            slot = 2
        x, y = (-2.6, 0) if slot == 2 and team != owner else OPENING_FIVE[slot - 1]
    else:
        x, y = (-1.8, 0) if slot == 9 and team == owner else OPENING_FIFA[slot - 1]
    return WorldPose(x, y, 0.0) if team == 1 else WorldPose(-x, -y, math.pi)


@dataclass(frozen=True, slots=True)
class RobotSetup:
    """One robot's match identity and initial pose."""

    robot_id: str
    team_id: int
    pose: WorldPose
    player_id: int = field(default=1, kw_only=True)

    def __post_init__(self) -> None:
        if not isinstance(self.robot_id, str) or not self.robot_id.strip():
            raise ValueError("robot ID must be a nonempty string")
        if type(self.team_id) is not int or self.team_id not in (1, 2):
            raise ValueError("robot team must be 1 or 2")
        if type(self.player_id) is not int or not 1 <= self.player_id <= 20:
            raise ValueError("player ID must be an integer from 1 to 20")


def roster_kickoff_poses(robots: tuple[RobotSetup, ...], owner: int, *, five: bool) -> dict[str, WorldPose]:
    """Fill the preset formation independently of the GC's jersey numbers."""
    last_slot = len(OPENING_FIVE if five else OPENING_FIFA)
    poses = {}
    for team in (1, 2):
        lineup = {robot.player_id: robot.robot_id for robot in robots if robot.team_id == team}
        open_slots = iter(slot for slot in range(1, last_slot + 1) if slot not in lineup)
        for player, robot_id in sorted(lineup.items()):
            # Preserve the familiar formation for normal jerseys. Sparse
            # jerseys take the vacant positions in ascending number order.
            slot = player if player <= last_slot else next(open_slots)
            poses[robot_id] = kickoff_pose(slot, team, owner, five=five, lineup_size=len(lineup))
    return poses


DEFAULT_ROBOTS: tuple[RobotSetup, ...] = (
    RobotSetup("blue_1", 1, WorldPose(-1.2, 0.0, 0.0)),
    RobotSetup("red_1", 2, WorldPose(1.2, 0.8, math.pi)),
)


def robots_for_match(
    per_team: int,
    *,
    field_length: float = 3.0,
    field_width: float = 2.4,
    pitch: str = "none",
    opening_team: int = 1,
    kickoff_formation: bool = False,
) -> tuple[RobotSetup, ...]:
    """Build a symmetric home/away roster (``per_team`` robots each side)."""

    if per_team <= 0:
        raise ValueError("per_team must be positive")
    if kickoff_formation and (per_team, pitch) != (5, "stadium"):
        raise ValueError("kickoff_formation requires 5 robots per team on the stadium pitch")
    if kickoff_formation or (per_team, pitch) in ((5, "beijing2026"), (11, "fifa")):
        def opening_pose(number: int, team: int) -> WorldPose:
            if kickoff_formation:
                # Mirror the neutral, pre-kickoff lineup on the demo stadium.
                return kickoff_pose(number, team, team, five=True)
            return kickoff_pose(number, team, opening_team, five=per_team == 5)

        return tuple(
            RobotSetup(f"{color}_{n}", team, opening_pose(n, team), player_id=n)
            for color, team in (("blue", 1), ("red", 2)) for n in range(1, per_team + 1)
        )
    half_length = field_length * 0.5
    spread = min(field_width * 0.5 - 0.4, 0.55 * max(1, per_team - 1))
    return tuple(
        RobotSetup(
            f"{side}_{index + 1}", team,
            WorldPose(x, 0.0 if per_team == 1 else -spread + 2.0 * spread * index / (per_team - 1), yaw),
            player_id=index + 1,
        )
        for side, team, x, yaw in (("blue", 1, -half_length + 0.3, 0.0), ("red", 2, half_length - 0.3, math.pi))
        for index in range(per_team)
    )


@dataclass(frozen=True, slots=True)
class MatchConfig:
    field_length: float = 3.0
    field_width: float = 2.4
    goal_width: float = 1.2
    robots: tuple[RobotSetup, ...] = DEFAULT_ROBOTS
    ball_position: tuple[float, float, float] | None = None
    record: Path | None = None
    host: str = "127.0.0.1"
    port: int = 0
    decimation: int | None = None
    dt_s: float = 0.02
    pitch: str = "none"
    duration_s: float = 600.0
    opening_team: int = 1
    five_a_side_formation: bool = field(default=False, kw_only=True)
    external_robots: frozenset[str] | None = None
    record_analysis: bool = False
    analysis_plugin: AnalysisPlugin | None = field(default=None, kw_only=True)
    debug_telemetry: bool = False
    hardware_only: bool = True
    referee_controls: bool = True
    debug_clock: bool = False
    # All matches use the official core. This flag selects manual referee operation.
    official_gc: bool = False
    halves: int | None = field(default=None, kw_only=True)
    gc_team_numbers: tuple[int, int] = (1, 2)
    gc_binary: Path = DEFAULT_GC_BINARY
    gc_command: tuple[str, ...] | None = None
    dimensions: FieldDimensions | None = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if type(self.opening_team) is not int or self.opening_team not in (1, 2):
            raise ValueError("opening_team must be 1 or 2")
        if self.halves is None:
            object.__setattr__(self, "halves", 2 if self.official_gc else 1)
        elif type(self.halves) is not int or self.halves not in (1, 2):
            raise ValueError("halves must be 1 or 2")
        if self.five_a_side_formation and (
            self.pitch not in ("stadium", "beijing2026")
            or any(sum(robot.team_id == team for robot in self.robots) > 5 for team in (1, 2))
        ):
            raise ValueError("Five-a-side formation requires stadium or beijing2026 and up to five robots per side")
        if self.ball_position is None:
            centered = (self.five_a_side_formation or (self.hardware_only and len(self.robots) == 10)
                        or self.pitch not in ("none", "compact", "stadium"))
            object.__setattr__(self, "ball_position", (0. if centered else -.3, 0., .11))
        if not self.robots:
            raise ValueError("match needs at least one robot")
        if self.pitch not in pitch_modes():
            raise ValueError(f"unknown pitch mode {self.pitch!r}")
        object.__setattr__(self, "dimensions", None if self.pitch == "none" else field_for_mode(
            self.pitch, self.field_length, self.field_width, self.goal_width,
        ))
        if len({robot.robot_id for robot in self.robots}) != len(self.robots):
            raise ValueError("duplicate robot IDs in MatchConfig.robots")
        if len({(robot.team_id, robot.player_id) for robot in self.robots}) != len(self.robots):
            raise ValueError("duplicate player IDs on the same team")
        roster = {robot.robot_id for robot in self.robots}
        if self.external_robots is None:
            object.__setattr__(self, "external_robots", frozenset(roster) if self.hardware_only else frozenset())
        if self.external_robots - roster:
            raise ValueError("external motion requires a robot in the roster")
        all_external = self.external_robots == roster
        if self.hardware_only and not all_external:
            raise ValueError("hardware_only requires an entirely external roster")
        if all_external and not self.hardware_only:
            raise ValueError("an entirely external roster requires hardware_only")
        if self.debug_clock:
            if self.host != "127.0.0.1" or not self.hardware_only or self.official_gc:
                raise ValueError("debug clock requires a local, automatic hardware match")
            object.__setattr__(self, "debug_telemetry", True)
            object.__setattr__(self, "referee_controls", False)
        if self.debug_telemetry and (self.host != "127.0.0.1" or self.official_gc):
            raise ValueError("debug telemetry requires a private local match")
        if self.official_gc:
            if self.host != "127.0.0.1":
                raise ValueError("official GameController requires a local match with referee kickoff")
            counts = [sum(s.team_id == team for s in self.robots) for team in (1, 2)]
            if set(self.teams.values()) != {1, 2} or not all(1 <= count <= 20 for count in counts):
                raise ValueError("official GameController requires blue and red rosters of 1–20 players")
            object.__setattr__(self, "referee_controls", False)

    @property
    def field(self) -> Mapping[str, float]:
        if self.dimensions is not None:
            field = self.dimensions
            return {"half_length": field.half_length, "half_width": field.half_width,
                    "goal_width": field.goal_width}
        return {
            "half_length": self.field_length * 0.5,
            "half_width": self.field_width * 0.5,
            "goal_width": self.goal_width,
        }

    @property
    def teams(self) -> Mapping[str, int]:
        return {robot.robot_id: robot.team_id for robot in self.robots}

    def resolved_robots(self) -> tuple[RobotSetup, ...]:
        return tuple(self.robots)


class CompiledMatch:
    """Compile and validate the physical match without starting GC, sockets or viewers."""

    def __init__(
        self, asset: RobotAsset | Mapping[str, RobotAsset], config: MatchConfig | None = None, *,
        configure_robot_spec: Callable | None = None,
        physics_timestep_s: float | None = None,
    ) -> None:
        self.config = config if config is not None else MatchConfig()
        self._validate_roster()
        self.robots: tuple[RobotSetup, ...] = self.config.resolved_robots()
        robot_ids = {robot.robot_id for robot in self.robots}
        # DevelopmentMatch and other single-body callers expose one model.
        self.asset = asset if isinstance(asset, RobotAsset) else None
        if isinstance(asset, RobotAsset):
            assets = dict.fromkeys(robot_ids, asset)
        else:
            if asset.keys() != robot_ids or not all(isinstance(body, RobotAsset) for body in asset.values()):
                raise ValueError("Assign one robot body asset to each seat in the match roster")
            if self.config.dimensions is None:
                raise ValueError("An explicit robot roster requires a shared match pitch")
            assets = dict(asset)
        if not self.config.hardware_only:
            for body in assets.values():
                if body.hardware_only:
                    raise ValueError(f"{body.key} requires a hardware-only match with all robots external")
        self.player_numbers = MappingProxyType({robot.robot_id: robot.player_id for robot in self.robots})
        roster_counts: dict[int, int] = {}
        for robot in self.robots:
            roster_counts[robot.team_id] = roster_counts.get(robot.team_id, 0) + 1
        self.five_a_side = self.config.five_a_side_formation or (
            roster_counts == {1: 5, 2: 5} and (
                self.config.pitch == "beijing2026" or (self.config.hardware_only and self.config.pitch == "stadium")
            )
        )
        self.full_match = self.five_a_side or (self.config.pitch == "fifa" and roster_counts == {1: 11, 2: 11})
        self.pitch_dimensions = self.config.dimensions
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
        self.field_spec = FieldSpec.from_dimensions(self.view_dimensions)
        self._scene_dir = (
            None if self.pitch_dimensions is None else TemporaryDirectory(prefix="touchline-scene-")
        )
        try:
            self.scene = self._build_scene(assets, configure_robot_spec, physics_timestep_s)
            self._validate_default_formations(self.field_spec.ball_radius)
        except BaseException:
            if self._scene_dir is not None:
                self._scene_dir.cleanup()
            raise
        step_s = float(self.scene.model.opt.timestep)
        self.decimation = (
            max(1, round(self.config.dt_s / step_s))
            if self.config.decimation is None else self.config.decimation
        )
        self.dt_s = self.decimation * step_s

    def close_scene(self) -> None:
        if self._scene_dir is not None:
            self._scene_dir.cleanup()
            self._scene_dir = None

    # -- building --------------------------------------------------------
    def _build_scene(
        self, assets: Mapping[str, RobotAsset],
        configure_robot_spec: Callable | None = None, physics_timestep_s: float | None = None,
    ) -> MujocoScene:
        base_xml = None
        robot_models: dict[str, Path] = {}
        if self._scene_dir is not None:
            cache_dir = Path(self._scene_dir.name)
            # Explicit lineups share the field's calibrated contact solver
            # and time step; existing single-body callers keep their model options.
            options = (ET.parse(self.asset.model_path).find("option") if self.asset is not None else
                       ET.Element("option", MATCH_PHYSICS_OPTIONS))
            base_xml = build_pitch_only_xml(
                self.pitch_dimensions, cache_dir, physics_options=options,
            )
            variants = {}
            cache_by_body = {}
            for robot in self.robots:
                body = assets[robot.robot_id]
                if body not in cache_by_body:
                    cache_by_body[body] = cache_dir / f"body-{len(cache_by_body)}"
                variant = (body, robot.team_id)
                if variant not in variants:
                    variants[variant] = tinted_robot_xml(body, robot.team_id, cache_by_body[body])
                robot_models[robot.robot_id] = variants[variant]
        scene = MujocoScene(
            base_xml=base_xml, configure_robot_spec=configure_robot_spec, timestep=physics_timestep_s,
        )
        for robot in self.robots:
            scene.add_robot(
                assets[robot.robot_id],
                robot_id=robot.robot_id,
                team_id=robot.team_id,
                pose=robot.pose,
                model_path=robot_models.get(robot.robot_id),
            )
        scene.add_ball(position=self.config.ball_position)
        return scene.build()

    def _validate_roster(self) -> None:
        if not self.config.hardware_only:
            raise ValueError("MatchHost requires a hardware-only match with all robots external")

    def _validate_default_formations(self, ball_radius: float) -> None:
        # Leave small custom and software matches free to start from arranged scenarios.
        if not (self.config.hardware_only and self.full_match):
            return
        radii = {robot.robot_id: self.scene.plant(robot.robot_id).placement_radius_m for robot in self.robots}

        def check(label: str, poses: Mapping[str, WorldPose], ball_xy: tuple[float, float] = (0.0, 0.0)) -> None:
            try:
                validate_formation_clearance(
                    poses, field=self.view_dimensions, robot_radii=radii, ball_radius=ball_radius, ball_xy=ball_xy,
                )
            except ReadyPositionsRejected as exc:
                raise ValueError(f"Unsafe default kickoff formation ({label}): {exc}") from exc

        initial = {robot.robot_id: robot.pose for robot in self.robots}
        ball_xy = self.scene.ball_position()[:2]
        check("opening", initial, ball_xy)
        if ball_xy != (0.0, 0.0) and (self.config.official_gc or self.config.referee_controls):
            check("reset to opening positions", initial)
        # Check both possible restart owners. Mirroring the pitch in the
        # official second half preserves all of these distances.
        for owner in (1, 2):
            check(f"restart for team {owner}", roster_kickoff_poses(self.robots, owner, five=self.five_a_side))


class MatchHost(CompiledMatch):
    """Run the scene, rules and spectator views for a match."""

    def __init__(
        self, asset: RobotAsset | Mapping[str, RobotAsset], config: MatchConfig | None = None, *,
        configure_robot_spec: Callable | None = None,
        physics_timestep_s: float | None = None,
    ) -> None:
        super().__init__(asset, config, configure_robot_spec=configure_robot_spec,
                         physics_timestep_s=physics_timestep_s)
        self.external_motion: dict[str, Callable[[], None]] = {}
        self.external_sensors: dict[str, Callable[[], None]] = {}
        self.external_sensor_scope: Callable[[], AbstractContextManager[None]] = nullcontext
        self.external_status: dict[str, Callable[[], str]] = {}
        self.external_get_up: dict[str, Callable[[], bool]] = {}
        self.external_telemetry: dict[str, Callable[[], int | None]] = {}
        self.external_observations: dict[str, Callable[[], tuple[int, dict] | None]] = {}
        self.debug_telemetry = (
            DebugTelemetry(self.config.teams, self.config.external_robots, signals=self.config.debug_clock)
            if self.config.debug_telemetry else None
        )
        self.perception = CameraPerception(self.scene)
        specs = tuple(RobotSpec(robot.robot_id, robot.team_id, robot.player_id) for robot in self.robots)
        self.engine = (
            OfficialMatchMirror(specs, self.config.duration_s, halves=self.config.halves) if self.config.official_gc else
            MatchEngine(specs, config=ArenaConfig(
                session_mode=SessionMode.INTERACTIVE, restrict_set_play=True,
                half_duration_s=self.config.duration_s, opening_team=self.config.opening_team,
                gc_binary=self.config.gc_binary, gc_command=self.config.gc_command,
                gc_team_numbers=self.config.gc_team_numbers, halves=self.config.halves,
            ))
        )
        self.gateways, self.pilots = self._bind_robots()
        self.referee_calls: list = []
        self.match_events = deque(maxlen=20)
        self._restart = RestartEvidence(self)
        self._pending_referee_call: RefereeCall | None = None
        self._ruling_id = 0
        self._gc_ruling: int | None = None
        self._gc_source = "automatic"
        self.game = None
        self.official_gc: OfficialGameControllerBridge | None = None
        self._local_recovery = (
            LocalRecoveryRemoval()
            if not self.config.official_gc
            and (self.config.hardware_only or self.full_match) else None
        )
        self.recovery_events: tuple[dict, ...] = ()
        self.runner = self._build_runner(self.field_spec)
        if not self.config.official_gc:
            self.engine.observe_gc_actions(self._record_automatic_gc)
            self._record_automatic_gc("setup", {
                "kickoff_team": self.config.gc_team_numbers[self.config.opening_team - 1],
                "half_seconds": self.config.duration_s, "single_half": self.config.halves == 1,
            }, None)
        self.match_view = MatchView(
            analysis=MatchAnalysis(self) if self.config.record_analysis else None,
            analysis_plugin=self.config.analysis_plugin,
            telemetry=self.debug_telemetry,
        )
        self.console = MatchConsole(
            match_view=self.match_view,
            host=self.config.host,
            port=self.config.port,
            debug_clock=self.config.debug_clock,
            referee_controls=self.config.referee_controls,
        )
        self._hardware_started = False
        if self.config.official_gc:
            assert isinstance(self.engine, OfficialMatchMirror)
            try:
                self.official_gc = OfficialGameControllerBridge(
                    self, self.engine, self.config.gc_binary, gc_command=self.config.gc_command,
                )
                self.console.attach_official_gc(self.official_gc)
            except BaseException:
                self.stop()
                raise
        elif self._starts_paused():
            self.runner.apply_admin(AdminCommand(AdminVerb.PAUSE, {"paused": True}))
        else:
            self._kickoff()
        self.debug_clock = DebugClock(self) if self.config.debug_clock else None
        self._publish_match()

    def _bind_robots(self) -> tuple[dict, dict]:
        return {}, {}

    def hardware_observation(self, robot_id: str) -> dict | None:
        provider = self.external_observations.get(robot_id)
        sample = provider() if provider is not None else None
        if sample is not None:
            generation, message = sample
            if (generation == self.engine.generation
                    and message["sim_time_ns"] <= round(self.scene.sim_time * 1e9)):
                return observation_facts(
                    self.config.teams[robot_id], generation, message, blue_defends=self.engine.blue_defends,
                )
        return None

    def _telemetry_binding(self, robot_id: str, *, recorded: bool = False) -> int | None:
        provider = self.external_telemetry.get(robot_id)
        return provider() if provider else None

    def _build_runner(self, field_spec: FieldSpec) -> MatchRunner:
        recorder = None
        if self.config.record is not None:
            recorder = MatchRecorder(
                self.config.record,
                nq=self.scene.model.nq,
                scene={
                    "robots": {name: plant.asset.key for name, plant in self.scene.plants.items()},
                    "pitch": self.config.pitch, "field": dict(self.config.field),
                    "qpos_layout": self.scene.qpos_layout(),
                    "body_layout": self.scene.body_layout(),
                },
                robots=[
                    {"robot_id": spec.robot_id, "team_id": spec.team_id, "player_id": spec.player_id}
                    for spec in self.engine.robots
                ],
                decimation=self.decimation,
                dt_s=self.dt_s,
            )
        self._touch = TouchTracker(self.scene)
        self._ball_touches = BallTouchHistory(self.config.teams)
        self.touches: list[tuple[str, float]] = []
        self._referee = AutoReferee(
            field_spec,
            team_for_positive_x=0,
            team_of=self.engine.team_index,
        )

        def after_referee() -> None:
            if self._local_recovery is None:
                return
            self.recovery_events = self._local_recovery.observe(self)
            self.match_events.extend(self.recovery_events)
            for event in self.recovery_events:
                self.runner.record_event(event)

        def advance_official_clock(dt_s: float, advanced: bool) -> None:
            assert self.official_gc is not None
            self.official_gc.observe_automatic_calls()
            self.official_gc.tick(dt_s, advanced=advanced)

        return MatchRunner(
            engine=self.engine,
            gateways=self.gateways,
            step_world=self._step_world,
            step_world_until=self._step_world_until,
            decimation=self.decimation,
            dt_s=self.dt_s,
            recorder=recorder,
            capture=lambda: self.scene.data.qpos,
            ball=self.scene.ball_position,
            clock=lambda: self.scene.sim_time,
            after_referee=after_referee if self._local_recovery is not None else None,
            external_robots=self.config.external_robots,
            advance_external_clock=advance_official_clock if self.config.official_gc else None,
            adjudicate_sampled_referee=self._resolve_referee_call,
            clock_after_physics=True,
        )

    def _step_world(self, count: int) -> None:
        self._begin_world_step()
        self._integrate_world(count)

    def _step_world_until(self, elapsed_s: float) -> None:
        self._begin_world_step()
        step_s = float(self.scene.model.opt.timestep)
        count = math.ceil(elapsed_s / step_s - 1e-10)
        self._integrate_world(count, final_step_s=elapsed_s - (count - 1) * step_s)

    def _begin_world_step(self) -> None:
        assigned = self.config.external_robots
        if self.external_motion.keys() != assigned or self.external_sensors.keys() != assigned:
            raise RuntimeError("each external robot needs its hardware motion and sensor callbacks")
        if self.debug_clock is not None:
            self.debug_clock.observe_control()
        for update in self.external_motion.values():
            update()
        # The runner has just sampled all robots, but has not advanced qpos yet.
        if self.match_view.analysis is not None:
            self.match_view.analysis.capture(self)

    def _integrate_world(self, count: int, *, final_step_s: float | None = None) -> None:
        contact_time = self.scene.sim_time
        if self._restart.law.active and self.engine.set_play == "none":
            # Automatic practice has no operator Ball Free command. Once the
            # verified touch is reported this is a no-op; otherwise it timed out.
            if self.official_gc is None:
                self._restart.law.finish_set_play(timed_out=True)

        def record_touch():
            nonlocal contact_time
            touch = self._touch.update()
            if touch is not None:
                self.touches.append(touch)
                if self.engine.phase is MatchPhase.PLAY and self._pending_referee_call is None:
                    # mj_step computes contact and xpos before integrating qpos
                    # and advancing data.time. Pair the solved ball pose with
                    # the corresponding time, not with the integrated state.
                    self._ball_touches.observe(
                        touch[0], half=getattr(self.engine, "half", 1), generation=self.engine.generation,
                        sim_time=contact_time, ball_position=self.scene.ball_contact_position,
                    )
            if self.engine.phase is MatchPhase.PLAY and not self.engine.paused and self._pending_referee_call is None:
                solved = self.scene.ball_contact_position()
                ball = self.scene.ball_position()
                if solved is not None and ball is not None:
                    # A foul at the solved pose precedes a crossing during integration.
                    call = self._restart.observe_contacts(solved, contact_time)
                    if call is None:
                        call = self._referee.update(
                            ball, self.scene.sim_time, last_touch=self._restart.last_touch,
                            previous=(solved, contact_time), phase=self.engine.phase,
                        )
                        self._restart.observe_movement(call.ball if call is not None else ball)
                    self._pending_referee_call = call
            contact_time = self.scene.sim_time
            if self.official_gc is not None:
                self.official_gc.observe_robot_contacts()
            elif self._local_recovery is not None and self.engine.phase is MatchPhase.PLAY:
                self._local_recovery.note_robot_contacts(self.scene)
            if self.debug_clock is not None:
                self.debug_clock.observe_physics(touch)
                # The send worker can deliver a sensor record before the
                # enclosing control tick publishes its spectator snapshot.
                self._publish_telemetry_boundary()
            with self.external_sensor_scope():
                for update in self.external_sensors.values():
                    update()

        timestep = float(self.scene.model.opt.timestep)
        if final_step_s is None or final_step_s >= timestep - 1e-12:
            self.scene.step(count, after_step=record_touch)
        else:
            self.scene.step(count - 1, after_step=record_touch)
            self.scene.model.opt.timestep = final_step_s
            try:
                self.scene.step(1, after_step=record_touch)
            finally:
                self.scene.model.opt.timestep = timestep

    def _robot_recovering(self, robot_id: str) -> bool:
        gateway = self.gateways.get(robot_id)
        if gateway is not None:
            return gateway.active_skill == "get_up"
        provider = self.external_get_up.get(robot_id)
        return provider is not None and provider()

    def _report_restart_touch(self) -> None:
        robot_id, self._restart.pending_touch = self._restart.pending_touch, None
        if robot_id is None or self.engine.set_play_team is None or self.engine.paused:
            return
        if self.official_gc is not None:
            self.official_gc.report_restart_touch(robot_id)
        else:
            self.engine.ball_touched(robot_id)

    def _place_restart(self, position: tuple[float, float, float]) -> None:
        self.scene.place_ball(position)
        self._reset_restart_evidence(position)

    def _reset_restart_evidence(self, position: tuple[float, float, float]) -> None:
        self._touch.reset()
        self._ball_touches.end_contact()
        self._referee.reset()
        self._pending_referee_call = None
        team = self.engine.set_play_team
        kind = "corner_kick" if self.engine.set_play == "corner" else self.engine.set_play
        self._restart.reset(kind if team is not None else None, team + 1 if team is not None else None, position)

    def _record_gc_action(self, op: str, params: dict, reason: str | None, state: dict) -> None:
        self.runner.record_event({
            "kind": "gc_action", "action": op, "source": self._gc_source, "params": params,
            "ruling_id": self._gc_ruling, "accepted": reason is None, "reason": reason,
            "result": {
                **{key: state.get(key) for key in ("phase", "state", "stopped", "set_play", "kicking_team",
                                                  "primary_seconds")},
                "teams": [{key: team[key] for key in ("id", "score", "defends")} for team in state.get("teams", ())],
            },
        })

    def _record_automatic_gc(self, op: str, params: dict, reason: str | None) -> None:
        self._record_gc_action(op, params, reason, self.engine.gc_action_state)

    def _resolve_referee_call(self) -> RefereeCall | None:
        observed, self._pending_referee_call = self._pending_referee_call, None
        if observed is None:
            self._report_restart_touch()
            return None
        call, reason = self._restart.decision(observed)
        self._ruling_id += 1
        self._gc_ruling, self._gc_source = self._ruling_id, "auto_referee"
        self.runner.record_event({
            **observed.to_payload(), "source": "physics",
            "kind": "restart_infringement" if observed.kind == "foul" else "ball_crossing",
            "ruling_id": self._gc_ruling, "half": self.engine.half,
            "restart_evidence": self._restart.law.evidence(),
        })
        try:
            self._report_restart_touch()
            if self.official_gc is not None:
                status = self.official_gc.observe_call(observed, call, reason)
            else:
                if call is None:
                    call = observed.neutral_restart(self.field_spec.ball_radius, reason)
                status = "awarded" if self._apply_automatic_call(call) else "rejected"
            ruling = {
                **(call or observed).to_payload(), "kind": "referee_ruling", "source": self._gc_source,
                "status": status, "decision": None if call is None else call.kind,
                "ruling_id": self._gc_ruling, "cause": reason or None,
            }
            self.runner.record_event(ruling)
            return call if status == "awarded" else None
        finally:
            self._gc_ruling, self._gc_source = None, "automatic"

    def _apply_automatic_call(self, call: RefereeCall) -> bool:
        ends_half = self.runner.ends_half
        accepted = all(self.runner.apply_admin(command, issuer_kind="auto_referee").accepted
                       for command in call.commands())
        if not accepted:
            return False
        if self.game:
            self.game.highlight(self.scene.data, self.engine, call)
        self.referee_calls.append(call)
        self.match_events.append({**call.to_payload(), "source": "auto", "ruling_id": self._gc_ruling})
        if ends_half or self.engine.match_complete:
            return True
        if call.kind == "goal" and (poses := self._goal_formation(call.restart_team)) is not None:
            self._reset_formation(poses)
        position = call.restart_position
        assert position is not None
        self._place_restart(position)
        self._restart.designate_kicker()
        if not self._automatic_phase("play", preserve=True):
            return False
        if call.restart_team is not None and not self.engine.robots_of_index(call.restart_team):
            # There is no taker in a solo drill when the empty team is awarded the restart.
            self.runner.apply_admin(AdminCommand(
                AdminVerb.REFEREE, {"action": "set_play", "play": "none"}, issuer="auto_referee",
            ))
            self._restart.reset(None, None, position)
        return True

    def _referee_action(self, action: str, robot_id: str | None) -> AdminResult:
        if not self.config.referee_controls:
            return AdminResult(False, "referee_read_only")
        if self.config.hardware_only:
            if not self._hardware_started:
                return AdminResult(False, "hardware_start_pending")
            if action in ("start", "resume") and self._pending_hardware():
                return AdminResult(False, "hardware_not_ready")
        phase = self.engine.phase
        if action in ("start", "new_match", "resume") and self._kickoff_pending():
            return AdminResult(False, "robots_not_ready")
        issuer = "human_referee"

        def apply(verb, **params):
            previous, self._gc_source = self._gc_source, "operator"
            try:
                return self.runner.apply_admin(AdminCommand(verb, params, issuer=issuer))
            finally:
                self._gc_source = previous

        if action == "pause" and phase is MatchPhase.PLAY and not self.engine.paused:
            return apply(AdminVerb.PAUSE, paused=True)
        if action == "resume" and phase is MatchPhase.SET:
            self._restart.designate_kicker()
            return apply(AdminVerb.REFEREE, action="set_phase", phase="play", preserve_set_play=True)
        if action == "resume" and phase is MatchPhase.PLAY and self.engine.paused:
            return apply(AdminVerb.PAUSE, paused=False)
        if action == "start" and phase in (MatchPhase.INITIAL, MatchPhase.READY):
            self._kickoff(issuer=issuer)
            return AdminResult(True, "kickoff")
        if action in self.match_view.robot_actions and phase in (MatchPhase.SET, MatchPhase.PLAY):
            if robot_id not in self.player_numbers:
                return AdminResult(False, "unknown_robot")
            if (robot_id in self.engine.penalties) == (action == "penalize"):
                return AdminResult(False, "invalid_match_state")
            if action == "unpenalize" and self._local_recovery is not None:
                released = self._local_recovery.release_by_operator(self, robot_id)
                if released is not None:
                    return released
            return apply(AdminVerb.REFEREE, action=action, robot_id=robot_id, code="manual")
        if action == "new_match" and phase in (MatchPhase.INITIAL, MatchPhase.FINISHED):
            result = apply(AdminVerb.RESET_EPISODE)
            if result.accepted and not self._kickoff_pending():
                apply(AdminVerb.REFEREE, action="set_phase", phase="set")
        elif action == "restart" and phase in (MatchPhase.SET, MatchPhase.PLAY):
            result = apply(AdminVerb.REFEREE, action="restart")
        else:
            return AdminResult(False, "invalid_match_state")

        if result.accepted:
            apply(AdminVerb.PAUSE, paused=True)
            self._reset_field(fresh=action == "new_match")
        return result

    def _reset_field(self, *, fresh: bool) -> None:
        if fresh and self.match_view.analysis is not None:
            self.match_view.analysis.clear()
        if self.game:
            self.game.restart(fresh)
        self._ball_touches.restart(fresh=fresh)
        self._referee.team_for_positive_x = 0 if self.engine.blue_defends == "left" else 1
        owner = self.engine.set_play_team
        self._reset_formation(self._goal_formation(owner), fresh=fresh)
        self._place_restart((0.0, 0.0, self.field_spec.ball_radius))

    def _reset_formation(self, poses: Mapping[str, WorldPose] | None = None, *, fresh: bool = False) -> None:
        keep = (
            self._local_recovery.retained_robots(self)
            if self._local_recovery is not None and not fresh else frozenset()
        )
        self.scene.reset(poses, keep=keep)
        for robot_id, gateway in self.gateways.items():
            if robot_id not in keep:
                gateway.reset_motion()

    def _goal_formation(self, owner: int | None) -> dict[str, WorldPose] | None:
        poses = (
            roster_kickoff_poses(self.robots, owner + 1, five=self.five_a_side)
            if self.full_match and owner is not None else None
        )
        if self.engine.blue_defends == "right":
            poses = poses or {robot.robot_id: robot.pose for robot in self.robots}
            return {
                robot_id: WorldPose(-pose.x, -pose.y, math.remainder(pose.yaw + math.pi, math.tau))
                for robot_id, pose in poses.items()
            }
        return poses

    def _starts_paused(self) -> bool:
        return self.config.hardware_only

    def _kickoff_pending(self) -> bool:
        return False

    def _preserve_kickoff_set_play(self) -> bool:
        return self.scene.ball_position()[:2] == (0.0, 0.0)

    def _automatic_phase(self, phase: str, *, preserve: bool, issuer: str = "auto_referee") -> AdminResult:
        return self.runner.apply_admin(AdminCommand(
            AdminVerb.REFEREE, {"action": "set_phase", "phase": phase, "preserve_set_play": preserve}, issuer=issuer,
        ))

    def _kickoff(self, *, issuer: str = "auto_referee") -> None:
        # Automate the referee's actions, never assign scores or phase locally.
        opening = self._preserve_kickoff_set_play()
        previous, self._gc_source = self._gc_source, "operator" if issuer == "human_referee" else "automatic"
        try:
            for params in (
                {"action": "set_phase", "phase": "ready"},
                {"action": "kickoff"},
                {"action": "set_phase", "phase": "play", "preserve_set_play": opening},
            ):
                result = self.runner.apply_admin(AdminCommand(AdminVerb.REFEREE, params, issuer=issuer))
                if not result.accepted:
                    raise RuntimeError(f"GC rejected kickoff action {params}: {result}")
            position = self.scene.ball_position()
            assert position is not None
            # A replay may start with a rolling ball. Do not teleport it or
            # clear the velocity reconstructed from the preceding frame.
            self._reset_restart_evidence(position)
            self._restart.designate_kicker()
        finally:
            self._gc_source = previous

    def _continue_after_half(self) -> None:
        if self.official_gc is not None or self.engine.phase is not MatchPhase.FINISHED or self.engine.match_complete:
            return
        if self.debug_clock is not None and self.debug_clock.mode == "paused":
            return
        result = self.engine.switch_half()
        if not result:
            raise RuntimeError(f"GC rejected half switch: {result.reason}")
        self._referee.team_for_positive_x = int(self.engine.blue_defends == "right")
        # INITIAL has a GC kickoff owner but no active set play yet.
        number = self.engine.gc_action_state["kicking_team"]
        owner = self.config.gc_team_numbers.index(number)
        self._reset_formation(self._goal_formation(owner))
        self._place_restart((0.0, 0.0, self.field_spec.ball_radius))
        self._kickoff()

    # -- lifecycle -------------------------------------------------------
    def enable_3d(self) -> None:
        """Publish full scene poses to the spectator view."""

        if self.game is not None:
            return
        self.game = self.console.game = GameRenderer(self)
        self._publish_match()

    def start(self) -> str:
        return self.console.start()

    def external_robot_status(self, robot_id: str) -> str:
        source = self.external_status.get(robot_id)
        status = source() if source is not None else "connecting"
        if status not in ("connecting", "ready", "active", "hold", "disconnected"):
            raise ValueError(f"Invalid external status for {robot_id}: {status!r}")
        return status

    def _pending_hardware(self) -> list[str]:
        return [
            robot_id for robot_id in sorted(self.config.external_robots)
            if self.external_robot_status(robot_id) not in ("ready", "active")
        ]

    def start_hardware_match(self) -> None:
        """Kick off on the match thread after the runner verifies robot readiness."""
        pending = self.try_start_hardware_match()
        if pending:
            raise RuntimeError(f"hardware not ready: {', '.join(pending)}")

    def try_start_hardware_match(self) -> list[str]:
        """Commit kickoff or return transiently unavailable robots without advancing physics."""
        if not self.config.hardware_only or self._hardware_started:
            raise RuntimeError("no hardware match is waiting for kickoff")
        if any(callbacks.keys() != self.config.external_robots for callbacks in (
                self.external_motion, self.external_sensors, self.external_status)):
            raise RuntimeError("each hardware robot needs motion, sensor and status callbacks")
        pending = self._pending_hardware()
        if pending:
            return pending
        if self.official_gc is None:
            self._kickoff()
        self._hardware_started = True
        if self.debug_clock is not None:
            self.debug_clock.start()
        self._publish_match()
        return []

    def request_removal(self, robot_id: str) -> bool:
        """Queue an incapacity report for the robot bound by the host transport."""
        return self._local_recovery is not None and self._local_recovery.request(self, robot_id)

    def _before_tick(self) -> None:
        pass

    def _after_tick(self) -> None:
        pass

    def tick(self, *, control_paused: bool = False) -> TickReport:
        clock = self.debug_clock
        previous_phase = self.engine.phase
        self.touches.clear()
        self.recovery_events = ()
        if self.official_gc is not None:
            self.official_gc.apply_operator_action()
        pending = self.match_view.take()
        if pending is not None:
            action, robot_id, generation, completion = pending
            final_score = self.engine.score if self.engine.phase is MatchPhase.FINISHED else None
            if generation is not None and generation != self.engine.generation:
                result = AdminResult(False, "stale_generation")
            elif clock is not None and action.startswith("playtest_"):
                result = clock.command(action.removeprefix("playtest_"), robot_id)
            else:
                result = self._referee_action(action, robot_id)
                if result.accepted:
                    event = {
                        "kind": action, "robot_id": robot_id, "source": "human", "sim_time_s": self.scene.sim_time,
                    }
                    if action == "new_match" and final_score is not None:
                        event["previous_score"] = list(final_score)
                    self.match_events.append(event)
                else:
                    event = {"kind": action, "robot_id": robot_id, "source": "human",
                             "sim_time_s": self.scene.sim_time}
                self.runner.record_event({**event, "accepted": result.accepted, "reason": result.reason})
        if control_paused:
            # The execution clock is frozen, but a referee ruling can still
            # settle the last played interval and close the match.
            self.engine.tick(0.0)
            self.runner.record_state_changes()
            report, changed = self.runner.report(), previous_phase is not self.engine.phase
        else:
            self._continue_after_half()
            self._before_tick()
            if self._local_recovery is not None and (self.engine.paused or self.engine.phase is not MatchPhase.PLAY):
                self._local_recovery.cancel_requests()
            report, changed = (self.runner.tick(), True) if clock is None else clock.advance()
            self._after_tick()
        if (self.match_view.analysis is not None and report.phase is MatchPhase.FINISHED
                and previous_phase is not MatchPhase.FINISHED):
            # There is no following control sample to record the last interval.
            self.match_view.analysis.capture(self)
        if self.game and (changed or pending is not None):
            self.game.publish_spectator(
                self.scene.data, self.engine,
                playing=(not control_paused and self.engine.phase is MatchPhase.PLAY and not self.engine.paused
                         and (clock is None or clock.mode == "running")),
                recorded=clock.recorded if clock is not None else None,
            )
        self._publish_match()
        if pending is not None:
            completion.set_result((result, self.match_view.snapshot))
        return report

    def _clock_paused(self) -> bool:
        clock = self.debug_clock
        return self.engine.paused or (clock is not None and clock.mode == "paused")

    def _publish_telemetry_boundary(self) -> None:
        if self.debug_telemetry is not None:
            self.debug_telemetry.set_boundary(
                self.engine.generation, self.scene.sim_time, self.engine.phase is MatchPhase.PLAY,
                {robot_id: binding for robot_id in self.config.teams
                 if (binding := self._telemetry_binding(robot_id)) is not None},
                paused=self._clock_paused(),
            )

    def _publish_match(self) -> None:
        self._publish_telemetry_boundary()
        if self.config.hardware_only:
            self.match_view.hardware_observations = {
                "generation": self.engine.generation,
                "sim_time": self.scene.sim_time,
                "paused": self._clock_paused(),
                "players": {
                    robot_id: fact for robot_id in self.external_observations
                    if (fact := self.hardware_observation(robot_id)) is not None
                },
            }
        state = capture_match(self)
        state["ball_touches"] = self._ball_touches.recent(self.scene.sim_time, state["half"])
        state["hardware_only"] = self.config.hardware_only
        state["waiting_for_robots"] = (self.config.hardware_only and not self._hardware_started) or self._kickoff_pending()
        state["rules_authority"] = "official_gc"
        state["referee_operation"] = "manual" if self.official_gc is not None else "automatic"
        if self._local_recovery is not None:
            state["removals"] = self._local_recovery.snapshot(self)
        if self.official_gc is not None:
            state["referee_mode"] = "official_gc"
        if self.debug_clock is not None:
            state["playtest_clock"] = self.debug_clock.snapshot()
            state["paused"] = self._clock_paused()
        if self.game:
            state["game"] = self.game.description
            state["stats"] = self.game.stats()
        self.match_view.snapshot = state, capture_inspection(self, state)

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
                cleanup.callback(self.close_scene)
                if self.game is not None:
                    cleanup.callback(self.game.close)
                cleanup.callback(self.engine.close)
                cleanup.callback(finish_recording)
                if self.official_gc is not None:
                    cleanup.callback(self.official_gc.close)
                self.console.stop()
        finally:
            self.game = self.console.game = None
            self._scene_dir = None
