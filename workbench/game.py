"""Read-only browser poses. Only the simulation thread ever reads MuJoCo data."""
from collections import deque
import math

import numpy as np

from robocup_core.contracts import PilotKind


def pose_indices(scene) -> tuple[dict[str, np.ndarray], slice]:
    """Browser order: xyz, wxyz, anatomical rig, then the free ball. -1 means fixed."""
    indices = {}
    for seat, plant in scene.plants.items():
        binding = plant.binding
        root = binding.root_qpos_address
        joints = binding.qpos_addresses
        if plant.asset.key == "t2/npmp-v4p1":
            from robots.t2.profile import T2_JOINTS, T2_POLICY_INDICES

            # The rig rotates at the passive pitch/roll joints, not at the cranks.
            joints = tuple(int(scene.model.joint(binding.prefix + name).qposadr[0])
                           if i in T2_POLICY_INDICES else -1 for i, name in enumerate(T2_JOINTS))
        indices[seat] = np.array([*range(root, root + 7), *joints])
    start = int(scene.model.joint("ball_free").qposadr[0])
    return indices, slice(start, start + 7)


def rig_pose(qpos, indices):
    return np.where(indices < 0, 0., qpos[indices])


def camera_lens(camera) -> dict:
    return {"position": camera.position, "rotation": camera.quaternion_wxyz,
            "fov": math.degrees(2 * math.atan(camera.image_size[1] / (2 * camera.intrinsics[1])))}


class GameRenderer:
    def __init__(self, app):
        scene = app.scene
        self._gateways = app.gateways
        self._polygon = app.perception.ground_footprint
        self._half = app.field_length / 2, app.field_width / 2
        self._indices, self._ball = pose_indices(scene)
        self.description = {
            "kind": "three", "field": app.view_dimensions.to_payload(),
            "ball_radius": app._referee.field.ball_radius,
            "teams": app.config.teams, "player_numbers": app.player_numbers,
            "lens": camera_lens(app.asset.profile.camera),
        }
        self.ready_pilots = {}
        self._players = {}
        self.spectator = None
        self._seq = 0
        self.closed = False
        self._window = deque(maxlen=math.ceil(6 / app.dt_s))
        self._reset()

    def _reset(self):
        self._window.clear()
        self.clips = {}
        self.touches = dict.fromkeys(self._indices, 0)
        self.outs = 0
        self._last_touch = None

    def restart(self, fresh):
        if fresh:
            self._reset()
        self._window.clear()
        self._last_touch = None

    def contact(self, touch):
        if touch is None:
            return
        seat, at = touch
        if not self._last_touch or seat != self._last_touch[0] or at - self._last_touch[1] > .12:
            self.touches[seat] += 1
        self._last_touch = touch

    def _frame(self, data, generation, names, ball):
        # Copy before physics advances.
        q = data.qpos
        return {
            "seq": self._seq, "sim_time": round(float(data.time), 5), "generation": generation,
            "poses": {name: rig_pose(q, self._indices[name]).round(6).tolist() for name in names},
            "ball": q[self._ball].round(6).tolist() if ball else None,
        }

    def publish(self, data):
        self._seq += 1
        players = {}
        for seat, gateway in self._gateways.items():
            control = gateway.control_frame
            if control is None or control.source is None or control.source.identity.kind is not PilotKind.HUMAN:
                continue
            obs = control.observation
            names = [seat, *(p.robot_id for p in obs.players if p.visible)]
            frame = self._frame(data, obs.match.generation, names, obs.ball.visible)
            frame["ground_polygon"] = self._polygon(seat, *self._half)
            frame["touches"] = self.touches[seat]
            players[seat] = control.source, frame
        self._players = players

    def player_frame(self, session):
        source, frame = self._players.get(session.seat, (None, None))
        return frame if source is session.pilot else None

    def _watch_frame(self, data, engine):
        frame = self._frame(data, engine.generation, self._indices, True)
        frame.update(clock=round(engine.clock_s, 5), score=list(engine.score))
        frame["half"] = getattr(engine, "half", 1)
        frame["blue_defends"] = getattr(engine, "blue_defends", None)
        frame["can_act"] = {seat: engine.can_act(seat) for seat in self._indices}
        return frame

    def publish_spectator(self, data, engine, *, playing, recorded=None):
        frame = self._watch_frame(data, engine)
        if recorded is not None:
            frame["recorded"] = recorded
        self.spectator = frame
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
        self._last_touch = None

    def stats(self):
        return {"touches": self.touches.copy(), "outs": self.outs,
                "highlights": [{k: v for k, v in c.items() if k != "frames"} for c in self.clips.values()]}

    def close(self):
        self.closed = True
