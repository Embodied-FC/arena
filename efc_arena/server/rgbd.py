"""Render the hardware camera on the host's private Three.js browser page."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from queue import Empty, Queue
import secrets
from selectors import DefaultSelector, EVENT_READ, EVENT_WRITE
import shutil
import signal
import subprocess
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore, Event, Lock, Thread
from time import monotonic, sleep
from typing import TYPE_CHECKING

from efc_arena.assets import PITCH_MATERIALS
from efc_arena.core.hardware.geometric import VIRTUAL_CAMERA_NAME
from efc_arena.core.hardware.rgbd import RgbdSnapshot, SharedRgbdRenderer
from efc_arena.web import ROOT as WEB_ROOT

from .rig import BrowserRigCatalog, browser_rigs, rig_pose

if TYPE_CHECKING:
    from efc_arena.core.backends.mujoco.scene import MujocoScene

_JS = "text/javascript; charset=utf-8"
_MODULES = {
    **{f"/{name}.js": (WEB_ROOT / "ui" / f"{name}.js", _JS) for name in (
        "rgbd", "arena", "stadium", "robot-rig", "tactical-turf", "timeline",
    )},
    "/field-markings.js": (WEB_ROOT / "field-markings.js", _JS),
    **{f"/vendor/three/{name}.js": (WEB_ROOT / "match" / "vendor" / "three" / "build" / f"{name}.js", _JS)
       for name in ("three.module", "three.core")},
    **{f"/{name}.png": (PITCH_MATERIALS / f"{name}.png", "image/png")
       for name in ("arena", "football", "turf")},
}
_CSP = "default-src 'none'; script-src 'self'; img-src 'self'; connect-src 'self'; base-uri 'none'"


def find_rgbd_browser() -> str:
    """Find the host Chrome/Chromium executable without configuring the match."""
    override = os.environ.get("EFC_RGBD_CHROME")
    candidates = (override,) if override else (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
    )
    if os.name == "nt" and not override:
        candidates = tuple(
            str(Path(os.environ[root]) / path)
            for root in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA") if root in os.environ
            for path in ("Google/Chrome/Application/chrome.exe", "Microsoft/Edge/Application/msedge.exe")
        ) + ("chrome.exe", "msedge.exe")
    for candidate in candidates:
        if executable := shutil.which(candidate):
            return str(Path(executable).absolute())
    raise RuntimeError("RGB-D requires Chrome or Chromium on the Arena host; set EFC_RGBD_CHROME to its executable")


@dataclass(slots=True)
class _Exposure:
    batch_id: int
    pixels: list[int]
    deadline: float
    images: list[tuple[bytes, bytes]] | None = None


class _CameraPage(ThreadingHTTPServer):
    """Local assets and uploads only. The browser receives its key and poses over the inherited pipe."""

    allow_reuse_address = False

    def __init__(self, rigs: BrowserRigCatalog):
        self.rigs = rigs
        self.key = secrets.token_hex(32)
        self._slots = BoundedSemaphore(12)
        self._lock = Lock()
        self._expected: dict[str, _Exposure] = {}
        super().__init__(("127.0.0.1", 0), _CameraRequest)
        self.authority = f"127.0.0.1:{self.server_port}"
        self.origin = "http://" + self.authority

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        request.settimeout(2.0)
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def expect(self, exposure: _Exposure) -> str:
        path = f"/frames/{exposure.batch_id}"
        with self._lock:
            self._expected[path] = exposure
        return path

    def claim(self, path: str, length: str | None) -> _Exposure | None:
        with self._lock:
            exposure = self._expected.get(path)
            if exposure is None or length != str(sum(exposure.pixels) * 7):
                return None
            return self._expected.pop(path)


class _CameraRequest(BaseHTTPRequestHandler):
    server: _CameraPage
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def parse_request(self):
        if not super().parse_request():
            return False
        if (self.headers.get("Host") != self.server.authority
                or not secrets.compare_digest(self.headers.get("X-Arena-Camera", "").encode(), self.server.key.encode())
                or "Transfer-Encoding" in self.headers or len(self.headers.get_all("Content-Length", [])) > 1):
            self.send_error(403)
            return False
        return True

    def send_error(self, code, message=None, explain=None):
        # Closing a Windows socket with unread request bytes resets the connection,
        # hiding the error response. Drain only small, bounded request bodies;
        # sockets have a two-second timeout and large/streaming uploads are refused.
        headers = getattr(self, "headers", {})
        length = headers.get("Content-Length", "")
        if (self.command == "POST" and "Transfer-Encoding" not in headers
                and len(length) <= 5 and length.isascii() and length.isdecimal() and int(length) <= 65536):
            try:
                self.rfile.read(int(length))
            except (OSError, ValueError):
                pass
        super().send_error(code, message, explain)

    def _asset(self, body: bytes, kind: str, *, compressed: bool = False):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Security-Policy", _CSP)
        self.send_header("Content-Length", str(len(body)))
        if compressed:
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/":
            return self._asset(b"<!doctype html><meta charset=utf-8><title>Arena RGB-D</title>", "text/html")
        if self.path in _MODULES:
            file, kind = _MODULES[self.path]
            return self._asset(file.read_bytes(), kind)
        match self.path.split("/"):
            case ["", "rigs", rig, "lite.json"]:
                if (data := self.server.rigs.asset(rig, "lite")) is not None:
                    return self._asset(data, "application/json", compressed=True)
            case ["", "rig-textures", rig, name]:
                if (data := self.server.rigs.texture_asset(rig, name)) is not None:
                    return self._asset(data, "image/png")
        self.send_error(404)

    def do_POST(self):
        if self.headers.get("Origin") != self.server.origin:
            self.send_error(403)
            return
        exposure = self.server.claim(self.path, self.headers.get("Content-Length"))
        if exposure is None:
            self.send_error(400)
            return
        # Read directly into separate immutable seat buffers. Neither a camera ID
        # nor a payload length supplied by the sender determines frame boundaries.
        images = []
        for pixels in exposure.pixels:
            rgb, depth = self.rfile.read(3 * pixels), self.rfile.read(4 * pixels)
            if len(rgb) != pixels * 3 or len(depth) != pixels * 4:
                self.send_error(400)
                return
            images.append((rgb, depth))
        exposure.images = images
        self.send_response(204)
        self.end_headers()


def _private_pipe() -> tuple[int, int]:
    # Chrome's POSIX transport uses descriptors 3 (read) and 4 (write).
    if os.name == "nt":
        return os.pipe()
    import fcntl

    left, right = os.pipe()
    try:
        read = fcntl.fcntl(left, fcntl.F_DUPFD_CLOEXEC, 5)
        try:
            return read, fcntl.fcntl(right, fcntl.F_DUPFD_CLOEXEC, 5)
        except BaseException:
            os.close(read)
            raise
    finally:
        os.close(left)
        os.close(right)


class _Browser:
    """The host owns pipe descriptors; there is no TCP DevTools endpoint or pose feed."""

    def __init__(self, executable: str, profile: str, page: _CameraPage, stop: Event):
        self.page, self.stop = page, stop
        self.session: str | None = None
        self._renders: dict[int, _Exposure] = {}
        self._seq = 0
        self._buffer = bytearray()
        self._cursor = 0
        self._load = False
        self._pid: int | None = None
        self._selector = DefaultSelector() if os.name != "nt" else None
        self._process: subprocess.Popen | None = None
        self._pending_read: Queue | None = None
        self._read, self._write = -1, -1
        try:
            to_child, self._write = _private_pipe()
            try:
                self._read, from_child = _private_pipe()
                try:
                    # Inherit only the configuration Chromium needs. In particular
                    # do not hand unrelated API keys or match credentials to it.
                    env = {key: os.environ[key] for key in (
                        "HOME", "PATH", "TMPDIR", "LANG", "LC_ALL", "DISPLAY", "WAYLAND_DISPLAY",
                        "XAUTHORITY", "XDG_RUNTIME_DIR", "XDG_DATA_DIRS",
                    ) if key in os.environ}
                    args = [
                        executable, "--headless", f"--user-data-dir={profile}",
                        "--no-first-run", "--no-default-browser-check", "--disable-extensions",
                        "--disable-background-networking", "--disable-component-update", "--disable-sync",
                        "--disable-breakpad", "--disable-crash-reporter", "--no-proxy-server",
                        "--enable-unsafe-swiftshader", "--disable-dev-shm-usage", "about:blank",
                    ]
                    if os.name == "nt":
                        import msvcrt

                        handles = [msvcrt.get_osfhandle(fd) for fd in (to_child, from_child)]
                        for handle in handles:
                            os.set_handle_inheritable(handle, True)
                        startup = subprocess.STARTUPINFO()
                        startup.lpAttributeList = {"handle_list": handles}
                        for key in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA",
                                    "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA"):
                            if key in os.environ:
                                env[key] = os.environ[key]
                        args.insert(1, f"--remote-debugging-io-pipes={handles[0]},{handles[1]}")
                        args.insert(1, "--remote-debugging-pipe")
                        self._process = subprocess.Popen(args, env=env, startupinfo=startup,
                                                         close_fds=True, stdout=subprocess.DEVNULL,
                                                         stderr=subprocess.DEVNULL)
                    else:
                        args.insert(1, "--remote-debugging-pipe")
                        self._pid = os.posix_spawn(executable, args, env, file_actions=[
                            (os.POSIX_SPAWN_DUP2, to_child, 3), (os.POSIX_SPAWN_DUP2, from_child, 4),
                            *((os.POSIX_SPAWN_OPEN, fd, os.devnull, os.O_WRONLY, 0) for fd in (1, 2)),
                        ])
                finally:
                    os.close(from_child)
            finally:
                os.close(to_child)
            if os.name != "nt":
                for fd in (self._read, self._write):
                    os.set_blocking(fd, False)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._process is not None:
            # Terminating first unblocks any Windows CRT pipe read/write before
            # closing its descriptor; Windows selectors cannot poll pipes.
            self._process.terminate()
            try:
                self._process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait()
            self._process = None
        for name in ("_read", "_write"):
            fd = getattr(self, name)
            if fd >= 0:
                os.close(fd)
                setattr(self, name, -1)
        if self._selector is not None:
            self._selector.close()
        if self._pid is not None:
            # Chrome exits when its debugger pipe closes; bound teardown if it
            # is hung in browser startup or GPU work.
            for sig in (None, signal.SIGTERM, signal.SIGKILL):
                if sig is not None:
                    try:
                        os.kill(self._pid, sig)
                    except ProcessLookupError:
                        pass
                until = monotonic() + 0.5
                while True:
                    if os.waitpid(self._pid, 0 if sig == signal.SIGKILL else os.WNOHANG)[0]:
                        self._pid = None
                        return
                    if monotonic() >= until:
                        break
                    sleep(0.02)

    def _io(self, fd: int, mask: int, deadline: float) -> None:
        self._selector.register(fd, mask)
        try:
            while True:
                if self.stop.is_set():
                    raise InterruptedError("RGB-D renderer stopped")
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("Chrome did not respond to the RGB-D renderer")
                if self._selector.select(min(remaining, 0.1)):
                    return
        finally:
            self._selector.unregister(fd)

    @staticmethod
    def _start_pipe_operation(operation, *args) -> Queue:
        result = Queue(maxsize=1)

        def run():
            try:
                result.put((operation(*args), None))
            except BaseException as exc:
                result.put((None, exc))

        Thread(target=run, name="rgbd-pipe", daemon=True).start()
        return result

    def _await_pipe_operation(self, result: Queue, deadline: float):
        while True:
            if self.stop.is_set():
                raise InterruptedError("RGB-D renderer stopped")
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("Chrome did not respond to the RGB-D renderer")
            try:
                value, error = result.get(timeout=min(remaining, 0.1))
            except Empty:
                continue
            if error is not None:
                raise error
            return value

    def _send(self, method: str, params: dict, deadline: float) -> int:
        self._seq += 1
        sequence = self._seq
        request = {"id": sequence, "method": method, "params": params}
        if self.session is not None:
            request["sessionId"] = self.session
        wire = memoryview(json.dumps(request, separators=(",", ":"), allow_nan=False).encode() + b"\0")
        while wire:
            if os.name == "nt":
                result = self._start_pipe_operation(os.write, self._write, bytes(wire))
                written = self._await_pipe_operation(result, deadline)
            else:
                self._io(self._write, EVENT_WRITE, deadline)
                written = os.write(self._write, wire)
            wire = wire[written:]
        return sequence

    def _recv(self, deadline: float) -> dict:
        while (end := self._buffer.find(b"\0", self._cursor)) == -1:
            self._cursor = len(self._buffer)
            if os.name == "nt":
                if self._pending_read is None:
                    self._pending_read = self._start_pipe_operation(os.read, self._read, 1 << 20)
                data = self._await_pipe_operation(self._pending_read, deadline)
                self._pending_read = None
            else:
                self._io(self._read, EVENT_READ, deadline)
                data = os.read(self._read, 1 << 20)
            if not data:
                raise RuntimeError("Chrome closed its RGB-D pipe; check the host browser and sandbox")
            self._buffer.extend(data)
            if len(self._buffer) > 32 * 1024 * 1024:
                raise RuntimeError("RGB-D browser reply is larger than the frame limit")
        message = json.loads(self._buffer[:end])
        del self._buffer[:end + 1]
        self._cursor = 0
        return message

    def _dispatch(self, deadline: float) -> dict:
        message = self._recv(deadline)
        method = message.get("method")
        if method == "Page.loadEventFired":
            self._load = True
        elif method in ("Inspector.targetCrashed", "Target.targetCrashed"):
            raise RuntimeError("the RGB-D Chrome page crashed")
        if "error" in message:
            raise RuntimeError(message["error"].get("message", "Chrome error"))
        if info := message.get("result", {}).get("exceptionDetails"):
            raise RuntimeError(info.get("exception", {}).get("description", info["text"]))
        return message

    def _command(self, method: str, params: dict | None = None, *, seconds: float = 10.0) -> dict:
        deadline = monotonic() + seconds
        sequence = self._send(method, params or {}, deadline)
        while (reply := self._dispatch(deadline)).get("id") != sequence:
            pass
        return reply.get("result", {})

    def initialize(self, config: dict, prime: dict) -> None:
        page = self._command("Target.createTarget", {"url": "about:blank"})["targetId"]
        self.session = self._command("Target.attachToTarget", {"targetId": page, "flatten": True})["sessionId"]
        self._command("Page.enable")
        # Chrome applies extra headers to modules/textures only when Network is enabled.
        self._command("Network.enable", {"maxPostDataSize": 1})
        self._command("Network.setExtraHTTPHeaders", {"headers": {"X-Arena-Camera": self.page.key}})
        result = self._command("Page.navigate", {"url": self.page.origin + "/"})
        if "errorText" in result:
            raise RuntimeError(result["errorText"])
        deadline = monotonic() + 15.0
        while not self._load:
            self._dispatch(deadline)
        arguments = json.dumps([config, prime, self.page.key], separators=(",", ":"), allow_nan=False)
        self._command("Runtime.evaluate", {
            "expression": f"import('/rgbd.js').then(m => m.createRgbd(...{arguments}))"
                          ".then(render => { globalThis.renderRgbd = render; })",
            "awaitPromise": True,
        }, seconds=30.0)
        # Stop observing network traffic before any images are sent.
        self._command("Network.disable")
        self._pixels = {camera: spec["width"] * spec["height"] for camera, spec in config["cameras"].items()}

    def submit(self, batch_id: int, snapshots: list[RgbdSnapshot]) -> None:
        exposure = _Exposure(batch_id, [self._pixels[s.camera] for s in snapshots], monotonic() + 10.0)
        path = self.page.expect(exposure)
        frame = json.dumps(_frame(self.page.rigs, snapshots), separators=(",", ":"), allow_nan=False)
        # Start the promise but leave it pending while the next atlas is drawn.
        sequence = self._send("Runtime.evaluate", {
            "expression": f"renderRgbd({json.dumps(path)},{frame})", "awaitPromise": True,
        }, exposure.deadline)
        self._renders[sequence] = exposure

    def receive(self, timeout: float) -> tuple[int, list[tuple[bytes, bytes]]] | None:
        expires = min(batch.deadline for batch in self._renders.values())
        deadline = min(monotonic() + timeout, expires)
        while True:
            try:
                reply = self._dispatch(deadline)
            except TimeoutError:
                if monotonic() >= expires:
                    raise TimeoutError("RGB-D batch did not finish in Chrome") from None
                return None
            if (batch := self._renders.pop(reply.get("id"), None)) is not None:
                if batch.images is None:
                    raise RuntimeError("RGB-D batch completed without binary pixels")
                return batch.batch_id, batch.images


def _frame(rigs: BrowserRigCatalog, snapshots: list[RgbdSnapshot]) -> dict:
    qpos = snapshots[0].qpos
    return {
        "views": [{"id": s.camera, "position": s.position.tolist(), "rotation": s.rotation.tolist()}
                  for s in snapshots],
        "ball": qpos[rigs.ball].tolist(),
        "poses": {robot: rig_pose(qpos, indices).tolist() for robot, indices in rigs.indices.items()},
    }


def create_rgbd_renderer(
    scene: MujocoScene, field: Mapping[str, str | float | bool], teams: Mapping[str, int],
) -> SharedRgbdRenderer:
    """Install the trusted match scene once; submit only copied poses per exposure."""
    browser = find_rgbd_browser()
    model = scene.model
    rigs = browser_rigs(scene)
    camera_sizes: dict[int, tuple[int, int]] = {}
    cameras = {}
    for plant in scene.plants.values():
        camera_id = int(model.camera(plant.binding.prefix + VIRTUAL_CAMERA_NAME).id)
        calibration = plant.profile.camera
        width, height = calibration.image_size
        fx, fy, cx, cy = calibration.intrinsics
        camera_sizes[camera_id] = width, height
        cameras[camera_id] = {"width": width, "height": height,
                              "k": [fx, 0, cx, 0, fy, cy, 0, 0, 1]}
    config = {"field": dict(field), "ball_radius": float(model.geom("ball_geom").size[0]),
              "teams": dict(teams), "cameras": cameras, **rigs.description}

    data = scene.forwarded_sensor_data()
    prime = _frame(rigs, [RgbdSnapshot(data.qpos, c, data.cam_xpos[c], data.cam_xmat[c]) for c in camera_sizes])

    @contextmanager
    def open_renderer(stop: Event):
        with TemporaryDirectory(prefix="efc-rgbd-") as profile, _CameraPage(rigs) as page:
            process = _Browser(browser, profile, page, stop)
            http = Thread(target=page.serve_forever, args=(0.05,), name="rgbd-loopback", daemon=True)
            http.start()
            try:
                process.initialize(config, prime)
                yield process
            finally:
                process.close()
                page.shutdown()
                http.join()

    return SharedRgbdRenderer(model, camera_sizes, open_renderer)
