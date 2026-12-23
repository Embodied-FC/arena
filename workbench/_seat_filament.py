"""Read-only Studio streams sharing a static match model, never a live state buffer."""
from __future__ import annotations

import copy
import json
import math
from pathlib import Path
import socket
import struct
import zlib

import mujoco

MATCH_VIEW = None


class SeatFilament:
    def __init__(self, model, robots, ball_root, *, roles=("player", "spectator"), distance=25.0):
        from mujoco.studio import ux
        from mujoco.studio.web import state_payload, web_server

        self.serializer = state_payload.serialize_state_payload
        self.model = copy.copy(model)
        try:
            ball_geom = self.model.geom("ball_geom").id
            self.model.geom_matid[ball_geom] = self.model.material("football").id
            self.model.geom_rgba[ball_geom] = (1, 1, 1, 1)
        except KeyError:
            pass
        # Studio enters spectator tumble mode asynchronously. Depending on the
        # first packet it can initialize from the MJB OR adopt the packet camera.
        # Give both paths the identical free camera, on the render copy only.
        self.model.stat.center[:] = (0, 0, 0)
        self.model.stat.extent = distance / 1.5
        g = self.model.vis.global_
        g.azimuth, g.elevation, g.fovy, g.orthographic, g.cameraid = 90, -62, 45, 0, -1
        self.seq = 0
        self.roots = {p.name: p.base_qpos_adr for p in robots}
        self.joints = {p.name: p.joint_qpos_addresses for p in robots}
        self.seats = {p.name: dict(name=p.name, team_id=p.team_id, team_color=p.team_color,
                                   player_id=p.player_id) for p in robots}
        self.ball = slice(ball_root, ball_root + 7)
        # No neutral/first frame should briefly show unseen bodies, even before
        # the first observation arrives. The model contains only static assets.
        for root in [*self.roots.values(), ball_root]:
            self.model.qpos0[root:root+7] = (0, 0, -100, 1, 0, 0, 0)
        self.hidden = self.model.qpos0.copy()
        self.camera = mujoco.MjvCamera()
        mujoco.mjv_defaultFreeCamera(self.model, self.camera)
        self.options, self.perturb = mujoco.MjvOption(), mujoco.MjvPerturb()
        self.flags = list(mujoco.MjvScene(model, maxgeom=1).flags)
        self.input = state_payload.ViewerInputState(camera_index=ux.TUMBLE_CAMERA_IDX, camera_generation=1)
        model_bytes = state_payload.serialize_model_bundle(self.model)
        self.crc = zlib.crc32(model_bytes)
        self.servers = {}
        try:
            for role in roles:
                sock = socket.socket()
                try:
                    sock.bind(("127.0.0.1", 0))
                    sock.listen()
                    server = web_server.WebServer(sock, mjb_data=model_bytes)
                    if not server.static_files_dir or not (Path(server.static_files_dir) / "web_client.wasm").is_file():
                        raise RuntimeError("MuJoCo Studio browser assets are missing")
                    server.update_state(self.encode(self.hidden, (), False, [], 0.0))
                    server.start()
                    self.servers[role] = server
                except BaseException:
                    sock.close()
                    raise
        except BaseException:
            self.close()
            raise

    def encode(self, positions, names, show_ball, ground_polygon, sim_time, generation=None):
        # Only geometry is sent. Velocities, warm starts, controls, sensor data,
        # and contacts can reveal bodies outside the human camera.
        native = self.serializer(self.crc, int(mujoco.mjtState.mjSTATE_QPOS),
                                 positions.tobytes(), self.camera, self.perturb, self.options,
                                 self.model, self.flags, [], self.input)
        robots = {}
        for name in names:
            root = self.roots[name]
            x, y, z, qw, qx, qy, qz = positions[root:root+7]
            yaw = math.atan2(2*(qw*qz + qx*qy), 1 - 2*(qy*qy + qz*qz))
            robots[name] = {**self.seats[name], "x": x, "y": y, "z": z, "yaw": yaw}
        ball = dict(zip(("x", "y", "z"), positions[self.ball][:3])) if show_ball else None
        hud = json.dumps(dict(seq=self.seq, sim_time=sim_time, generation=generation, robots=robots, ball=ball,
                              ground_polygon=ground_polygon), separators=(",", ":"), allow_nan=False).encode()
        # Studio 4.1 MJWS v1: 12-byte header, then (tag, byte count, payload)
        # blocks. Native readers skip unknown tags. No side channel or time match.
        magic, version, nblocks = struct.unpack_from("<4sHH", native)
        if (magic, version) != (b"MJWS", 1):
            raise ValueError("Unsupported Studio state protocol")
        return b"".join((native[:6], struct.pack("<H", nblocks + 1), native[8:],
                         struct.pack("<4sI", b"HUD1", len(hud)), hud))

    def player_positions(self, qpos, human_view):
        names = [r["name"] for r in (human_view["self"], *human_view["players"])]
        return self.filtered_positions(qpos, names, human_view["ball"] is not None)

    def filtered_positions(self, qpos, names, show_ball):
        filtered = self.hidden.copy()
        for name in names:
            root = self.roots[name]
            filtered[root:root+7] = qpos[root:root+7]
            joints = self.joints[name]
            filtered[joints] = qpos[joints]
        if show_ball:
            filtered[self.ball] = qpos[self.ball]
        return filtered

    def publish_view(self, role, qpos, names, show_ball, sim_time, *, generation, ground_polygon=()):
        positions = self.filtered_positions(qpos, names, show_ball)
        self.servers[role].update_state(
            self.encode(positions, names, show_ball, ground_polygon, sim_time, generation)
        )

    def publish_spectator(self, data, *, generation):
        self.servers[MATCH_VIEW].update_state(
            self.encode(data.qpos, self.seats, True, (), data.time, generation)
        )

    def publish(self, data, human_view, *, ball_hidden=False):
        self.seq += 1
        names = [r["name"] for r in (human_view["self"], *human_view["players"])]
        limited = self.player_positions(data.qpos, human_view)
        if ball_hidden:
            limited[self.ball] = self.hidden[self.ball]
        self.servers["player"].update_state(self.encode(limited, names, not ball_hidden and human_view["ball"] is not None,
                                                       human_view["camera"]["ground_polygon"], data.time))
        global_pose = data.qpos
        if ball_hidden:
            global_pose = global_pose.copy()
            global_pose[self.ball] = self.hidden[self.ball]
        self.servers["spectator"].update_state(self.encode(global_pose, self.seats, not ball_hidden, [], data.time))

    def ports(self):
        return {role: server.http_sock.getsockname()[1] for role, server in self.servers.items()}

    def close(self):
        for server in self.servers.values():
            server.stop()
        self.servers.clear()
