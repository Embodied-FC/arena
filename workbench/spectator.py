"""Read-only whole-match snapshots, separate from seat-local Pilot observations."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from ._observation_payloads import observation_payload, receipt_payload, referee_notices_payload
from .analysis import gait_command
from .team_plugins import read_decision_trace


def capture_match(workbench) -> dict[str, Any]:
    """Read MuJoCo and the arena together on the match thread."""
    scene = workbench.scene
    engine = workbench.engine
    robots = {}
    for seat, plant in scene.plants.items():
        pose = scene.robot_pose(seat)
        robots[seat] = {
            "x": round(pose.x, 4),
            "y": round(pose.y, 4),
            "yaw": round(pose.yaw, 4),
            "upright_cos": round(float(plant.read_proprio().upright_cos), 4),
            "can_act": engine.can_act(seat),
        }
    ball = scene.ball_position()
    return {
        "schema_version": 1,
        "sim_time_s": round(scene.sim_time, 4),
        "phase": engine.phase.value,
        "paused": engine.paused,
        "score": list(engine.score),
        "clock_s": round(engine.clock_s, 3),
        "generation": engine.generation,
        "half": getattr(engine, "half", 1),
        "blue_defends": getattr(engine, "blue_defends", None),
        "set_play": engine.set_play,
        "set_play_team": engine.set_play_team,
        "restrict_set_play": engine.config.restrict_set_play and workbench.official_gc is None,
        "referee_notices": referee_notices_payload(engine.referee_notices),
        "penalties": dict(engine.penalties),
        "ball": None if ball is None else [round(value, 4) for value in ball],
        "robots": robots,
        "field": workbench.view_dimensions.to_payload(),
        "ball_radius": workbench._referee.field.ball_radius,
        "teams": dict(workbench.config.teams),
        "player_numbers": dict(workbench.player_numbers),
        "referee_calls": [call.to_payload() for call in workbench.referee_calls[-5:]],
        "events": list(workbench.match_events),
    }


def capture_inspection(workbench, state: dict[str, Any]) -> dict[str, Any]:
    """Private referee view, kept separate from public and player views."""
    seats = {}
    for setup in workbench.seats:
        gateway = workbench.gateways.get(setup.seat)
        if gateway is None:
            row = seats[setup.seat] = {
                "profile": workbench.asset.profile.key,
                "autopilot": "none",
                "pilot": None,
                "can_act": workbench.engine.can_act(setup.seat),
                "frame": None,
                "control_path": "external_motion",
            }
            if workbench.config.hardware_only or setup.seat in workbench.external_status:
                row["external_status"] = workbench.external_seat_status(setup.seat)
            continue
        frame = gateway.control_frame
        source = None if frame is None else frame.source
        pilot = None if source is None else source.identity
        # A restart may advance the generation after the seats have sampled.
        current = frame is not None and frame.observation.match.generation == state["generation"]
        seats[setup.seat] = {
            "profile": gateway.capabilities.profile_key,
            "autopilot": workbench.autopilot_kind(setup),
            "pilot": None if pilot is None else {
                **pilot.to_payload(),
                "source": "autopilot" if source is workbench.pilots[setup.seat] else "pilot",
            },
            "can_act": workbench.engine.can_act(setup.seat),
            "frame": frame if current else None,
        }
        observation = frame.observation if current else None
        if workbench.config.playtest:
            # Decision stepping samples policy before the next actuator step.
            # Preserve the applied frame above, but read the newly sampled decision.
            observation = gateway.observation
            autopilot = workbench.pilots[setup.seat]
            source = autopilot if gateway.active_pilot == autopilot.identity else None
        if (observation is not None and observation.match.generation == state["generation"]
                and (trace := read_decision_trace(source, observation, include_candidates=False)) is not None):
            seats[setup.seat]["decision"] = {
                "intent": trace.intent, "receiver": trace.receiver, "target": trace.target,
                "ball_source": trace.ball_source,
                "age_s": None if trace.ball_observed_at is None
                else observation.sim_time - trace.ball_observed_at,
            }
            if workbench.config.playtest:
                seats[setup.seat]["decision"].update(
                    generation=trace.generation, sim_time_s=trace.sim_time,
                    sample_time_s=observation.sim_time, estimate=trace.estimate,
                )
    return seats


def _command_payload(command):
    if command is None:
        return None
    try:
        # A rejected network command can contain a non-finite parameter. Do not
        # let that hide the request or break the rest of the referee snapshot.
        params = json.loads(json.dumps(dict(command.params), allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        params = None
    return {"skill": command.skill, "seq": command.seq, "params": params, "issuer": command.issuer}


def _frame_payload(frame):
    if frame is None:
        return None
    return {
        "observation": observation_payload(frame.observation),
        "requested": _command_payload(frame.requested),
        "executing": _command_payload(frame.executing),
        "gait": gait_command(frame),
        "receipt": receipt_payload(frame.receipt),
    }


def inspection_payload(inspection):
    return {seat: {**info, "frame": _frame_payload(info["frame"])} for seat, info in inspection.items()}


class SpectatorServer:
    """Serves ``GET /api/spectator/state`` and ``/api/spectator/health``."""

    def __init__(
        self,
        workbench,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        call_history: int = 5,
    ) -> None:
        self._workbench = workbench
        self._host = host
        self._port = int(port)
        self._call_history = max(0, int(call_history))
        self._http: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        if self._http is None:
            raise RuntimeError("spectator is not running")
        return f"http://{self._host}:{self._http.server_address[1]}/"

    def start(self) -> str:
        if self._http is not None:
            return self.url
        spectator = self

        class Handler(_SpectatorHandler):
            pass

        Handler.spectator = spectator
        self._http = ThreadingHTTPServer((self._host, self._port), Handler)
        self._http.daemon_threads = True
        self._thread = threading.Thread(
            target=self._http.serve_forever, name="spectator", daemon=True
        )
        self._thread.start()
        return self.url

    def stop(self) -> None:
        if self._http is None:
            return
        self._http.shutdown()
        self._http.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        self._http = None
        self._thread = None

    def state(self) -> dict[str, Any]:
        state = self._workbench.match_view.state
        calls = state["referee_calls"]
        return {**state, "referee_calls": calls[-self._call_history:] if self._call_history else []}


class _SpectatorHandler(BaseHTTPRequestHandler):
    spectator: SpectatorServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        return

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        route = urlparse(self.path).path.rstrip("/") or "/"
        if route == "/api/spectator/state":
            self._json(200, self.spectator.state())
            return
        if route == "/api/spectator/health":
            self._json(200, {"ok": True})
            return
        self._json(404, {"error": "not_found"})

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
