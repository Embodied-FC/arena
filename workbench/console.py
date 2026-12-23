"""Serve the player, spectator and referee surfaces for one workbench."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from secrets import compare_digest, token_urlsafe
from typing import TYPE_CHECKING, Any, Mapping
from urllib.parse import urlparse

from robocup_core.contracts import PilotIdentity, PilotKind

from .hub import HubError, LocalHub
from .match_view import MatchView
from .pitch import PITCH_ASSETS
from .playtest_clock import STEP_UNITS
from .spectator import inspection_payload

if TYPE_CHECKING:
    from robocup_core.robot.gateway import RobotGateway
    from .attract import AttractMatch
    from .official_gc import OfficialGameControllerBridge

UI = Path(__file__).with_name("ui")
MATCH = Path(__file__).with_name("match")
TACTICS = Path(__file__).with_name("tactics")
GC = Path(__file__).with_name("gc")
JS = "text/javascript; charset=utf-8"
HTML = "text/html; charset=utf-8"
ASSETS = {
    "/": (UI / "index.html", "text/html; charset=utf-8"),
    "/app.css": (UI / "app.css", "text/css; charset=utf-8"),
    "/app.js": (UI / "app.js", "text/javascript; charset=utf-8"),
    "/gamepad.js": (UI / "gamepad.js", JS),
    "/obs/gamepad": (UI / "obs-gamepad.html", HTML),
    "/scene.js": (UI / "scene.js", "text/javascript; charset=utf-8"),
    "/radar.js": (UI / "radar.js", JS),
    "/mark.svg": (UI / "mark.svg", "image/svg+xml"),
    "/menu-arena.webp": (UI / "menu-arena.webp", "image/webp"),
    "/score.css": (UI / "score.css", "text/css; charset=utf-8"),
    "/game.css": (UI / "game.css", "text/css; charset=utf-8"),
    **{f"/{name}.js": (UI / f"{name}.js", JS)
       for name in ("arena", "stadium", "tactical-turf", "settings", "presentation", "controls", "timeline",
                    "home", "matchday", "club", "trials", "rooms", "academy")},
    **{f"/{name}.css": (UI / f"{name}.css", "text/css; charset=utf-8")
       for name in ("home", "matchday", "club", "trials", "rooms", "academy")},
    **{
        f"/icons/{name}.svg": (MATCH / "vendor/lucide/icons" / f"{name}.svg", "image/svg+xml")
        for name in ("circle-question-mark", "crosshair", "eye", "flag", "goal", "joystick",
                     "log-out", "maximize", "minimize", "mouse-pointer-2", "move-up", "pause",
                     "play", "rotate-ccw", "square", "x", "zoom-in", "zoom-out",
                     "settings-2", "chart-no-axes-column", "history", "skip-back", "skip-forward",
                     "video", "volume-2", "gamepad-2", "monitor", "gauge")
    },
    "/turf.png": (PITCH_ASSETS / "turf.png", "image/png"),
}
MATCH_ASSETS = {
    **{f"/tactics/{path.relative_to(TACTICS).as_posix()}": (path, JS)
       for directory in (TACTICS, TACTICS / "sources")
       for path in directory.glob("*.js") if path.is_file() and not path.is_symlink()},
    "/watch": (MATCH / "index.html", HTML),
    "/referee": (MATCH / "index.html", HTML),
    "/analysis": (MATCH / "analysis.html", HTML),
    "/analysis.js": (MATCH / "analysis.js", JS),
    "/analysis.css": (MATCH / "analysis.css", "text/css; charset=utf-8"),
    "/analysis-field.js": (MATCH / "analysis-field.js", JS),
    "/analysis-heat.js": (MATCH / "analysis-heat.js", JS),
    "/analysis-3d.js": (MATCH / "analysis-3d.js", JS),
    "/match.css": (MATCH / "match.css", "text/css; charset=utf-8"),
    "/match.js": (MATCH / "match.js", JS),
    "/match-inspector.js": (MATCH / "inspector.js", JS),
    "/match-playtest.js": (MATCH / "playtest.js", JS),
    "/match-replay.js": (MATCH / "replay.js", JS),
    "/match-scene.js": (MATCH / "scene.js", JS),
    "/match-filament.js": (MATCH / "filament.js", JS),
    "/football.png": (PITCH_ASSETS / "football.png", "image/png"),
    "/arena.png": (PITCH_ASSETS / "arena.png", "image/png"),
    **{f"/t2/{name}.png": (PITCH_ASSETS.parent / "t2" / f"{name}.png", "image/png")
       for name in ("head", "head_orm", "torso", "torso_orm")},
    **{f"/t2/{name}.json": (PITCH_ASSETS.parent / "t2" / f"game-{name}.json.gz", "application/json")
       for name in ("full", "lite")},
    **{
        f"/vendor/three/{name}": (MATCH / "vendor" / "three" / "build" / name, JS)
        for name in ("three.module.js", "three.core.js")
    },
}
MATCH_SHARED_ASSETS = frozenset({
    "/mark.svg", "/score.css", "/game.css", "/turf.png",
    "/settings.js", "/presentation.js", "/arena.js", "/stadium.js", "/timeline.js", "/tactical-turf.js",
})
GC_ASSETS = {
    "/gc/": (GC / "index.html", HTML),
    "/gc/gc.css": (GC / "gc.css", "text/css; charset=utf-8"),
    "/gc/gc.js": (GC / "gc.js", JS),
    "/gc/ready.js": (GC / "ready.js", JS),
}


class _ConsoleServer(ThreadingHTTPServer):
    # Concurrent tabs request modules and icons before opening their streams.
    request_queue_size = 32


class PilotWebConsole:
    def __init__(
        self,
        gateways: Mapping[str, RobotGateway],
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        push_hz: float = 20.0,
        session_mode: str = "interactive",
        field: Mapping[str, float | str] | None = None,
        teams: Mapping[str, int] | None = None,
        autopilots: Mapping[str, PilotIdentity] | None = None,
        match_view: MatchView | None = None,
        match_only: bool = False,
        referee_controls: bool = True,
        quick_game_seat: str | None = None,
        quick_game_duration_s: float | None = None,
        playtest: bool = False,
    ) -> None:
        if match_only:
            if gateways or match_view is None:
                raise ValueError("match-only console needs a match view and no Pilot gateways")
        elif not gateways:
            raise ValueError("console needs at least one gateway")
        if quick_game_seat is not None and (
            host != "127.0.0.1" or match_view is None or match_only or
            quick_game_seat not in gateways or quick_game_duration_s is None
        ):
            raise ValueError("quick game requires a local interactive match and player seat")
        if playtest and (host != "127.0.0.1" or match_view is None or match_only or quick_game_seat is not None):
            raise ValueError("Playtest requires a local software match view")
        self.playtest = playtest
        self.match_only = match_only
        self.referee_controls = referee_controls and quick_game_seat is None
        self.quick_game = (None if quick_game_seat is None
                           else {"seat": quick_game_seat, "duration_s": quick_game_duration_s,
                                 "session_id": token_urlsafe(12)})
        self._watch_token = token_urlsafe(32) if match_only else None
        self._gateways = dict(gateways)
        self._host = host
        self._port = int(port)
        self._push_hz = push_hz
        self._session_mode = session_mode
        self._field = dict(field) if field else None
        self._teams = dict(teams) if teams else {}
        self._autopilots = autopilots or {}
        self._manager = self._ws = None
        if not (match_only or playtest):
            from ._player_session import PilotSessionManager
            from ._player_ws import PilotWebSocketServer

            player_gateways = (self._gateways if quick_game_seat is None
                               else {quick_game_seat: self._gateways[quick_game_seat]})
            self._manager = PilotSessionManager(player_gateways, human_only=quick_game_seat is not None)
            self._ws = PilotWebSocketServer(self._manager, host=host, push_hz=push_hz)
        self._http: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.match_view = match_view
        self.watch_url = "/watch" if match_view is not None else None
        self._official_gc: OfficialGameControllerBridge | None = None
        self._hub_asset = None
        self._hub: LocalHub | None = None
        self._room: dict | None = None
        self.attract: AttractMatch | None = None
        self.academy = None
        self.player_renderer = None
        self.game = None
        self.obs_gamepad_changed = threading.Condition()
        self.obs_gamepad = b"null"
        self.obs_gamepad_at = 0.0

    def attach_official_gc(self, bridge: OfficialGameControllerBridge) -> None:
        if (self._http is not None or self._official_gc is not None or self._host != "127.0.0.1"
                or self.match_view is None or self.match_only or self.quick_game is not None or self.playtest):
            raise RuntimeError("configure the official GameController on a local match before startup")
        self._official_gc = bridge
        self.referee_controls = False

    def enable_local_hub(self, asset) -> None:
        if self.quick_game is None or self._http is not None:
            raise RuntimeError("configure the local hub on a quick game before startup")
        self._hub_asset = asset

    def attach_room(self, hub: LocalHub, room: dict) -> None:
        from ._player_session import PilotSessionManager
        from ._player_ws import PilotWebSocketServer

        if (self.quick_game is not None or self._host != "127.0.0.1" or self._http is not None
                or self.match_only or self.playtest):
            raise RuntimeError("configure a local interactive room before startup")
        self._hub, self._room = hub, dict(room)
        self._manager = PilotSessionManager(self._gateways, human_only=True, seat_fallbacks=self._autopilots)
        self._ws = PilotWebSocketServer(self._manager, host=self._host, push_hz=self._push_hz)

    @property
    def ws_url(self) -> str:
        if self._ws is None:
            raise RuntimeError("spectator console has no Pilot WebSocket")
        return self._ws.url

    @property
    def url(self) -> str:
        if self._http is None:
            raise RuntimeError("console is not running")
        return f"http://{self._host}:{self._http.server_address[1]}/"

    def start(self) -> str:
        if self._http is not None:
            return self.url
        console = self

        class Handler(_ConsoleHandler):
            pass

        Handler.console = console
        self._http = _ConsoleServer((self._host, self._port), Handler)
        try:
            if self._hub_asset is not None:
                from .attract import AttractMatch

                self._hub = LocalHub(self._hub_asset, self.quick_game["duration_s"], self.url)
                self.attract = AttractMatch(self._hub_asset)
            if self.quick_game is not None:
                from .academy_bridge import AcademyBridge

                self.academy = AcademyBridge(Path(__file__).resolve().parents[1])
            if self._ws is not None:
                port = self._http.server_port
                origins = None if self.quick_game is None and self._room is None else (
                    f"http://127.0.0.1:{port}", f"http://localhost:{port}",
                )
                self._ws.start(origins=origins)
        except Exception:
            if self.academy is not None:
                self.academy.close()
                self.academy = None
            if self._hub is not None and self._room is None:
                self._hub.close()
                self._hub = None
            if self.attract is not None:
                self.attract.close()
                self.attract = None
            self._http.server_close()
            self._http = None
            raise
        self._thread = threading.Thread(
            target=self._http.serve_forever, name="workbench-console", daemon=True
        )
        self._thread.start()
        return self.url

    def stop(self) -> None:
        http = self._http
        if http is not None:
            http.shutdown()
            with self.obs_gamepad_changed:
                self._http = None
                self.obs_gamepad = b"null"
                self.obs_gamepad_at = 0.0
                self.obs_gamepad_changed.notify_all()
            http.server_close()
            if self._thread is not None:
                self._thread.join(timeout=2.0)
        self._http = None
        self._thread = None
        if self.attract is not None:
            attract, self.attract = self.attract, None
            attract.close()
        if self._ws is not None:
            self._ws.stop()
        if self.academy is not None:
            academy, self.academy = self.academy, None
            academy.close()
        if self._hub is not None and self._room is None:
            hub, self._hub = self._hub, None
            hub.close()

    def config(self) -> dict[str, Any]:
        quick_game = {}
        if self.quick_game is not None:
            from .trials import trial_catalog

            quick_game = {"quick_game": self.quick_game, "trials": trial_catalog(self._field),
                          "local_hub": self._hub is not None}
        match = self.match_view.state if self.match_view is not None else {}
        return {
            "ws_url": self.ws_url if self._ws is not None else None,
            "watch_url": self.watch_url,
            "match_phase": "paused" if match.get("paused") and match.get("phase") == "play" else match.get("phase"),
            "player_numbers": match.get("player_numbers", {}),
            "player_3d": self.game.description if self.game else None if self.player_renderer is None else {
                "distance": self.player_renderer.distance,
            },
            "session_mode": self._session_mode,
            "field": self._field,
            "teams": self._teams,
            **quick_game,
            **({"room": self._room} if self._room is not None else {}),
            "seats": [
                {
                    "seat": seat,
                    "robot_id": gateway.robot_id,
                    "skills": sorted(gateway.capabilities.skills),
                    "active_pilot": None if pilot is None else pilot.pilot_id,
                    "autopilot": pilot is not None and pilot is self._autopilots.get(seat),
                }
                for seat, gateway in self._gateways.items()
                for pilot in (gateway.active_pilot,)
            ],
        }


    @property
    def watch_access_url(self) -> str:
        if self.watch_url is None:
            raise RuntimeError("console has no match view")
        fragment = f"#{self._watch_token}" if self._watch_token else ""
        return f"{self.url}{self.watch_url.lstrip('/')}{fragment}"

    def watch_authorized(self, header: str) -> bool:
        return self._watch_token is None or compare_digest(
            header.encode("utf-8"), f"Bearer {self._watch_token}".encode("ascii"),
        )

    @property
    def referee_url(self) -> str:
        if self.match_view is None:
            raise RuntimeError("console has no match view")
        return f"{self.url}referee#{self.match_view.token}"

    @property
    def official_gc_url(self) -> str:
        if self._official_gc is None:
            raise RuntimeError("official GameController is not enabled")
        return f"{self.url}gc/#{self.match_view.token}"


class _ConsoleHandler(BaseHTTPRequestHandler):
    console: PilotWebConsole
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _match_payload(self, state, inspection=None):
        payload = {
            **state,
            "filament_url": "/render/spectator/" if self.console.player_renderer is not None else None,
            "camera_distance": self.console.player_renderer.distance if self.console.player_renderer else None,
        }
        if self.console.match_only:
            payload["match_only"] = True
        if inspection is not None:
            payload["inspection"] = inspection_payload(inspection)
            payload["referee_controls"] = self.console.referee_controls
            if self.console.match_view.analysis is not None:
                payload["analysis_available"] = True
        return payload

    def do_GET(self) -> None:
        route = urlparse(self.path).path
        if route in ("/watch/", "/referee/", "/analysis/"):
            route = route.rstrip("/")
        match = self.console.match_view
        match_only = self.console.match_only
        if (match_only or self.console.playtest) and route == "/":
            self.send_response(302)
            self.send_header("Location", "/watch")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif match is not None and route == "/api/match/state":
            authorization = self.headers.get("Authorization", "")
            private = match.authorized(authorization)
            if not private and not self.console.watch_authorized(authorization):
                self._json(403, {"error": "not_spectator"})
            else:
                state, inspection = match.snapshot
                self._json(200, self._match_payload(state, inspection if private else None))
        elif route == "/api/playtest/clock":
            self._playtest_clock(write=False)
        elif match is not None and route == "/api/referee/access":
            self._json(200, {"authorized": match.authorized(self.headers.get("Authorization", ""))})
        elif match is not None and route == "/api/referee/analysis":
            if not match.authorized(self.headers.get("Authorization", "")):
                self._json(403, {"error": "not_referee"})
            elif match.analysis is None:
                self._json(404, {"error": "analysis_unavailable"})
            else:
                encodings = self.headers.get("Accept-Encoding", "").lower().split(",")
                compressed = any(item.strip() == "gzip" for item in encodings)
                self._send(200, match.analysis.response(compressed), "application/json", compressed=compressed)
        elif self._official_gc(route) or self._academy(route) or self._hub_api(route):
            return
        elif match is not None and route in MATCH_ASSETS:
            self._send_asset(*MATCH_ASSETS[route])
        elif route in ASSETS and (
            not (match_only or self.console.playtest)
            or route in MATCH_SHARED_ASSETS or route.startswith("/icons/")
        ):
            self._send_asset(*ASSETS[route])
        elif not match_only and self._player_get(route):
            return
        else:
            self._send(404, b'{"error":"not_found"}', "application/json")

    def _send_asset(self, path: Path, content_type: str) -> None:
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            self._send(404, b'{"error":"not_found"}', "application/json")
            return
        self._send(200, data, content_type, compressed=path.suffix == ".gz")

    def _player_get(self, route) -> bool:
        if route == "/api/config":
            self._json(200, self.console.config())
        elif self.console.playtest and route != "/api/game/watch" and not route.startswith(
            ("/api/game/clip/", "/render/spectator/")
        ):
            return False
        elif route == "/api/game/attract" and (attract := self.console.attract) is not None:
            self._stream_attract(attract)
        elif route == "/api/obs/gamepad" and self._obs_local():
            self._stream_obs_gamepad()
        elif self.console.game and route in ("/api/game/player", "/api/game/watch"):
            self._stream_game(route.endswith("player"))
        elif self.console.game and route.startswith("/api/game/clip/"):
            clip = self.console.game.clips.get(route.removeprefix("/api/game/clip/"))
            self._json(200 if clip else 404, clip or {"error": "clip_unavailable"})
        else:
            return route.startswith("/render/") and self._render(route)
        return True

    def _player_session(self, token):
        from ._player_session import SessionError

        try:
            session = self.console._manager.validate(token)
        except SessionError:
            return None
        return session if session.pilot.identity.kind is PilotKind.HUMAN else None

    def _stream_game(self, player):
        game = self.console.game
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        session = self._player_session(token) if player and scheme == "Bearer" else None
        if player and session is None:
            self._json(403, {"error": "not_authority"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.connection.settimeout(2)
        previous = None
        try:
            while not game.closed and self.console._http is self.server:
                if player and self._player_session(token) is not session:
                    return
                frame = game.player_frame(session) if player else game.spectator
                if frame and frame is not previous:
                    self.wfile.write(json.dumps(frame, separators=(",", ":"), allow_nan=False).encode() + b"\n")
                    previous = frame
                time.sleep(1 / 50)
        except (ConnectionError, TimeoutError):
            pass

    def _stream_attract(self, attract: AttractMatch) -> None:
        from .attract import AttractUnavailable

        origin = self.headers.get("Origin")
        if not self._obs_local() or self.headers.get("Sec-Fetch-Site") not in (None, "none", "same-origin") or (
            origin is not None and origin != f"http://{self.headers.get('Host')}"
        ):
            self._json(403, {"error": "same_origin_required"})
            return
        try:
            with attract.subscribe() as frames:
                self.close_connection = True
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.connection.settimeout(2)
                for line in frames:
                    self.wfile.write(line)
        except AttractUnavailable:
            self._json(503, {"error": "attract_unavailable"})
        except (ConnectionError, TimeoutError):
            pass

    def do_POST(self) -> None:
        route = urlparse(self.path).path
        if route == "/api/playtest/clock":
            self._playtest_clock(write=True)
            return
        if self._official_gc(route) or self._academy(route) or self._hub_api(route):
            return
        if self.path == "/api/referee/action" and self.console.match_view is not None:
            self._referee()
            return
        if self.console.match_only or self.console.playtest:
            self._json(404, {"error": "not_found"})
            return
        if self.path == "/api/game/play" and self.console.quick_game is not None:
            self._quick_play()
            return
        if self.path in ("/api/game/trial", "/api/game/trial/exit") and self.console.quick_game is not None:
            self._quick_play("trial_exit" if self.path.endswith("/exit") else "trial_start")
            return
        if self.path == "/api/obs/gamepad" and self._obs_local():
            self._store_obs_gamepad()
            return
        renderer = self.console.game or self.console.player_renderer
        if self.path != "/api/player-ready" or renderer is None:
            self._send(404, b'{"error":"not_found"}', "application/json")
            return
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        session = self._player_session(token) if scheme == "Bearer" else None
        if session is None:
            self._send(403, b'{"error":"not_authority"}', "application/json")
            return
        renderer.ready_pilots[session.seat] = session.pilot.identity
        self._send(200, b'{"ready":true}', "application/json")

    def _obs_local(self) -> bool:
        port = self.server.server_port
        return self.client_address[0] == "127.0.0.1" and self.headers.get("Host") in (
            f"127.0.0.1:{port}", f"localhost:{port}",
        )

    def _official_gc(self, route: str) -> bool:
        write = self.command == "POST"
        if write:
            if route != "/api/gc/action":
                return False
        elif route not in ("/gc", "/api/gc/state") and route not in GC_ASSETS:
            return False

        bridge = self.console._official_gc
        if bridge is None:
            self._json(404, {"error": "not_found"})
            return True
        origin = self.headers.get("Origin")
        if not self._obs_local() or (
            (write or origin is not None) and origin != f"http://{self.headers.get('Host')}"
        ):
            self._json(403, {"error": "same_origin_required"})
            return True
        if route == "/gc":
            self.send_response(302)
            self.send_header("Location", "/gc/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        if route in GC_ASSETS:
            self._send_asset(*GC_ASSETS[route])
            return True
        if not self.console.match_view.authorized(self.headers.get("Authorization", "")):
            self._json(403, {"error": "not_referee"})
            return True

        if write:
            try:
                params = self._read_json(4096)
                action = params.pop("action", None)
                if not isinstance(action, str) or not action or "command" in params:
                    raise ValueError
            except (ValueError, TimeoutError, RecursionError):
                self._json(400, {"error": "invalid_action"})
                return True

        from .official_gc import OfficialGCRejected, OfficialGCUnavailable

        try:
            result = bridge.action(action, **params) if write else bridge.status()
        except OfficialGCRejected as exc:
            self._json(409, {"error": "gc_rejected", "message": str(exc)})
        except OfficialGCUnavailable:
            self._json(503, {"error": "gc_unavailable"})
        else:
            self._json(200, result)
        return True

    def _playtest_clock(self, *, write: bool) -> None:
        match = self.console.match_view
        if not self.console.playtest or match is None:
            self._json(404, {"error": "not_found"})
            return
        if not self._obs_local() or not match.authorized(self.headers.get("Authorization", "")):
            self._json(403, {"error": "not_playtest_authority"})
            return
        if not write:
            self._json(200, match.state["playtest_clock"])
            return
        try:
            payload = self._read_json(1024)
            action = payload.get("action")
            unit = payload.get("unit")
            if action == "step":
                if not isinstance(unit, str) or unit not in STEP_UNITS:
                    raise ValueError
            elif action not in ("pause", "resume") or unit is not None:
                raise ValueError
        except (ValueError, TimeoutError):
            self._json(400, {"error": "invalid_clock_action"})
            return
        applied = match.submit(f"playtest_{action}", unit)
        if applied is None:
            self._json(503, {"error": "no_match_acknowledgment"})
            return
        result, (state, _) = applied
        self._json(200 if result.accepted else 409, {
            **state["playtest_clock"], "reason": result.reason,
        })

    def _academy(self, route: str) -> bool:
        academy = self.console.academy
        return bool(academy is not None and (route == "/api/academy" or route.startswith("/api/academy/"))
                    and academy.handle(self))

    def _read_json(self, max_bytes: int) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if self.headers.get_content_type() != "application/json" or not 0 < length <= max_bytes:
            raise ValueError
        self.connection.settimeout(3.0)
        payload = json.loads(self.rfile.read(length))
        if not isinstance(payload, dict):
            raise ValueError
        return payload

    def _hub_api(self, route: str) -> bool:
        hub = self.console._hub
        if hub is None:
            return False
        category, _, identifier = route.removeprefix("/api/").partition("/")
        if not route.startswith("/api/") or category not in ("rooms", "community"):
            return False
        origin = self.headers.get("Origin")
        same_origin = origin == f"http://{self.headers.get('Host')}"
        if not self._obs_local() or (origin is not None and not same_origin) or (
            self.command == "POST" and not same_origin
        ):
            self._json(403, {"error": "same_origin_required"})
            return True
        try:
            if self.command == "GET":
                if category == "rooms":
                    result = {"room": hub.room(identifier)} if identifier else {"rooms": hub.rooms()}
                else:
                    result = {"item": hub.community.get(identifier)} if identifier else {"items": hub.community.browse()}
                status = 200
            elif self.command == "POST" and route == f"/api/{category}":
                payload = self._read_json(4096)
                result = ({"room": hub.create(payload)} if category == "rooms"
                          else {"item": hub.community.publish(payload, self.console.game)})
                status = 201
            else:
                status, result = 404, {"error": "not_found"}
        except HubError as exc:
            status, result = exc.status, {"error": exc.code}
        except (ValueError, TimeoutError, RecursionError):
            status, result = 400, {"error": "invalid_payload"}
        except (OSError, sqlite3.Error, RuntimeError):
            logging.exception("Arena hub request failed: %s", route)
            status, result = 503, {"error": "hub_unavailable"}
        self._json(status, result)
        return True

    def _quick_play(self, action: str = "quick_play") -> None:
        if not self._obs_local() or self.headers.get("Origin") != f"http://{self.headers.get('Host')}":
            self._json(403, {"error": "same_origin_required"})
            return
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        session = self._player_session(token) if scheme == "Bearer" else None
        if session is None or session.seat != self.console.quick_game["seat"]:
            self._json(403, {"error": "not_authority"})
            return
        try:
            payload = self._read_json(1024)
            generation = payload.get("generation")
            if type(generation) is not int or generation < 0:
                raise ValueError
            if action == "trial_start":
                from .trials import TrialStart

                command = TrialStart.parse(payload, self.console._field)
            elif payload.keys() == {"generation"}:
                command = action
            else:
                raise ValueError
        except (ValueError, TimeoutError, RecursionError):
            self._json(400, {"error": "invalid_action"})
            return
        # Recheck ownership when the simulation thread consumes the request.
        applied = self.console.match_view.submit(
            command, session.seat, generation,
            authorize=lambda: self._player_session(token) is session,
        )
        if applied is None:
            self._json(503, {"error": "no_match_acknowledgment"})
            return
        result, (state, _) = applied
        status = 200 if result.accepted else 403 if result.reason == "not_authority" else 409
        self._json(status, {"reason": result.reason, "state": self._match_payload(state)})

    def _store_obs_gamepad(self) -> None:
        if self.headers.get("Origin") != f"http://{self.headers.get('Host')}":
            self._json(403, {"error": "not_same_origin"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 2048:
                raise ValueError
            self.connection.settimeout(3.0)
            pad = json.loads(self.rfile.read(length))
            if pad is not None:
                axes, buttons = pad["axes"], pad["buttons"]
                if not (isinstance(axes, list) and len(axes) <= 4 and isinstance(buttons, list)
                        and len(buttons) <= 17
                        and all(type(x) in (int, float) and -1 <= x <= 1 for x in axes)
                        and all(type(b["pressed"]) is bool and type(b["value"]) in (int, float)
                                and 0 <= b["value"] <= 1 for b in buttons)):
                    raise ValueError
                pad = {"axes": axes, "buttons": [
                    {"pressed": b["pressed"], "value": b["value"]} for b in buttons
                ]}
        except (KeyError, TypeError, ValueError, TimeoutError):
            self._json(400, {"error": "invalid_gamepad"})
            return
        body = json.dumps(pad, separators=(",", ":")).encode()
        with self.console.obs_gamepad_changed:
            if self.console._http is self.server:
                self.console.obs_gamepad = body
                self.console.obs_gamepad_at = time.monotonic()
                self.console.obs_gamepad_changed.notify_all()
        self._json(200, {"ok": True})

    def _stream_obs_gamepad(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        self.connection.settimeout(3.0)
        console = self.console
        previous = None
        keepalive_at = time.monotonic() + 2
        try:
            while True:
                with console.obs_gamepad_changed:
                    if console._http is not self.server:
                        return
                    now = time.monotonic()
                    expires = console.obs_gamepad_at + 1.5
                    current = console.obs_gamepad if now < expires else b"null"
                    if current == previous and now < keepalive_at:
                        deadline = min(keepalive_at, expires) if current != b"null" else keepalive_at
                        console.obs_gamepad_changed.wait(deadline - now)
                        continue
                data = b": keepalive" if current == previous else b"data: " + current
                self.wfile.write(data + b"\n\n")
                previous = current
                keepalive_at = now + 2
        except (ConnectionError, TimeoutError):
            pass

    def _referee(self) -> None:
        match = self.console.match_view
        if not match.authorized(self.headers.get("Authorization", "")):
            self._json(403, {"error": "not_referee"})
            return
        if not self.console.referee_controls:
            self._json(403, {"error": "referee_read_only"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 1024:
                raise ValueError
            self.connection.settimeout(3.0)
            payload = json.loads(self.rfile.read(length))
            action = payload.get("action") if isinstance(payload, dict) else None
            if not isinstance(action, str) or action not in match.actions:
                raise ValueError
            seat = payload.get("seat")
            if action in match.seat_actions:
                if not isinstance(seat, str) or not seat:
                    raise ValueError
            elif seat is not None:
                raise ValueError
            generation = payload.get("generation")
            if generation is not None and (type(generation) is not int or generation < 0):
                raise ValueError
        except (ValueError, TimeoutError):
            self._json(400, {"error": "invalid_action"})
            return
        applied = match.submit(action, seat, generation)
        if applied is None:
            self._json(503, {"error": "no_match_acknowledgment"})
            return
        result, (state, inspection) = applied
        self._json(200 if result.accepted else 409, {
            "reason": result.reason, "state": self._match_payload(state, inspection),
        })

    def _render(self, route: str) -> bool:
        renderer = self.console.player_renderer
        if renderer is None:
            return False
        from .render import handle_seat_filament_get

        if self.console.match_view is not None and route.startswith("/render/spectator/"):
            return handle_seat_filament_get(self, renderer.spectator_port, "spectator")
        prefix = "/render/player/"
        if not route.startswith(prefix):
            return False
        token, sep, _ = route[len(prefix):].partition("/")
        if not sep:
            return False
        def authorized():
            return self._player_session(token)

        session = authorized()
        if session is None:
            self._send(403, b'{"error":"not_authority"}', "application/json")
            return True
        return handle_seat_filament_get(
            self, renderer.ports[session.seat], "player", mount=f"{prefix}{token}/",
            allowed=authorized,
        )

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        self._send(status, json.dumps(payload, allow_nan=False).encode("utf-8"), "application/json")

    def _send(self, status: int, body: bytes, content_type: str, *, compressed=False) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        if compressed:
            self.send_header("Content-Encoding", "gzip")
        if content_type == "application/json":
            self.send_header("Cache-Control", "no-store")
        if self.console.player_renderer is not None:
            from .render import filament_isolation_headers

            filament_isolation_headers(self)
            self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)
