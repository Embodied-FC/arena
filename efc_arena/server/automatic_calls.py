"""Conservative, simulator-side HSL calls. The match's GameController owns sanctions."""

from __future__ import annotations

from dataclasses import dataclass, field
from math import ceil, hypot, isfinite
from threading import Lock

import mujoco
import numpy as np

from efc_arena.core.arena.engine import AdminResult
from efc_arena.core.contracts import WorldPose
from efc_arena.core.contracts.rules import AdminCommand, AdminVerb, MatchPhase
from efc_arena.core.contracts.skills import SkillPhase


_KNOWN_RECOVERY_SKILLS = frozenset({"hold", "get_up", "walk", "dribble", "pass", "kick", "shoot"})


@dataclass(frozen=True, slots=True)
class AutomaticCallConfig:
    # Defaults from HSL 2026 v1.1.1, Law 12 (Incapable Robot).
    get_up_start_s: float = 20.0
    failed_attempts: int = 3
    disturbed_failed_attempts: int = 4
    # Arena evidence tolerances and continuity/exemption windows.
    boundary_margin_m: float = 0.05
    outside_s: float = 0.75
    fall_upright_cos: float = 0.55
    fall_height_fraction: float = 0.72
    recovered_upright_cos: float = 0.85
    recovered_height_fraction: float = 0.80
    recovered_s: float = 0.30
    collision_lookback_s: float = 0.75
    reentry_s: float = 5.0
    max_gap_s: float = 0.25
    external_get_up_grace_s: float = 8.0
    external_get_up_retry_s: float = 2.5


@dataclass(frozen=True, slots=True)
class AutomaticCall:
    robot_id: str
    reason: str
    sim_time_s: float
    evidence: dict
    review_only: bool = False

    def to_event(self) -> dict:
        return {
            "kind": "automatic_review" if self.review_only else "automatic_penalty",
            "source": "auto_referee",
            "robot_id": self.robot_id,
            "reason": self.reason,
            "sim_time_s": self.sim_time_s,
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True, slots=True)
class PlayerEvidence:
    robot_id: str
    reset_count: int
    position: tuple[float, float, float]
    upright_cos: float
    height_fraction: float
    painted_clearance_m: float
    carpet_clearance_m: float | None
    inside_painted: bool
    inside_carpet: bool
    on_ground: bool
    robot_contact: bool
    # No executor frame (or raw/unclassified recovery) cannot prove idleness.
    recovery_known: bool
    get_up: bool
    failed_get_up: tuple[str, int, float] | None = None
    ball_hull_distance_m: float | None = None
    external_recovery: bool = False


@dataclass(slots=True)
class _Outside:
    since: float | None = None
    seen_inside: bool = False
    disturbed: bool = False
    emitted: bool = False


@dataclass(slots=True)
class _Fall:
    since: float
    disturbed: bool
    attempted: bool = False
    unverified: bool = False
    failures: set[tuple[str, int, float]] = field(default_factory=set)
    recovered_since: float | None = None
    emitted: bool = False
    last_progress_s: float | None = None


@dataclass(slots=True)
class _Player:
    reset_count: int
    penalized: bool = False
    reentry_remaining_s: float = 0.0
    last_contact: float = float("-inf")
    outside: _Outside = field(default_factory=_Outside)
    fall: _Fall | None = None

    def clear_evidence(self) -> None:
        self.last_contact = float("-inf")
        self.outside = _Outside()
        self.fall = None


class AutomaticCalls:
    """Observe each completed physics frame; never change a match or a robot."""

    def __init__(self, config: AutomaticCallConfig | None = None):
        self.config = config or AutomaticCallConfig()
        self._model = None
        self._geom_by_robot: dict[str, np.ndarray] = {}
        self._geom_robot = np.empty(0, dtype=np.int32)
        self._ground_geoms = np.empty(0, dtype=bool)
        self._contact_robot_ids: tuple[str, ...] = ()
        self.reset()

    def reset(self) -> None:
        self._players: dict[str, _Player] = {}
        self.down_robots: dict[str, int] = {}
        self._generation: int | None = None
        self._phase: MatchPhase | None = None
        self._last_time: float | None = None
        self._substep_contacts: set[int] = set()

    def retry_fall_call(self, robot_id: str) -> None:
        """Let the next frame re-evaluate an incident if the referee rejected it."""
        state = self._players.get(robot_id)
        if state is not None and state.fall is not None:
            state.fall.emitted = False

    def observe(
        self, session, *, enabled: bool = True, local_recovery: bool = False,
        requests: dict[str, int] | None = None,
    ) -> tuple[AutomaticCall, ...]:
        """Read finished MuJoCo and executor state."""
        engine = session.engine
        dims = session.pitch_dimensions
        active = enabled and not engine.paused and engine.phase in (MatchPhase.SET, MatchPhase.PLAY)
        players = self._physics_players(session, local_recovery=local_recovery) if active else ()
        self._substep_contacts.clear()
        return self.update(
            now=session.scene.sim_time, phase=engine.phase, generation=engine.generation,
            clock_s=engine.clock_s, penalties=set(engine.penalties),
            players=players,
            ball=session.scene.ball_position() if active else None,
            free_kick_radius_m=(dims or session.view_dimensions).circle_radius,
            enabled=enabled, paused=engine.paused, local_recovery=local_recovery, requests=requests,
        )

    def _prepare_geometry(self, scene) -> None:
        model = scene.model
        if model is not self._model:
            plants = scene.plants
            roots = model.body_rootid[model.geom_bodyid]
            solid = (model.geom_contype != 0) | (model.geom_conaffinity != 0)
            self._contact_robot_ids = tuple(plants)
            self._geom_by_robot = {
                robot_id: np.flatnonzero((roots == plant.binding.root_body_id) & solid)
                for robot_id, plant in plants.items()
            }
            self._geom_robot = np.full(model.ngeom, -1, dtype=np.int32)
            for index, robot_id in enumerate(self._contact_robot_ids):
                self._geom_robot[self._geom_by_robot[robot_id]] = index
            self._ground_geoms = (
                (model.geom_bodyid == 0) & (model.geom_type == mujoco.mjtGeom.mjGEOM_PLANE)
            )
            self._substep_contacts.clear()
            self._model = model

    def note_robot_contacts(self, scene) -> None:
        """Latch even short solved collisions between control frame samples."""
        self._prepare_geometry(scene)
        self._contact_evidence(scene.data, include_ground=False)

    def _contact_evidence(self, data, *, include_ground: bool) -> set[int]:
        contacts = data.contact
        pairs = contacts.geom
        # Margins generate records before geoms touch; flex IDs are not geoms.
        solved = (contacts.dist <= 0.) & (contacts.efc_address >= 0) & (pairs >= 0).all(axis=1)
        a, b = pairs[solved].T
        robot_a, robot_b = self._geom_robot[a], self._geom_robot[b]
        clash = (robot_a >= 0) & (robot_b >= 0) & (robot_a != robot_b)
        self._substep_contacts.update(robot_a[clash].tolist())
        self._substep_contacts.update(robot_b[clash].tolist())
        if not include_ground:
            return set()
        return set(robot_a[(robot_a >= 0) & self._ground_geoms[b]].tolist()) | set(
            robot_b[(robot_b >= 0) & self._ground_geoms[a]].tolist()
        )

    def _physics_players(self, session, *, local_recovery: bool = False) -> tuple[PlayerEvidence, ...]:
        scene = session.scene
        self._prepare_geometry(scene)
        model, data = scene.model, scene.data
        ground = self._contact_evidence(data, include_ground=True)
        painted = np.array((session.field_length, session.field_width)) * 0.5
        dims = session.pitch_dimensions
        carpet_strip = dims.border_strip_width if dims is not None else None
        ball = None if local_recovery else scene.ball_position()
        evidence = []
        for index, robot_id in enumerate(self._contact_robot_ids):
            geoms = self._geom_by_robot[robot_id]
            if not geoms.size:
                continue
            plant = scene.plant(robot_id)
            clearance, inset = 0., 0.
            if not local_recovery:
                xy = data.geom_xpos[geoms, :2]
                radius = model.geom_rbound[geoms, None]
                low, high = xy - radius, xy + radius
                # Each bounding sphere covers its collision geometry. A positive
                # result proves a common boundary half-plane excludes the robot.
                edges = np.maximum(np.min(low, axis=0), -np.max(high, axis=0)) - painted
                clearance = float(np.max(edges))
                extent = np.maximum(np.max(high, axis=0), -np.min(low, axis=0)) - painted
                inset = -float(np.max(extent))
            root = plant.binding.root_body_id
            if local_recovery:
                # The root qpos is integrated; derived geometry and solved
                # contacts lag one physics substep. Avoid a second solve at
                # every Docker match frame merely to test this pose.
                address = plant.binding.root_qpos_address
                x, y, z, _, qx, qy, _ = map(float, data.qpos[address:address + 7])
                position = (x, y, z)
                upright_cos = 1. - 2. * (qx * qx + qy * qy)
            else:
                position = tuple(float(x) for x in data.xpos[root])
                upright_cos = float(data.xmat[root, 8])
            if local_recovery:
                inset = float(np.min(painted - np.abs(position[:2])))
            gateway = session.gateways.get(robot_id)
            frame = gateway.control_frame if gateway is not None else None
            if frame is not None and (
                frame.observation.match.generation != session.engine.generation
                or not 0. <= scene.sim_time - frame.observation.sim_time <= self.config.max_gap_s
            ):
                frame = None
            executing = frame.executing if frame is not None else None
            step = frame.step_receipt if frame is not None else None
            get_up = executing is not None and executing.skill == "get_up"
            failed = (
                (executing.issuer, executing.seq, executing.issued_sim_time)
                if get_up and step is not None and step.skill == "get_up"
                and step.seq == executing.seq and step.phase is SkillPhase.FAILED else None
            )
            external_recovery = robot_id in session.config.external_robots
            recovery_known = executing is not None and executing.skill in _KNOWN_RECOVERY_SKILLS
            if external_recovery:
                # Motor targets alone cannot identify a recovery attempt.
                provider = session.external_get_up.get(robot_id)
                get_up = recovery_known = provider is not None and provider()
                failed = None  # external teams own their failure count and removal request
            evidence.append(PlayerEvidence(
                robot_id=robot_id, reset_count=plant.reset_count, position=position,
                upright_cos=upright_cos,
                height_fraction=position[2] / plant.profile.reset_base_height,
                painted_clearance_m=clearance,
                carpet_clearance_m=None if carpet_strip is None else clearance - carpet_strip,
                inside_painted=inset > self.config.boundary_margin_m,
                inside_carpet=carpet_strip is not None and inset + carpet_strip > self.config.boundary_margin_m,
                on_ground=index in ground, robot_contact=index in self._substep_contacts,
                recovery_known=recovery_known,
                get_up=get_up, failed_get_up=failed,
                ball_hull_distance_m=None if ball is None else max(0., float(np.min(
                    np.linalg.norm(xy - np.array(ball[:2]), axis=1) - radius[:, 0]
                ))),
                external_recovery=external_recovery,
            ))
        return tuple(evidence)

    def update(
        self, *, now: float, phase: MatchPhase, generation: int, clock_s: float,
        penalties: set[str], players: tuple[PlayerEvidence, ...],
        ball: tuple[float, float, float] | None, free_kick_radius_m: float,
        enabled: bool = True, paused: bool = False, local_recovery: bool = False,
        requests: dict[str, int] | None = None,
    ) -> tuple[AutomaticCall, ...]:
        """Evaluate one time-stamped set of trusted simulation evidence."""
        if not isfinite(now):
            self.reset()
            return ()
        previous = self._last_time
        discontinuity = (
            previous is None or now < previous or now - previous > self.config.max_gap_s
            or (generation != self._generation and not local_recovery) or phase is not self._phase
        )
        if discontinuity:
            for state in self._players.values():
                state.clear_evidence()
                if previous is not None and now < previous:
                    state.reentry_remaining_s = 0.0
        self._last_time, self._generation, self._phase = now, generation, phase
        active = enabled and not paused and phase in (MatchPhase.SET, MatchPhase.PLAY)
        if not active:
            self.down_robots = {}
            for state in self._players.values():
                state.clear_evidence()
        for robot_id in penalties:
            state = self._players.setdefault(robot_id, _Player(-1))
            state.penalized = True
            state.clear_evidence()
        released = {
            robot_id for robot_id, state in self._players.items()
            if robot_id not in penalties and state.penalized
        }
        for robot_id in released:
            state = self._players[robot_id]
            state.penalized = False
            state.reentry_remaining_s = self.config.reentry_s
        if not active or (not discontinuity and now == previous):
            return ()

        calls = []
        down_robots = {}
        for player in players:
            if player.robot_id in penalties:
                continue
            state = self._players.setdefault(player.robot_id, _Player(player.reset_count))
            if player.reset_count != state.reset_count:
                state.reset_count = player.reset_count
                state.clear_evidence()
            if state.reentry_remaining_s > 0.:
                if phase is MatchPhase.PLAY and player.robot_id not in released and not discontinuity:
                    assert previous is not None
                    state.reentry_remaining_s = max(0., state.reentry_remaining_s - (now - previous))
                if state.reentry_remaining_s > 1e-9:
                    continue
            if player.robot_contact:
                state.last_contact = now
            disturbed = now - state.last_contact <= self.config.collision_lookback_s
            down = self._is_down(player)
            eligible = not local_recovery or player.inside_painted
            if local_recovery and phase is MatchPhase.PLAY and down and eligible:
                down_robots[player.robot_id] = player.reset_count
            requested = requests is not None and requests.get(player.robot_id) == player.reset_count
            call = None if local_recovery else self._outside_call(player, state.outside, now, phase, disturbed)
            if call is None and phase is MatchPhase.PLAY and eligible:
                call = self._fall_call(
                    player, state, now, disturbed, down=down,
                    local_recovery=local_recovery, requested=requested,
                )
            if call is None:
                continue
            reason, evidence, review = call
            evidence.update(
                phase=phase.value,
                match_clock_s=round(clock_s, 3),
                robot_position_m=[round(x, 3) for x in player.position],
            )
            if phase is MatchPhase.PLAY and not local_recovery:
                # The manual call also has to award the other team a free kick
                # when appropriate. This detector never sends an incomplete call.
                if ball is None or not all(isfinite(x) for x in (*ball, *player.position)):
                    review = review or "ball_position_unknown"
                else:
                    distance = hypot(player.position[0] - ball[0], player.position[1] - ball[1])
                    evidence.update(
                        ball_distance_m=round(distance, 3), free_kick_radius_m=free_kick_radius_m,
                    )
                    if player.ball_hull_distance_m is not None:
                        evidence["ball_hull_distance_m"] = round(player.ball_hull_distance_m, 3)
                        distance = min(distance, player.ball_hull_distance_m)
                    if distance <= free_kick_radius_m + self.config.boundary_margin_m:
                        review = review or "near_ball_restart_required"
            if review:
                evidence["review_reason"] = review
            calls.append(AutomaticCall(player.robot_id, reason, now, evidence, bool(review)))
        self.down_robots = down_robots
        return tuple(calls)

    def _outside_call(
        self, player: PlayerEvidence, state: _Outside, now: float,
        phase: MatchPhase, disturbed: bool,
    ) -> tuple[str, dict, str] | None:
        config = self.config
        is_set = phase is MatchPhase.SET
        clearance = player.painted_clearance_m if is_set else player.carpet_clearance_m
        if clearance is None or not isfinite(clearance):
            return None
        inside = player.inside_painted if is_set else player.inside_carpet
        if inside:
            state.seen_inside = True
            state.since, state.disturbed, state.emitted = None, False, False
            return None
        if clearance <= config.boundary_margin_m:
            state.since = None
            return None
        if state.since is None:
            state.since = now
        state.disturbed |= disturbed
        if state.emitted or not player.on_ground or now - state.since + 1e-9 < config.outside_s:
            return None
        state.emitted = True
        review = (
            "robot_contact" if state.disturbed else
            "outside_at_start" if not is_set and not state.seen_inside else ""
        )
        return ("illegal_positioning" if is_set else "leaving_the_field"), {
            "duration_s": round(now - state.since, 3),
            "threshold_s": config.outside_s,
            "boundary": "field_of_play" if is_set else "carpet",
            "boundary_clearance_m": round(clearance, 3),
        }, review

    def _is_down(self, player: PlayerEvidence) -> bool:
        config = self.config
        return (
            player.upright_cos < config.fall_upright_cos
            and player.height_fraction < config.fall_height_fraction and player.on_ground
        )

    def _fall_call(
        self, player: PlayerEvidence, state: _Player, now: float, disturbed: bool,
        *, down: bool, local_recovery: bool = False, requested: bool = False,
    ) -> tuple[str, dict, str] | None:
        config = self.config
        upright = (
            player.upright_cos >= config.recovered_upright_cos
            and player.height_fraction >= config.recovered_height_fraction
            and (not local_recovery or not player.get_up)
        )
        if state.fall is None:
            if down:
                state.fall = _Fall(now, disturbed)
            else:
                return None
        fall = state.fall
        if upright:
            if fall.recovered_since is None:
                fall.recovered_since = now
            if now - fall.recovered_since + 1e-9 >= config.recovered_s:
                state.fall = None
                return None
        else:
            fall.recovered_since = None
        if not local_recovery or len(fall.failures) < config.failed_attempts:
            fall.disturbed |= disturbed
        fall.attempted |= player.get_up
        if player.external_recovery and player.get_up:
            fall.last_progress_s = now
        fall.unverified |= not player.recovery_known
        if player.failed_get_up is not None:
            fall.failures.add(player.failed_get_up)
        if fall.emitted or not down:
            return None
        attempt_limit = config.disturbed_failed_attempts if fall.disturbed else config.failed_attempts
        duration = now - fall.since
        if local_recovery:
            trigger = None
            threshold = config.get_up_start_s
            if requested:
                trigger = "player_request"
            elif len(fall.failures) >= attempt_limit:
                trigger = "failed_get_up"
            elif duration + 1e-9 >= config.get_up_start_s and not fall.attempted:
                trigger = "unverified_down" if fall.unverified else "no_get_up_attempt"
            elif player.external_recovery and duration + 1e-9 >= config.get_up_start_s:
                last_progress = fall.last_progress_s
                if last_progress is None or now - last_progress + 1e-9 >= config.external_get_up_retry_s:
                    trigger = "get_up_progress_expired"
                elif duration + 1e-9 >= config.get_up_start_s + config.external_get_up_grace_s:
                    # Let a recent attempt retry, within one absolute limit
                    # for the fall even if the team changes attempt IDs.
                    trigger = "get_up_progress_limit"
                    threshold += config.external_get_up_grace_s
            if trigger is None:
                return None
            fall.emitted = True
            return "incapable_robot", {
                "trigger": trigger,
                "duration_s": round(duration, 3),
                "threshold_s": threshold,
                "failed_attempts": len(fall.failures),
                "threshold_attempts": attempt_limit,
                "externally_disturbed": fall.disturbed,
            }, ""

        if player.get_up and player.failed_get_up is None:
            return None
        no_attempt = duration + 1e-9 >= config.get_up_start_s and not fall.attempted
        if not no_attempt and len(fall.failures) < attempt_limit:
            return None
        fall.emitted = True
        review = "recovery_unverified" if fall.unverified else ""
        if no_attempt and fall.disturbed:
            review = "robot_contact"
        return "incapable_robot", {
            "duration_s": round(duration, 3),
            "threshold_s": config.get_up_start_s,
            "upright_cos": round(player.upright_cos, 3),
            "height_fraction": round(player.height_fraction, 3),
            "failed_attempts": len(fall.failures),
            "threshold_attempts": attempt_limit,
            "externally_disturbed": fall.disturbed,
        }, review


@dataclass(slots=True)
class _LocalRemoval:
    placed: bool = False


class LocalRecoveryRemoval:
    """Bench incapable simulated players and rejoin through the local referee."""

    _PENALTY = "incapable_robot"
    _SPAWN_CLEARANCE_M = 0.65
    _BALL_CLEARANCE_M = 1.

    def __init__(self, config: AutomaticCallConfig | None = None) -> None:
        self._detector = AutomaticCalls(config)
        self._removed: dict[str, _LocalRemoval] = {}
        self._returning: set[str] = set()
        self._pending: dict[str, tuple[int, int]] = {}
        self._request_lock = Lock()

    def note_robot_contacts(self, scene) -> None:
        self._detector.note_robot_contacts(scene)

    def request(self, session, robot_id: str) -> bool:
        """Queue one request for the caller's bound robot using the last completed frame."""
        engine = session.engine
        if engine.paused or engine.phase is not MatchPhase.PLAY or robot_id in engine.penalties:
            return False
        with self._request_lock:
            reset_count = self._detector.down_robots.get(robot_id)
            if reset_count is None or robot_id in self._pending:
                return False
            self._pending[robot_id] = (engine.generation, reset_count)
            return True

    def cancel_requests(self) -> None:
        with self._request_lock:
            self._pending.clear()

    def retained_robots(self, session) -> frozenset[str]:
        """Leave penalized and returning bodies out of kickoff placement."""
        return frozenset(
            {robot_id for robot_id in self._removed if session.engine.penalties.get(robot_id) == self._PENALTY}
            | self._outside_returning_robots(session)
        )

    def _outside_returning_robots(self, session) -> set[str]:
        outside = set()
        for robot_id in self._returning:
            plant = session.scene.plant(robot_id)
            addr = plant.binding.root_qpos_address
            x, y = session.scene.data.qpos[addr:addr + 2]
            if abs(y) >= session.field_width * .5 or abs(x) >= session.field_length * .5:
                outside.add(robot_id)
        return outside

    def snapshot(self, session) -> dict[str, dict]:
        engine = session.engine
        robots = {}
        for robot_id, removal in self._removed.items():
            if engine.penalties.get(robot_id) != self._PENALTY:
                continue
            if not removal.placed:
                robots[robot_id] = {"state": "waiting_for_placement"}
            else:
                remaining_s = engine.penalty_seconds(robot_id)
                if remaining_s is None:
                    robots[robot_id] = {"state": "waiting_for_timer"}
                else:
                    robots[robot_id] = {"state": "serving", "remaining_s": max(0, ceil(remaining_s))}
        for robot_id in self._outside_returning_robots(session) - robots.keys():
            robots[robot_id] = {"state": "returning"}
        return robots

    def release_by_operator(self, session, robot_id: str) -> AdminResult | None:
        if robot_id not in self._removed or session.engine.penalties.get(robot_id) != self._PENALTY:
            return None
        if not self._removed[robot_id].placed:
            return AdminResult(False, "removal_placement_pending")
        remaining_s = session.engine.penalty_seconds(robot_id)
        if remaining_s is None or remaining_s > 0.:
            return AdminResult(False, "removal_timer_running")
        return self._release(session, robot_id, issuer="human_referee")

    def observe(self, session) -> tuple[dict, ...]:
        engine = session.engine
        with self._request_lock:
            pending, self._pending = self._pending, {}
        requests = {robot_id: count for robot_id, (gen, count) in pending.items() if gen == engine.generation}
        calls = self._detector.observe(session, local_recovery=True, requests=requests)
        self._returning = self._outside_returning_robots(session)
        for robot_id in tuple(self._removed):
            if engine.penalties.get(robot_id) != self._PENALTY:
                # Manual clearance or replacement takes ownership from us.
                self._removed.pop(robot_id)
                session.scene.release_robot_pose(robot_id)
        if engine.phase is MatchPhase.FINISHED:
            events = []
            for robot_id in tuple(self._removed):
                # The controller makes running or unstarted penalties
                # eligible for release when the half ends.
                if self._release(session, robot_id, issuer="auto_referee").accepted:
                    events.append(self._event(session, robot_id, "automatic_removal_expired"))
            self._returning.clear()
            return tuple(events)
        if engine.paused or engine.phase is not MatchPhase.PLAY:
            return ()
        events = []
        for call in calls:
            robot_id = call.robot_id
            if robot_id in engine.penalties:
                continue
            if not self._referee(session, "penalize", robot_id).accepted:
                self._detector.retry_fall_call(robot_id)
                continue
            self._removed[robot_id] = _LocalRemoval()
            events.append(call.to_event())

        for robot_id, removed in tuple(self._removed.items()):
            if not removed.placed:
                pose = self._bench_pose(session, robot_id)
                if pose is None:
                    continue
                self._move(session, robot_id, pose)
                removed.placed = True
                # The first unpenalize request starts the GC timer. Placement
                # happens first so every second of that timer is spent benched.
                duration_s = engine.penalty_duration_seconds(robot_id)
                self._referee(session, "unpenalize", robot_id)
                events.append(self._event(
                    session, robot_id, "automatic_removal_placed",
                    position_m=[round(pose.x, 3), round(pose.y, 3)],
                    penalty_s=duration_s,
                ))
                continue
            remaining_s = engine.penalty_seconds(robot_id)
            if remaining_s is None:
                self._referee(session, "unpenalize", robot_id)
                continue
            if remaining_s > 0.:
                continue
            duration_s = engine.penalty_duration_seconds(robot_id)
            if not self._release(session, robot_id, issuer="auto_referee").accepted:
                continue
            events.append(self._event(
                session, robot_id, "automatic_reentry", bench_s=duration_s,
            ))
        return tuple(events)

    @classmethod
    def _event(cls, session, robot_id, kind, **evidence) -> dict:
        return {
            "kind": kind, "source": "auto_referee", "robot_id": robot_id,
            "reason": cls._PENALTY, "sim_time_s": session.scene.sim_time, "evidence": evidence,
        }

    def _release(self, session, robot_id: str, *, issuer: str) -> AdminResult:
        result = self._referee(session, "unpenalize", robot_id, issuer=issuer)
        if result.accepted and robot_id in session.engine.penalties:
            return AdminResult(False, "removal_timer_running")
        if result.accepted:
            session.scene.release_robot_pose(robot_id)
            del self._removed[robot_id]
            self._returning.add(robot_id)
        return result

    @staticmethod
    def _referee(session, action: str, robot_id: str, *, issuer: str = "auto_referee") -> AdminResult:
        params: dict[str, str | bool] = {"action": action, "robot_id": robot_id, "code": LocalRecoveryRemoval._PENALTY}
        if action == "unpenalize":
            params["force"] = False
        return session.runner.apply_admin(AdminCommand(
            AdminVerb.REFEREE, params, issuer=issuer,
        ))

    @staticmethod
    def _move(session, robot_id: str, pose: WorldPose) -> None:
        session.scene.plant(robot_id).referee_reset(pose)
        session.scene.hold_robot_pose(robot_id)
        gateway = session.gateways.get(robot_id)
        if gateway is not None:
            gateway.reset_motion()

    def _pose_clearance(self, session, robot_id: str):
        scene = session.scene
        data = scene.forwarded_sensor_data()
        geoms = np.concatenate(tuple(
            ids for other, ids in self._detector._geom_by_robot.items() if other != robot_id
        )) if len(self._detector._geom_by_robot) > 1 else np.empty(0, dtype=int)
        centers, radii = data.geom_xpos[geoms, :2], scene.model.geom_rbound[geoms]
        ball = data.xpos[scene.ball_body_id, :2] if scene.ball_body_id is not None else None
        if (
            ball is None or not np.isfinite(ball).all()
            or not np.isfinite(centers).all() or not np.isfinite(radii).all()
        ):
            return None

        def clear(x, y):
            distances = np.linalg.norm(centers - [x, y], axis=1) - radii
            return bool(np.all(distances >= self._SPAWN_CLEARANCE_M)) and (
                hypot(ball[0] - x, ball[1] - y) >= self._BALL_CLEARANCE_M
            )
        return clear

    def _bench_pose(self, session, robot_id: str) -> WorldPose | None:
        side = 1 if session.engine.team_index(robot_id) == 0 else -1
        own_end = -side if session.engine.blue_defends == "left" else side
        half_length, half_width = session.field_length * .5, session.field_width * .5
        mark = half_length - session.view_dimensions.penalty_dist
        margin = self._SPAWN_CLEARANCE_M
        clear = self._pose_clearance(session, robot_id)
        if clear is None or half_length <= margin:
            return None
        y = side * (half_width + margin)
        candidates = np.linspace(margin, half_length, 1 + max(1, int((half_length - margin) / .25)))
        for distance in sorted({*candidates, max(margin, mark)}, key=lambda pos: (abs(pos - mark), pos)):
            x = own_end * float(distance)
            if clear(x, y):
                return WorldPose(x, y, -side * np.pi / 2)
        return None
