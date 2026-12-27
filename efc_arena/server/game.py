"""Browser poses and counted ball touches, captured on the simulation thread."""
from collections import deque
import math

from efc_arena.core.arena.referee import TOUCH_GAP_S

from .rig import browser_rigs, rig_pose


class BallTouchHistory:
    """The existing counted touches, with the ball center at the contact."""

    def __init__(self, robot_ids):
        self.counts = dict.fromkeys(robot_ids, 0)
        self._recent = deque(maxlen=32)
        self._half = None
        self._last = None

    def _set_half(self, half):
        if half != self._half:
            self.restart()
            self._half = half

    def restart(self, *, fresh=False):
        self._recent.clear()
        self._last = None
        if fresh:
            self.counts = dict.fromkeys(self.counts, 0)

    def end_contact(self):
        self._last = None

    def observe(self, robot_id, *, half, generation, sim_time, ball_position):
        self._set_half(half)
        if (not self._last or robot_id != self._last[0] or generation != self._last[2]
                or sim_time - self._last[1] > TOUCH_GAP_S):
            self.counts[robot_id] += 1
            x, y, _ = ball_position()
            self._recent.append({
                "robot_id": robot_id, "generation": generation, "sim_time_s": round(sim_time, 6),
                "position": (round(x, 6), round(y, 6)),
            })
        self._last = robot_id, sim_time, generation

    def recent(self, sim_time, half):
        self._set_half(half)
        cutoff = sim_time - 2.
        while self._recent and self._recent[0]["sim_time_s"] < cutoff:
            self._recent.popleft()
        return list(self._recent)


class GameRenderer:
    def __init__(self, app):
        scene = app.scene
        self.rigs = browser_rigs(scene)
        self._indices, self._ball = self.rigs.indices, self.rigs.ball
        self.description = {
            "kind": "three", "field": app.view_dimensions.to_payload(),
            "ball_radius": app._referee.field.ball_radius,
            "teams": app.config.teams, "player_numbers": dict(app.player_numbers),
            **self.rigs.description,
        }
        self.spectator = None
        self._seq = 0
        self.closed = False
        self._window = deque(maxlen=math.ceil(6 / app.dt_s))
        self._touches = app._ball_touches
        self._reset()

    def _reset(self):
        self._window.clear()
        self.clips = {}
        self.outs = 0

    def restart(self, fresh):
        if fresh:
            self._reset()
        self._window.clear()

    def _watch_frame(self, data, engine):
        # Copy poses on the simulation thread, before physics advances.
        q = data.qpos
        frame = {
            "seq": self._seq, "sim_time": round(float(data.time), 5), "generation": engine.generation,
            "poses": {name: rig_pose(q, indices).round(6).tolist() for name, indices in self._indices.items()},
            "ball": q[self._ball].round(6).tolist(),
        }
        frame.update(clock=round(engine.clock_s, 5), score=list(engine.score))
        frame["half"] = getattr(engine, "half", 1)
        frame["blue_defends"] = getattr(engine, "blue_defends", None)
        frame["can_act"] = {robot_id: engine.can_act(robot_id) for robot_id in self._indices}
        frame["ball_touches"] = self._touches.recent(float(data.time), frame["half"])
        return frame

    def publish_spectator(self, data, engine, *, playing, recorded=None):
        self._seq += 1
        frame = self._watch_frame(data, engine)
        if recorded is not None:
            frame["recorded"] = recorded
        self.spectator = frame
        if self._window and frame["half"] != self._window[-1]["half"]:
            self._window.clear()
        if playing:
            self._window.append(frame)

    def highlight(self, data, engine, call):
        # Called before place_ball so the replay actually reaches the line.
        if call.kind == "out":
            self.outs += 1
        if call.kind == "goal" or (call.kind == "out" and call.restart == "corner"):
            final = self._watch_frame(data, engine)
            key = str(self._seq)
            info = {"id": key, "kind": call.kind, "team": call.team if call.kind == "goal" else call.restart_team,
                    "clock": engine.clock_s, "score": list(engine.score)}
            clips = dict(self.clips)
            clips[key] = {**info, "frames": [*self._window, final]}
            if len(clips) > 8:
                del clips[next(iter(clips))]
            self.clips = clips
        self._window.clear()

    def stats(self):
        return {"touches": self._touches.counts.copy(), "outs": self.outs,
                "highlights": [{k: v for k, v in c.items() if k != "frames"} for c in self.clips.values()]}

    def close(self):
        self.closed = True
