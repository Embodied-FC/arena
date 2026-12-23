"""Read-only MuJoCo Studio/Filament rendering for the local web workbenches."""

import copy
import http.client
import io
from pathlib import Path
import re
import select
import shutil
import socket
import threading
import time
from urllib.parse import unquote, urlsplit


LOCAL = "127.0.0.1"
_MOUNT = "/filament/"
_FILES = {"web_client.js", "web_client.wasm", "web_client.data", "favicon.ico"}
_ASSET = re.compile(r"assets/[A-Za-z0-9_.\[\]-]+\.(?:ttf|ktx|filamat)")
_BOOT_MARKER = b'<script async src="web_client.js"></script>'
_BOOT_HOOK = b"""
<style>
  /* Studio 4.1 draws its session bar into the canvas, not into the DOM. */
  canvas { height: calc(100% + 34px) !important; }
  body.studio-camera-tools canvas { height: 100% !important; }
  #studio-camera-tools {
    position: fixed; bottom: 8px; right: 8px; z-index: 1;
    color: #fff; background: #162820; border: 1px solid #8ba593;
    width: 32px; height: 32px; padding: 6px; border-radius: 4px; cursor: pointer;
  }
  body.studio-camera-tools #studio-camera-tools { bottom: 42px; }
</style>
<button id="studio-camera-tools" type="button" aria-label="Filament camera options"
        title="Filament camera options" aria-pressed="false">
  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
       aria-hidden="true"><line x1="4" x2="21" y1="21" y2="21"/>
    <line x1="4" x2="14" y1="3" y2="3"/><line x1="4" x2="10" y1="12" y2="12"/>
    <line x1="17" x2="21" y1="3" y2="3"/><line x1="14" x2="21" y1="12" y2="12"/>
    <line x1="14" x2="14" y1="1" y2="5"/><line x1="10" x2="10" y1="10" y2="14"/>
    <line x1="17" x2="17" y1="19" y2="23"/></svg>
</button>
<script>
  // The Studio 4.1 client reads this on startup and updates it in its FPS menu.
  try {
    if (localStorage.getItem("mjwv_fps_cap") === null) {
      localStorage.setItem("mjwv_fps_cap", "30");
    }
  } catch (_) {}
  const workbenchReport = (status, error) => {
    if (parent !== window) {
      parent.postMessage({type: "workbench-filament", status, error}, location.origin);
    }
  };
  const workbenchInit = Module.onRuntimeInitialized;
  Module.onRuntimeInitialized = function () {
    const parseModel = Module.parseModelBuffer;
    Module.parseModelBuffer = function (...args) {
      const crc = parseModel(...args);
      if (crc) {
        requestAnimationFrame(() => requestAnimationFrame(() => workbenchReport("ready")));
      } else {
        workbenchReport("error", "Filament could not load the model.");
      }
      return crc;
    };
    return workbenchInit().catch((error) => workbenchReport("error", String(error)));
  };
  Module.onAbort = (error) => workbenchReport("error", String(error));
  window.addEventListener("drop", (event) => event.stopImmediatePropagation(), true);
  window.addEventListener("error", (event) => {
    workbenchReport("error", event.message || "Filament could not start.");
  });
  Module.canvas.addEventListener("webglcontextlost", () => {
    workbenchReport("error", "The browser lost its WebGL context.");
  });
  const cameraTools = document.getElementById("studio-camera-tools");
  cameraTools.addEventListener("click", () => {
    const visible = document.body.classList.toggle("studio-camera-tools");
    cameraTools.setAttribute("aria-pressed", visible);
    window.dispatchEvent(new Event("resize"));
  });
</script>
"""


class WebFilament:
    """Publish render snapshots without dispatching browser events to physics."""

    def __init__(
        self, model, data, *, port=0, distance=None, title="MuJoCo Filament",
        lookat=(0, 0, 0), elevation=-35, azimuth=90, track_body=None,
    ):
        import mujoco
        from mujoco.studio import launch_web, messages, plugin, viewer_protocol
        from mujoco.studio.web import state_payload
        import numpy as np

        model_ready = threading.Event()
        view_settings = {}

        class GeometrySnapshot(messages.Snapshot):
            def __init__(self, geoms):
                self.geoms = geoms

        class WorkbenchViewport(plugin.ViewerPlugin):
            @messages.handler
            def on_init(self, event: viewer_protocol.ViewerInitEvent) -> None:
                view_settings["port"] = event.viewer.port
                server = event.viewer._web_server
                static_dir = server.static_files_dir
                if not static_dir or not all(
                    (Path(static_dir) / name).is_file()
                    for name in ("index.html", "web_client.js", "web_client.wasm")
                ):
                    raise RuntimeError("MuJoCo Studio WebAssembly assets are missing")
                # The workbench owns scenario and model changes.
                server.drop_queue = None
                view_settings["server"] = server

            @messages.handler
            def on_model(self, event: messages.PostModelEvent) -> None:
                camera = self.viewer.camera
                if lookat is None:
                    mujoco.mjv_defaultFreeCamera(event.model, camera)
                else:
                    camera.lookat[:] = lookat
                camera.distance = distance or max(1.0, float(event.model.stat.extent) * 1.6)
                camera.elevation = elevation
                camera.azimuth = azimuth
                if track_body is not None:
                    camera.type = mujoco.mjtCamera.mjCAMERA_TRACKING
                    camera.trackbodyid = track_body

            @messages.handler(priority=messages.Priority.INTERNAL - 1)
            def on_model_uploaded(self, event: messages.PostModelEvent) -> None:
                model_ready.set()

            @messages.handler
            def on_geoms(self, event: GeometrySnapshot) -> None:
                self.viewer.extra_geoms[:] = event.geoms

        self._state_limit = state_payload.MAX_EXTRA_GEOMS
        self._get_state = mujoco.mj_getState
        self._state_event = messages.StateSnapshot
        self._geometry_event = GeometrySnapshot
        self._state_sig = int(mujoco.mjtState.mjSTATE_INTEGRATION)
        self._nstate = mujoco.mj_stateSize(model, self._state_sig)
        self._empty = np.empty
        self._model = model
        if port == 0:
            # Studio's 0 scans 8080-8099 rather than requesting an OS port.
            # Only the private upstream needs an address; clients use the workbench.
            with socket.socket() as probe:
                probe.bind((LOCAL, 0))
                port = probe.getsockname()[1]
        self._handle = launch_web.launch(
            viewer_protocol.ViewerConfig(
                gfx="web", http_port=port, private=True, open_browser=False, title=title,
            ),
            plugins=[WorkbenchViewport()],
        )
        self._closed = False
        self._error = ""
        self._had_geoms = False
        try:
            self._handle.send_to_viewer(messages.ModelEvent(model=copy.copy(model)))
            self.publish(data)
            deadline = time.monotonic() + 10
            while not model_ready.wait(0.05):
                if not self._running() or time.monotonic() >= deadline:
                    raise RuntimeError(self._error or "Could not start the MuJoCo Filament renderer")
            self._web_server = view_settings["server"]
            self.port = view_settings["port"]
            self.url = f"http://{LOCAL}:{self.port}/"
        except BaseException:
            self.close()
            raise

    def _running(self) -> bool:
        if self._closed or self._error:
            return False
        try:
            return self._handle.is_running()
        except Exception as exc:
            # Studio propagates viewer failures on is_running(); the match and
            # tactical workbench must keep running even if rendering fails.
            self._error = (str(exc) or type(exc).__name__)[:200]
            return False

    @property
    def has_viewers(self) -> bool:
        """Whether a browser is subscribed to Studio's 3D state stream."""
        return not (self._closed or self._error) and self._web_server.viewer_count > 0

    def publish(self, data, *, extra_geoms=()) -> None:
        if not self._running():
            return
        # Use Studio's latest-wins path in one direction only. handle.sync()
        # additionally applies browser state, resets, and perturbations.
        state = self._empty(self._nstate)
        self._get_state(self._model, data, state, self._state_sig)
        geoms = None
        if extra_geoms or self._had_geoms:
            geoms = [copy.copy(geom) for geom in extra_geoms[:self._state_limit]]
        try:
            self._handle.send_to_viewer(self._state_event(state=state, state_sig=self._state_sig))
            if geoms is not None:
                self._handle.send_to_viewer(self._geometry_event(geoms))
                self._had_geoms = bool(geoms)
        except RuntimeError as exc:
            # A concurrent workbench status request can observe and close a failed renderer.
            self._error = self._error or (str(exc) or type(exc).__name__)[:200]

    def status(self) -> dict[str, object]:
        if not self._running():
            return {"status": "error", "error": self._error or "The MuJoCo Filament renderer stopped."}
        return {"status": "ready", "port": self.port, "url": _MOUNT}

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self._handle.close()
            except Exception as exc:
                self._error = self._error or (str(exc) or type(exc).__name__)[:200]

    def __enter__(self) -> "WebFilament":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def filament_isolation_headers(handler) -> None:
    # Studio's packaged Filament WASM needs SharedArrayBuffer.
    handler.send_header("Cross-Origin-Opener-Policy", "same-origin")
    handler.send_header("Cross-Origin-Embedder-Policy", "require-corp")


def _reply_proxy_http(handler, port: int, target: str, *, boot_hook=_BOOT_HOOK) -> None:
    origin = f"http://{handler.headers.get('Host', '').lower()}"
    if handler.headers.get("Origin", origin) != origin:
        handler.send_error(403)
        return
    connection = http.client.HTTPConnection(LOCAL, port, timeout=10)
    headers_sent = False
    try:
        connection.request("GET", target)
        response = connection.getresponse()
        body = None
        if target == "/" and response.status == 200:
            body = response.read()
            if _BOOT_MARKER not in body:
                handler.send_error(502, "Incompatible MuJoCo Studio browser client")
                return
            body = body.replace(_BOOT_MARKER, boot_hook + _BOOT_MARKER, 1)
        handler.send_response(response.status)
        filament_isolation_headers(handler)
        if body is not None:
            handler.send_header("Content-Length", str(len(body)))
        for header in ("Content-Type", "Content-Length", "Cache-Control"):
            value = response.getheader(header)
            if value is not None and (body is None or header != "Content-Length"):
                handler.send_header(header, value)
        handler.end_headers()
        headers_sent = True
        if body is None:
            shutil.copyfileobj(response, handler.wfile)
        else:
            handler.wfile.write(body)
    except (OSError, http.client.HTTPException):
        if not headers_sent:
            handler.send_error(502, "Filament renderer is unavailable")
    finally:
        connection.close()


def _upgrade_proxy(handler, port: int, target: str, *, allowed=None) -> None:
    # Keep the normal websocket wire between the WASM client and Studio;
    # forward only the necessary handshake headers from the same origin.
    headers = handler.headers
    origin = f"http://{headers.get('Host', '').lower()}"
    if headers.get("Origin") != origin:
        handler.send_error(403)
        return
    if headers.get("Upgrade", "").lower() != "websocket":
        handler.send_error(426)
        return
    key, version = headers.get("Sec-WebSocket-Key", ""), headers.get("Sec-WebSocket-Version", "")
    if not re.fullmatch(r"[A-Za-z0-9+/]{22}==", key) or version != "13":
        handler.send_error(400)
        return

    upgraded = False
    try:
        with socket.create_connection((LOCAL, port), timeout=10) as upstream:
            upstream.sendall((
                f"GET {target} HTTP/1.1\r\nHost: {LOCAL}:{port}\r\n"
                f"Origin: {origin}\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
                f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: {version}\r\n\r\n"
            ).encode("ascii"))
            initial = bytearray()
            while b"\r\n\r\n" not in initial and len(initial) < 65536:
                chunk = upstream.recv(4096)
                if not chunk:
                    break
                initial.extend(chunk)
            head, sep, tail = initial.partition(b"\r\n\r\n")
            status_line, _, upstream_headers = head.partition(b"\r\n")
            if not sep or not status_line.startswith(b"HTTP/1.1 101 "):
                handler.send_error(502, "Filament WebSocket upgrade failed")
                return
            response = http.client.parse_headers(io.BytesIO(upstream_headers + b"\r\n\r\n"))
            handler.close_connection = True
            handler.wfile.write(b"HTTP/1.1 101 Switching Protocols\r\n")
            for name in ("Connection", "Upgrade", "Sec-WebSocket-Accept"):
                handler.wfile.write(f"{name}: {response[name]}\r\n".encode("ascii"))
            handler.wfile.write(
                b"Cross-Origin-Opener-Policy: same-origin\r\n"
                b"Cross-Origin-Embedder-Policy: require-corp\r\n\r\n" + tail
            )
            handler.wfile.flush()
            upgraded = True
            browser = handler.connection
            browser.settimeout(10)
            peers = {browser: upstream, upstream: browser}
            while allowed is None or allowed():
                ready, _, _ = select.select(tuple(peers), (), (), None if allowed is None else 0.5)
                for source in ready:
                    chunk = source.recv(65536)
                    if not chunk or (allowed is not None and not allowed()):
                        return
                    peers[source].sendall(chunk)
    except (OSError, http.client.HTTPException):
        if not upgraded:
            handler.send_error(502, "Filament renderer is unavailable")


def handle_filament_get(handler, port: int) -> bool:
    """Mount the pinned Studio browser and read-only render transport."""
    request = urlsplit(handler.path)
    path = request.path
    if path in ("/state", "/ui"):
        target = path + ("?" + request.query if request.query else "")
        _upgrade_proxy(handler, port, target)
    elif path == "/model":
        _reply_proxy_http(handler, port, path + ("?" + request.query if request.query else ""))
    elif path == _MOUNT:
        _reply_proxy_http(handler, port, "/")
    elif path.startswith(_MOUNT):
        static = unquote(path[len(_MOUNT):])
        if static not in _FILES and not _ASSET.fullmatch(static):
            return False
        _reply_proxy_http(handler, port, "/" + static)
    else:
        return False
    return True


# The pinned Studio client opens absolute URLs for its model and binary state.
# A seat tab has its own render stream; keep these requests in that namespace.
_SEAT_BOOT = b"<script>\n" + Path(__file__).with_name("ui").joinpath("studio.js").read_bytes() + b"\n</script>\n"


def handle_seat_filament_get(handler, port: int, role: str, *, mount=None, allowed=None) -> bool:
    """Proxy one explicit seat render stream; never fall back to a different seat."""
    if mount is None and role not in ("player", "spectator"):
        return False
    req = urlsplit(handler.path)
    mount = mount or f"/render/{role}/"
    if not req.path.startswith(mount):
        return False
    name = unquote(req.path[len(mount):])
    query = "?" + req.query if req.query else ""
    if name in ("state", "ui"):
        # The seat upstream has no UI controller. Studio uses its immediate
        # controller-unavailable close on /ui to enter read-only spectator mode.
        _upgrade_proxy(handler, port, "/" + name + query, allowed=allowed)
    elif name in ("", "model"):
        _reply_proxy_http(handler, port, "/" + name + query if name else "/", boot_hook=_SEAT_BOOT)
    elif name in _FILES or _ASSET.fullmatch(name):
        _reply_proxy_http(handler, port, "/" + name)
    else:
        # In particular /drop (model replacement) is not part of the game.
        return False
    return True
