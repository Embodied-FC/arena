"""Conservative, simulator-side HSL calls. The match's GameController owns sanctions."""

from __future__ import annotations

from dataclasses import dataclass, field
from math import hypot, isfinite

import mujoco
import numpy as np

from robocup_core.contracts.rules import MatchPhase
from robocup_core.contracts.skills import SkillPhase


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


@dataclass(frozen=True, slots=True)
class AutomaticCall:
    seat: str
    reason: str
    sim_time_s: float
    evidence: dict
    review_only: bool = False

    def to_event(self) -> dict:
        return {
            "kind": "automatic_review" if self.review_only else "automatic_penalty",
            "source": "auto_referee",
            "seat": self.seat,
            "reason": self.reason,
            "sim_time_s": self.sim_time_s,
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True, slots=True)
class PlayerEvidence:
    seat: str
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
        self._geom_by_seat: dict[str, np.ndarray] = {}
        self._geom_seat = np.empty(0, dtype=np.int32)
        self._ground_geoms = np.empty(0, dtype=bool)
        self._contact_seats: tuple[str, ...] = ()
        self.reset()

    def reset(self) -> None:
        self._players: dict[str, _Player] = {}
        self._generation: int | None = None
        self._phase: MatchPhase | None = None
        self._last_time: float | None = None
        self._substep_contacts: set[int] = set()

    def observe(self, session, *, enabled: bool = True) -> tuple[AutomaticCall, ...]:
        """Read finished MuJoCo and executor state; exclude hardware proxy seats."""
        engine = session.engine
        dims = session.pitch_dimensions
        active = enabled and not engine.paused and engine.phase in (MatchPhase.SET, MatchPhase.PLAY)
        players = self._physics_players(session) if active else ()
        self._substep_contacts.clear()
        return self.update(
            now=session.scene.sim_time, phase=engine.phase, generation=engine.generation,
            clock_s=engine.clock_s, penalties=set(engine.penalties),
            players=players,
            ball=session.scene.ball_position() if active else None,
            free_kick_radius_m=(dims or session.view_dimensions).circle_radius,
            enabled=enabled, paused=engine.paused,
        )

    def _prepare_geometry(self, scene) -> None:
        model = scene.model
        if model is not self._model:
            plants = scene.plants
            roots = model.body_rootid[model.geom_bodyid]
            solid = (model.geom_contype != 0) | (model.geom_conaffinity != 0)
            self._contact_seats = tuple(plants)
            self._geom_by_seat = {
                seat: np.flatnonzero((roots == plant.binding.root_body_id) & solid)
                for seat, plant in plants.items()
            }
            self._geom_seat = np.full(model.ngeom, -1, dtype=np.int32)
            for index, seat in enumerate(self._contact_seats):
                self._geom_seat[self._geom_by_seat[seat]] = index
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
        seat_a, seat_b = self._geom_seat[a], self._geom_seat[b]
        clash = (seat_a >= 0) & (seat_b >= 0) & (seat_a != seat_b)
        self._substep_contacts.update(seat_a[clash].tolist())
        self._substep_contacts.update(seat_b[clash].tolist())
        if not include_ground:
            return set()
        return set(seat_a[(seat_a >= 0) & self._ground_geoms[b]].tolist()) | set(
            seat_b[(seat_b >= 0) & self._ground_geoms[a]].tolist()
        )

    def _physics_players(self, session) -> tuple[PlayerEvidence, ...]:
        scene = session.scene
        self._prepare_geometry(scene)
        model, data = scene.model, scene.data
        ground = self._contact_evidence(data, include_ground=True)
        blocked = session.config.external_seats

        painted = np.array((session.field_length, session.field_width)) * 0.5
        dims = session.pitch_dimensions
        carpet_strip = dims.border_strip_width if dims is not None else None
        ball = scene.ball_position()
        evidence = []
        for index, seat in enumerate(self._contact_seats):
            geoms = self._geom_by_seat[seat]
            if seat in blocked or not geoms.size:
                continue
            plant = scene.plant(seat)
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
            position = tuple(float(x) for x in data.xpos[root])
            frame = session.gateways[seat].control_frame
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
            evidence.append(PlayerEvidence(
                seat=seat, reset_count=plant.reset_count, position=position,
                upright_cos=float(data.xmat[root, 8]),
                height_fraction=position[2] / plant.profile.reset_base_height,
                painted_clearance_m=clearance,
                carpet_clearance_m=None if carpet_strip is None else clearance - carpet_strip,
                inside_painted=inset > self.config.boundary_margin_m,
                inside_carpet=carpet_strip is not None and inset + carpet_strip > self.config.boundary_margin_m,
                on_ground=index in ground, robot_contact=index in self._substep_contacts,
                recovery_known=executing is not None and executing.skill in _KNOWN_RECOVERY_SKILLS,
                get_up=get_up, failed_get_up=failed,
                ball_hull_distance_m=None if ball is None else max(0., float(np.min(
                    np.linalg.norm(xy - np.array(ball[:2]), axis=1) - radius[:, 0]
                ))),
            ))
        return tuple(evidence)

    def update(
        self, *, now: float, phase: MatchPhase, generation: int, clock_s: float,
        penalties: set[str], players: tuple[PlayerEvidence, ...],
        ball: tuple[float, float, float] | None, free_kick_radius_m: float,
        enabled: bool = True, paused: bool = False,
    ) -> tuple[AutomaticCall, ...]:
        """Evaluate one time-stamped set of trusted simulation evidence."""
        if not isfinite(now):
            self.reset()
            return ()
        previous = self._last_time
        discontinuity = (
            previous is None or now < previous or now - previous > self.config.max_gap_s
            or generation != self._generation or phase is not self._phase
        )
        if discontinuity:
            for state in self._players.values():
                state.clear_evidence()
                if previous is not None and now < previous:
                    state.reentry_remaining_s = 0.0
        self._last_time, self._generation, self._phase = now, generation, phase
        active = enabled and not paused and phase in (MatchPhase.SET, MatchPhase.PLAY)
        if not active:
            for state in self._players.values():
                state.clear_evidence()
        for seat in penalties:
            state = self._players.setdefault(seat, _Player(-1))
            state.penalized = True
            state.clear_evidence()
        released = {
            seat for seat, state in self._players.items()
            if seat not in penalties and state.penalized
        }
        for seat in released:
            state = self._players[seat]
            state.penalized = False
            state.reentry_remaining_s = self.config.reentry_s
        if not active or (not discontinuity and now == previous):
            return ()

        calls = []
        for player in players:
            if player.seat in penalties:
                continue
            state = self._players.setdefault(player.seat, _Player(player.reset_count))
            if player.reset_count != state.reset_count:
                state.reset_count = player.reset_count
                state.clear_evidence()
            if state.reentry_remaining_s > 0.:
                if phase is MatchPhase.PLAY and player.seat not in released and not discontinuity:
                    assert previous is not None
                    state.reentry_remaining_s = max(0., state.reentry_remaining_s - (now - previous))
                if state.reentry_remaining_s > 1e-9:
                    continue
            if player.robot_contact:
                state.last_contact = now
            disturbed = now - state.last_contact <= self.config.collision_lookback_s
            call = self._outside_call(player, state.outside, now, phase, disturbed)
            if call is None and phase is MatchPhase.PLAY:
                call = self._fall_call(player, state, now, disturbed)
            if call is None:
                continue
            reason, evidence, review = call
            evidence.update(
                phase=phase.value,
                match_clock_s=round(clock_s, 3),
                robot_position_m=[round(x, 3) for x in player.position],
            )
            if phase is MatchPhase.PLAY:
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
            calls.append(AutomaticCall(player.seat, reason, now, evidence, bool(review)))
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

    def _fall_call(
        self, player: PlayerEvidence, state: _Player, now: float, disturbed: bool,
    ) -> tuple[str, dict, str] | None:
        config = self.config
        down = (
            player.upright_cos < config.fall_upright_cos
            and player.height_fraction < config.fall_height_fraction and player.on_ground
        )
        upright = (
            player.upright_cos >= config.recovered_upright_cos
            and player.height_fraction >= config.recovered_height_fraction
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
        fall.disturbed |= disturbed
        fall.attempted |= player.get_up
        fall.unverified |= not player.recovery_known
        if player.failed_get_up is not None:
            fall.failures.add(player.failed_get_up)
        if fall.emitted or not down or (player.get_up and player.failed_get_up is None):
            return None
        attempt_limit = config.disturbed_failed_attempts if fall.disturbed else config.failed_attempts
        duration = now - fall.since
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
