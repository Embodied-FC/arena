"""Solo drills over a normal interactive workbench and its physical ball."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field, replace
from typing import Callable, Mapping

from robocup_core.contracts import WorldPose


@dataclass(frozen=True, slots=True)
class TrialSpec:
    id: str
    title: str
    label: str
    objective: str
    metric: str
    target: int
    attempt_s: float


TRIALS = {
    spec.id: spec for spec in (
        TrialSpec("shooting", "射门挑战", "SHOOTING", "五个落点，各有 14 秒。控球后攻入对面球门。",
                  "进球", 5, 14.0),
        TrialSpec("dribbling", "盘带挑战", "DRIBBLING", "45 秒内，把球带着依次通过 3 道门。过门时别离球太远。",
                  "过门", 3, 45.0),
        TrialSpec("goalkeeping", "守门挑战", "GOALKEEPING", "拦住五次来球。碰到球并阻止它入网，才算扑救。",
                  "扑救", 5, 6.0),
    )
}

# x, centre y, and half-width. Only a forward crossing of the active gate counts.
COURSE = ((-1.5, -0.6, 0.95), (0.7, 0.6, 0.95), (2.9, -0.4, 0.95))
SHOT_OFFSETS = ((2.7, 0.0), (3.0, -1.5), (3.0, 1.5), (4.0, -1.9), (4.0, 1.9))
# Lane at the goal, then the feeder's sideways placement.
KEEPER_LANES = ((0.0, 0.0), (-0.56, 0.5), (0.56, -0.5), (-0.87, -0.38), (0.87, 0.38))
FEED_DELAY_S = 1.6
BALL_Z = 0.111
REST_S = 0.8


CUSTOM_SHOT = TrialSpec(
    "custom_shooting", "自定义射门", "CUSTOM", "摆放机器人和球，在同一位置反复练习。",
    "进球", 5, 14.0,
)
MIN_START_SEPARATION_M = 0.4


@dataclass(frozen=True, slots=True)
class ShotSetup:
    robot_x: float
    robot_y: float
    robot_heading_deg: float
    ball_x: float
    ball_y: float
    attempts: int

    @staticmethod
    def limits(pitch: Mapping) -> dict[str, tuple[float, float]]:
        x, y = pitch["length"] / 2 - 0.4, pitch["width"] / 2 - 0.4
        return {
            "robot_x": (-x, x), "robot_y": (-y, y), "robot_heading_deg": (-180, 180),
            "ball_x": (-x, x), "ball_y": (-y, y), "attempts": (1, 20),
        }

    @classmethod
    def parse(cls, payload: object, pitch: Mapping) -> ShotSetup:
        limits = cls.limits(pitch)
        if not isinstance(payload, dict) or payload.keys() != limits.keys():
            raise ValueError("invalid custom shooting setup")
        for name, (low, high) in limits.items():
            value = payload[name]
            types = (int,) if name == "attempts" else (int, float)
            if type(value) not in types or not low <= value <= high:
                raise ValueError("custom shooting value is out of range")
        setup = cls(**payload)
        separation = math.hypot(setup.robot_x - setup.ball_x, setup.robot_y - setup.ball_y)
        if separation + 1e-9 < MIN_START_SEPARATION_M:
            raise ValueError("robot and ball are too close")
        return setup


@dataclass(frozen=True, slots=True)
class TrialStart:
    spec: TrialSpec
    setup: ShotSetup | None = None

    @classmethod
    def parse(cls, payload: dict, pitch: Mapping) -> TrialStart:
        trial_id = payload.get("id")
        if trial_id == CUSTOM_SHOT.id and payload.keys() == {"id", "setup", "generation"}:
            setup = ShotSetup.parse(payload["setup"], pitch)
            return cls(replace(CUSTOM_SHOT, target=setup.attempts), setup)
        if (payload.keys() != {"id", "generation"} or not isinstance(trial_id, str)
                or trial_id not in TRIALS):
            raise ValueError("unknown trial or invalid start request")
        return cls(TRIALS[trial_id])


def trial_catalog(pitch: Mapping) -> list[dict]:
    ball_x = round(pitch["length"] / 2 - SHOT_OFFSETS[0][0], 2)
    custom = {
        **asdict(CUSTOM_SHOT),
        "setup": asdict(ShotSetup(round(ball_x - 0.64, 2), 0, 0, ball_x, 0, CUSTOM_SHOT.target)),
        "limits": ShotSetup.limits(pitch),
        "min_separation_m": MIN_START_SEPARATION_M,
    }
    return [*(asdict(spec) for spec in TRIALS.values()), custom]


def crossed_gate(previous, current, gate, player_pose, *, touched: bool) -> bool:
    """Require a ball crossing at the gate and a player in dribbling distance."""
    x, y, half_width = gate
    if not touched or previous is None or not previous[0] < x <= current[0]:
        return False
    fraction = (x - previous[0]) / (current[0] - previous[0])
    ball_y = previous[1] + fraction * (current[1] - previous[1])
    ball_z = previous[2] + fraction * (current[2] - previous[2])
    return (abs(ball_y - y) <= half_width and ball_z <= 0.35
            and math.hypot(player_pose.x - x, player_pose.y - ball_y) <= 1.25)


@dataclass(slots=True)
class TrialRun:
    spec: TrialSpec
    seat: str
    run: int
    owner: Callable[[], bool]
    started: float
    attempt_started: float
    setup: ShotSetup | None = None
    start_generation: int = 0
    attempt: int = 1
    outcomes: list[str] = field(default_factory=list)
    touched: bool = False
    fired: bool = False
    previous: tuple[float, float, float] | None = None
    ready_next: float | None = None
    finished_at: float | None = None
    finish_reason: str | None = None
    call: object | None = None

    @property
    def score(self) -> int:
        return sum(item in {"goal", "gate", "save"} for item in self.outcomes)

    @property
    def dribbling(self) -> bool:
        return self.spec.id == "dribbling"

    @property
    def goalkeeping(self) -> bool:
        return self.spec.id == "goalkeeping"

    def prepare(self, app, *, first: bool):
        """Move the same robots and ball used by matches to a drill layout."""
        half = app.field_length / 2
        if self.setup is not None:
            pose = WorldPose(self.setup.robot_x, self.setup.robot_y,
                             math.radians(self.setup.robot_heading_deg))
            ball = (self.setup.ball_x, self.setup.ball_y, BALL_Z)
        elif self.dribbling:
            pose = WorldPose(-4.5, -0.6, 0.0)
            ball = (-3.86, -0.6, BALL_Z)
        elif self.goalkeeping:
            pose = WorldPose(-half + 0.85, 0.0, 0.0)
            _, feeder_y = KEEPER_LANES[self.attempt - 1]
            ball = (-half + 5.8, feeder_y, BALL_Z)
        else:
            distance, y = SHOT_OFFSETS[self.attempt - 1]
            ball = (half - distance, y, BALL_Z)
            yaw = math.atan2(-y, distance)
            pose = WorldPose(ball[0] - 0.64 * math.cos(yaw),
                             ball[1] - 0.64 * math.sin(yaw), yaw)
        spare = [seat.seat for seat in app.seats if seat.seat != self.seat]
        # Custom starts bring the player anywhere on the pitch. Put the
        # inactive roster on the apron so it cannot overlap a valid start.
        spare_y = app.field_width / 2 + 0.5 if self.setup else app.field_width / 2 - 0.9
        poses = {
            name: WorldPose(-1.8 + 1.8 * i, spare_y, -math.pi / 2)
            for i, name in enumerate(spare)
        }
        poses[self.seat] = pose
        app._place_trial_attempt(poses, ball, first=first)
        self.attempt_started = app.scene.sim_time
        self.touched = self.fired = False
        self.previous = ball
        self.ready_next = None
        self.call = None

    def contact(self, seat: str):
        if self.ready_next is None and seat == self.seat and (not self.goalkeeping or self.fired):
            self.touched = True

    def before_tick(self, app):
        now = app.scene.sim_time
        if self.finished_at is not None:
            return
        if self.ready_next is not None:
            if now + 1e-8 >= self.ready_next:
                self.attempt += 1
                self.prepare(app, first=False)
            return
        if self.goalkeeping and not self.fired and now - self.attempt_started >= FEED_DELAY_S:
            half = app.field_length / 2
            target_y, feeder_y = KEEPER_LANES[self.attempt - 1]
            # Preset feeder only supplies an initial velocity. Drag, posts,
            # robots and the outcome all remain part of the same simulation.
            app.scene.place_ball(
                (-half + 5.8, feeder_y, BALL_Z),
                velocity=(-4.35, 4.35 * (target_y - feeder_y) / 6.0, 0.0),
            )
            self.fired = True

    def after_tick(self, app):
        if self.finished_at is not None or self.ready_next is not None:
            return
        now = app.scene.sim_time
        ball = app.scene.ball_position()
        call, self.call = self.call, None
        timed_out = now - self.attempt_started + 1e-8 >= self.spec.attempt_s
        if self.dribbling:
            if ball is not None and self.score < self.spec.target and crossed_gate(
                self.previous, ball, COURSE[self.score], app.scene.robot_pose(self.seat),
                touched=self.touched,
            ):
                self.outcomes.append("gate")
            self.previous = ball
            if self.score == self.spec.target:
                self.finish(now, "complete")
            elif call:
                self.finish(now, "out")
            elif timed_out:
                self.finish(now, "time")
            return
        if call is not None:
            if self.goalkeeping:
                outcome = ("conceded" if call.kind == "goal" and call.team == 1
                           else "save" if self.touched else "wide")
            else:
                outcome = "goal" if call.kind == "goal" and call.team == 0 and self.touched else "miss"
            self._resolve(now, outcome)
        elif timed_out:
            if self.goalkeeping:
                # All clean feeds reach the goal well before the deadline.
                # A deflection that has yet to leave danger is not a save.
                velocity = app.scene.ball_velocity()
                safe = ball is not None and velocity is not None and (
                    abs(ball[1]) > app.goal_width / 2
                    or velocity[0] > -0.10
                )
                self._resolve(now, "save" if self.touched and safe else "wide")
            else:
                self._resolve(now, "time")

    def _resolve(self, now: float, outcome: str):
        self.outcomes.append(outcome)
        if len(self.outcomes) == self.spec.target:
            self.finish(now, "complete")
        else:
            self.ready_next = now + REST_S

    def finish(self, now: float, reason: str):
        self.finished_at = now
        self.finish_reason = reason

    def payload(self, app):
        now = app.scene.sim_time if self.finished_at is None else self.finished_at
        elapsed = now - self.attempt_started
        payload = {
            "id": self.spec.id, "run": self.run, "attempt": self.attempt,
            "status": "finished" if self.finished_at is not None else "playing",
            "score": self.score, "target": self.spec.target,
            "elapsed_s": round(max(0.0, now - self.started), 3),
            "remaining_s": round(max(0.0, self.spec.attempt_s - elapsed), 3),
            "outcomes": self.outcomes.copy(), "finish_reason": self.finish_reason,
            "resetting": self.ready_next is not None,
        }
        if self.dribbling:
            payload["gates"] = COURSE
        if self.goalkeeping:
            lane, _ = KEEPER_LANES[self.attempt - 1]
            payload["goal_target"] = (-app.field_length / 2, lane)
            payload["feed_in_s"] = 0 if self.fired else round(max(0, FEED_DELAY_S - elapsed), 3)
        if self.setup is not None:
            payload["setup"] = asdict(self.setup)
        return payload
