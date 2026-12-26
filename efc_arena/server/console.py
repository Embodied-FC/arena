"""Serve the spectator, replay, and referee surfaces for one match."""

from __future__ import annotations

import json
import threading
import time
from functools import cached_property
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from secrets import compare_digest, token_urlsafe
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

from efc_arena.assets import PITCH_MATERIALS
from efc_arena.integrations.debug_telemetry import MAX_MESSAGE_BYTES, TelemetryError
from efc_arena.web import ROOT as WEB_ROOT
from efc_arena.web.robot_assets import legacy_rig, published_rigs, replay_asset_route

from .match_view import MatchView
from .debug_clock import STEP_UNITS
from .spectator import inspection_payload

if TYPE_CHECKING:
    from efc_arena.integrations.official_gc import OfficialGameControllerBridge
    from .game import GameRenderer

UI = WEB_ROOT / "ui"
MATCH = WEB_ROOT / "match"
LAYERS = WEB_ROOT / "layers"
GC = WEB_ROOT / "gc"
JS = "text/javascript; charset=utf-8"
HTML = "text/html; charset=utf-8"
CSS = "text/css; charset=utf-8"
MATCH_ASSETS = {
    **{f"/{name}.js": (UI / f"{name}.js", JS)
       for name in ("arena", "presentation", "robot-rig", "settings", "stadium", "tactical-turf", "timeline")},
    **{f"/{name}.css": (UI / f"{name}.css", CSS) for name in ("game", "score")},
    "/mark.svg": (UI / "mark.svg", "image/svg+xml"),
    "/turf.png": (PITCH_MATERIALS / "turf.png", "image/png"),
    "/field-markings.js": (WEB_ROOT / "field-markings.js", JS),
    **{f"/icons/{path.name}": (path, "image/svg+xml")
       for path in (MATCH / "vendor/lucide/icons").glob("*.svg") if path.is_file() and not path.is_symlink()},
    **{f"/layers/{path.relative_to(LAYERS).as_posix()}": (path, JS)
       for directory in (LAYERS, LAYERS / "sources")
       for path in directory.glob("*.js") if path.is_file() and not path.is_symlink()},
    "/watch": (MATCH / "index.html", HTML),
    "/referee": (MATCH / "index.html", HTML),
    "/analysis": (MATCH / "analysis.html", HTML),
    "/analysis.js": (MATCH / "analysis.js", JS),
    "/analysis.css": (MATCH / "analysis.css", CSS),
    "/analysis-field.js": (MATCH / "analysis-field.js", JS),
    "/layer-panel.js": (MATCH / "layer-panel.js", JS),
    "/layer-panel.css": (MATCH / "layer-panel.css", CSS),
    "/analysis-telemetry.js": (MATCH / "analysis-telemetry.js", JS),
    "/analysis-3d.js": (MATCH / "analysis-3d.js", JS),
    "/live-layers.js": (MATCH / "live-layers.js", JS),
    "/match.css": (MATCH / "match.css", CSS),
    "/match.js": (MATCH / "match.js", JS),
    "/match-inspector.js": (MATCH / "inspector.js", JS),
    "/match-playtest.js": (MATCH / "playtest.js", JS),
    "/match-replay.js": (MATCH / "replay.js", JS),
    "/football.png": (PITCH_MATERIALS / "football.png", "image/png"),
    "/arena.png": (PITCH_MATERIALS / "arena.png", "image/png"),
    **{
        f"/vendor/three/{name}": (MATCH / "vendor" / "three" / "build" / name, JS)
        for name in ("three.module.js", "three.core.js")
    },
}
GC_ASSETS = {
    "/gc/": (GC / "index.html", HTML),
    "/gc/gc.css": (GC / "gc.css", CSS),
    "/gc/gc.js": (GC / "gc.js", JS),
    "/gc/ready.js": (GC / "ready.js", JS),
}


class _ConsoleServer(ThreadingHTTPServer):
    # Concurrent tabs request modules and icons before opening their streams.
    request_queue_size = 32


class MatchConsole:
    watch_url = "/watch"

    def __init__(
        self,
        *,
        match_view: MatchView,
        host: str = "127.0.0.1",
        port: int = 0,
        debug_clock: bool = False,
        referee_controls: bool = True,
    ) -> None:
        if debug_clock and host != "127.0.0.1":
            raise ValueError("debug clock requires a local console")
        if match_view.telemetry is not None and host != "127.0.0.1":
            raise ValueError("debug telemetry requires a private local console")
        self.match_view = match_view
        self.debug_clock = debug_clock
        self.referee_controls = referee_controls and not debug_clock
        self.game: GameRenderer | None = None
        self._watch_token = token_urlsafe(32)
        self._host = host
        self._port = int(port)
        self._http: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._official_gc: OfficialGameControllerBridge | None = None

    def attach_official_gc(self, bridge: OfficialGameControllerBridge) -> None:
        if (self._http is not None or self._official_gc is not None or self._host != "127.0.0.1"
                or self.debug_clock or self.match_view.telemetry is not None):
            raise RuntimeError("configure the official GameController on a local match before startup")
        self._official_gc = bridge
        self.referee_controls = False

    @property
    def url(self) -> str:
        if self._http is None:
            raise RuntimeError("console is not running")
        return f"http://{self._host}:{self._http.server_address[1]}/"

    def start(self) -> str:
        if self._http is not None:
            return self.url

        class Handler(_ConsoleHandler):
            console = self

        http = _ConsoleServer((self._host, self._port), Handler)
        thread = threading.Thread(target=http.serve_forever, name="match-console", daemon=True)
        self._http = http
        try:
            thread.start()
        except Exception:
            self._http = None
            http.server_close()
            raise
        self._thread = thread
        return self.url

    def stop(self) -> None:
        http, thread = self._http, self._thread
        self._http = self._thread = None
        if http is not None:
            http.shutdown()
            http.server_close()
        if thread is not None:
            thread.join(timeout=2.0)

    @property
    def watch_access_url(self) -> str:
        return f"{self.url}{self.watch_url.lstrip('/')}#{self._watch_token}"

    def watch_authorized(self, header: str) -> bool:
        return compare_digest(
            header.encode("utf-8"), f"Bearer {self._watch_token}".encode("ascii"),
        )

    @property
    def browser_rigs(self):
        source = self.game or self.match_view.analysis
        return source.rigs if source is not None else None

    @cached_property
    def replay_rigs(self):
        rigs = self.browser_rigs
        return published_rigs(WEB_ROOT.parents[1], rigs.appearances.values() if rigs else ())

    @property
    def referee_url(self) -> str:
        return f"{self.url}referee#{self.match_view.token}"

    @property
    def official_gc_url(self) -> str:
        if self._official_gc is None:
            raise RuntimeError("official GameController is not enabled")
        return f"{self.url}gc/#{self.match_view.token}"


class _ConsoleHandler(BaseHTTPRequestHandler):
    console: MatchConsole
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _match_payload(self, state, inspection=None):
        payload = dict(state)
        if (plugin := self.console.match_view.analysis_plugin) is not None:
            payload["analysis_asset"] = plugin.asset
        if inspection is not None:
            payload["inspection"] = inspection_payload(inspection)
            payload["referee_controls"] = self.console.referee_controls
            if self.console.match_view.analysis is not None:
                payload["analysis_available"] = True
            if self.console.match_view.telemetry_available:
                payload["telemetry_available"] = True
        elif "playtest_clock" in payload:
            # Public watch still needs the frozen/running state. Robot
            # reports (including skill outcome reasons) stay private.
            payload["playtest_clock"] = {**payload["playtest_clock"], "last_event": None}
        return payload

    def do_GET(self) -> None:
        route = urlparse(self.path).path
        if route in ("/watch/", "/referee/", "/analysis/"):
            route = route.rstrip("/")
        match = self.console.match_view
        authorization = self.headers.get("Authorization", "")
        if route == "/":
            self._redirect("/watch")
        elif route == "/api/match/state":
            private = match.authorized(authorization)
            if not private and not self.console.watch_authorized(authorization):
                self._json(403, {"error": "not_spectator"})
            else:
                state, inspection = match.snapshot
                self._json(200, self._match_payload(state, inspection if private else None))
        elif route == "/api/match/analysis-plugin":
            if not match.authorized(authorization) and not self.console.watch_authorized(authorization):
                self._json(403, {"error": "not_spectator"})
            elif match.analysis_plugin is None:
                self._json(404, {"error": "analysis_unavailable"})
            else:
                self._send(200, match.analysis_plugin.payload, "application/json")
        elif route == "/api/playtest/clock":
            self._playtest_clock(write=False)
        elif route == "/api/debug/telemetry":
            self._hardware_telemetry(write=False)
        elif route == "/api/referee/telemetry":
            if not match.telemetry_available:
                self._json(404, {"error": "telemetry_unavailable"})
            elif not match.authorized(authorization):
                self._json(403, {"error": "not_referee"})
            else:
                selected = parse_qs(urlparse(self.path).query, keep_blank_values=True).get("robot_id")
                if selected is not None and (len(selected) != 1 or not selected[0]):
                    self._json(400, {"error": "invalid_robot_id"})
                else:
                    self._json(200, match.referee_telemetry(selected[0] if selected else None))
        elif route == "/api/referee/access":
            self._json(200, {"authorized": match.authorized(authorization)})
        elif route == "/api/referee/analysis":
            if not match.authorized(authorization):
                self._json(403, {"error": "not_referee"})
            elif match.analysis is None:
                self._json(404, {"error": "analysis_unavailable"})
            else:
                encodings = self.headers.get("Accept-Encoding", "").lower().split(",")
                compressed = any(item.strip() == "gzip" for item in encodings)
                self._send(200, match.analysis.response(compressed), "application/json", compressed=compressed)
        elif self._official_gc(route):
            return
        elif route in MATCH_ASSETS:
            self._send_asset(*MATCH_ASSETS[route])
        elif route.startswith("/rigs/"):
            self._rig_asset(route, authorization)
        elif (asset := replay_asset_route(route)) is not None:
            self._replay_asset(*asset)
        elif route == "/api/game/watch" or route.startswith("/api/game/clip/"):
            game = self.console.game
            if game is None:
                self._json(404, {"error": "not_found"})
            elif not match.authorized(authorization) and not self.console.watch_authorized(authorization):
                self._json(403, {"error": "not_spectator"})
            elif route == "/api/game/watch":
                self._stream_game(game)
            else:
                clip = game.clips.get(route.removeprefix("/api/game/clip/"))
                self._json(200 if clip else 404, clip or {"error": "clip_unavailable"})
        else:
            self._json(404, {"error": "not_found"})

    def _redirect(self, path: str) -> None:
        self.send_response(302)
        self.send_header("Location", path)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _rig_asset(self, route: str, auth: str) -> None:
        match = self.console.match_view
        game = self.console.game
        if not match.authorized(auth) and not (game is not None and self.console.watch_authorized(auth)):
            self._json(403, {"error": "not_spectator"})
            return
        parts = route.split("/")
        source = self.console.browser_rigs
        data = None
        if source is not None and len(parts) == 4 and parts[3] in ("lite.json", "full.json"):
            data = source.asset(parts[2], parts[3].removesuffix(".json"))
        if data is None:
            self._json(404, {"error": "not_found"})
        else:
            self._send(200, data, "application/json", compressed=True)

    def _replay_asset(self, rig_id: str | None, name: str) -> None:
        image = name.endswith(".png")
        current = self.console.browser_rigs
        if image and current is not None and rig_id in current.appearances:
            data = current.texture_asset(rig_id, name)
        else:
            rigs = self.console.replay_rigs
            rig = legacy_rig(rigs) if rig_id is None else rigs.get(rig_id)
            if rig is None:
                data = None
            elif image:
                data = rig.textures.get(name)
            else:
                data = rig.model(name.removesuffix(".json"), alias=rig_id or rig.legacy_id)
        if data is None:
            self._json(404, {"error": "not_found"})
        else:
            self._send(200, data, "image/png" if image else "application/json", compressed=not image)

    def do_POST(self) -> None:
        route = urlparse(self.path).path
        self.close_connection = True
        if route == "/api/debug/telemetry":
            self._hardware_telemetry(write=True)
        elif route == "/api/playtest/clock":
            self._playtest_clock(write=True)
        elif self._official_gc(route):
            return
        elif route == "/api/referee/action":
            self._referee()
        else:
            self._json(404, {"error": "not_found"})

    def _local_request(self) -> bool:
        port = self.server.server_port
        return self.client_address[0] == "127.0.0.1" and self.headers.get("Host") in (
            f"127.0.0.1:{port}", f"localhost:{port}",
        )

    def _stream_game(self, game: GameRenderer) -> None:
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.connection.settimeout(2.0)
        previous = None
        try:
            while not game.closed and self.console._http is self.server:
                frame = game.spectator
                if frame and frame is not previous:
                    self.wfile.write(json.dumps(frame, separators=(",", ":"), allow_nan=False).encode() + b"\n")
                    previous = frame
                time.sleep(1 / 50)
        except (ConnectionError, TimeoutError):
            pass

    def _send_asset(self, path: Path, content_type: str) -> None:
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            self._send(404, b'{"error":"not_found"}', "application/json")
            return
        self._send(200, data, content_type, compressed=path.suffix == ".gz")

    def _hardware_telemetry(self, *, write: bool) -> None:
        self.close_connection = True
        match = self.console.match_view
        telemetry = match.telemetry
        if telemetry is None or not telemetry.has_hardware:
            self._json(404, {"error": "telemetry_unavailable"})
            return
        robot_id = telemetry.hardware_robot_id(self.headers.get("Authorization", ""))
        if robot_id is None or not self._local_request():
            self._json(403, {"error": "not_telemetry_source"})
            return
        try:
            if write and int(self.headers.get("Content-Length", 0)) > MAX_MESSAGE_BYTES:
                raise TelemetryError("telemetry_too_large", 413)
            data = (telemetry.submit_hardware(robot_id, self._read_json(MAX_MESSAGE_BYTES))
                    if write else telemetry.hardware_state(robot_id))
        except TelemetryError as exc:
            self._json(exc.status, {"error": exc.code})
        except (ValueError, TimeoutError, RecursionError):
            self._json(400, {"error": "invalid_telemetry"})
        else:
            self._json(200, data)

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
        if not self._local_request() or (
            (write or origin is not None) and origin != f"http://{self.headers.get('Host')}"
        ):
            self._json(403, {"error": "same_origin_required"})
            return True
        if route == "/gc":
            self._redirect("/gc/")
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

        from efc_arena.integrations.official_gc import OfficialGCRejected, OfficialGCUnavailable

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
        if not self.console.debug_clock:
            self._json(404, {"error": "not_found"})
            return
        if not self._local_request() or not match.authorized(self.headers.get("Authorization", "")):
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

    def _read_json(self, max_bytes: int) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if self.headers.get_content_type() != "application/json" or not 0 < length <= max_bytes:
            raise ValueError
        self.connection.settimeout(3.0)
        payload = json.loads(self.rfile.read(length))
        if not isinstance(payload, dict):
            raise ValueError
        return payload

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
            robot_id = payload.get("robot_id")
            if action in match.robot_actions:
                if not isinstance(robot_id, str) or not robot_id:
                    raise ValueError
            elif robot_id is not None:
                raise ValueError
            generation = payload.get("generation")
            if generation is not None and (type(generation) is not int or generation < 0):
                raise ValueError
        except (ValueError, TimeoutError):
            self._json(400, {"error": "invalid_action"})
            return
        applied = match.submit(action, robot_id, generation)
        if applied is None:
            self._json(503, {"error": "no_match_acknowledgment"})
            return
        result, (state, inspection) = applied
        self._json(200 if result.accepted else 409, {
            "reason": result.reason, "state": self._match_payload(state, inspection),
        })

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
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)
