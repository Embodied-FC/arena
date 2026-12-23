#!/usr/bin/env python3
"""Optional SDL3 input source for the OBS browser overlay."""

import argparse
import ctypes as C
import ctypes.util
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def load_sdl(path):
    candidates = [path] if path else [
        C.util.find_library("SDL3"),
        "/opt/homebrew/lib/libSDL3.dylib",
        "/usr/local/lib/libSDL3.dylib",
        "libSDL3.so.0",
        "SDL3.dll",
    ]
    for candidate in filter(None, candidates):
        try:
            return C.CDLL(candidate)
        except OSError:
            if path:
                raise
    raise OSError("SDL3 not found. Install SDL3 (macOS: brew install sdl3) or pass --sdl PATH.")


def bind(sdl, name, result, *args):
    function = getattr(sdl, f"SDL_{name}")
    function.restype, function.argtypes = result, args
    return function


def macos_event_pump():
    if sys.platform != "darwin":
        return None
    core = C.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    mode = C.c_void_p.in_dll(core, "kCFRunLoopDefaultMode")
    run = core.CFRunLoopRunInMode
    run.restype, run.argtypes = C.c_int32, (C.c_void_p, C.c_double, C.c_bool)
    # GameController discovery is asynchronous even when SDL has no video window.
    return lambda: run(mode, 0.001, False)


class Gamepad:
    def __init__(self, sdl):
        signatures = {
            "SetHint": (C.c_bool, C.c_char_p, C.c_char_p),
            "Init": (C.c_bool, C.c_uint32),
            "Quit": (None,),
            "GetError": (C.c_char_p,),
            "free": (None, C.c_void_p),
            "PumpEvents": (None,),
            "FlushEvents": (None, C.c_uint32, C.c_uint32),
            "GetGamepads": (C.POINTER(C.c_uint32), C.POINTER(C.c_int)),
            "OpenGamepad": (C.c_void_p, C.c_uint32),
            "CloseGamepad": (None, C.c_void_p),
            "GamepadConnected": (C.c_bool, C.c_void_p),
            "GetGamepadName": (C.c_char_p, C.c_void_p),
            "GamepadHasAxis": (C.c_bool, C.c_void_p, C.c_int),
            "GetGamepadAxis": (C.c_int16, C.c_void_p, C.c_int),
            "GetGamepadButton": (C.c_bool, C.c_void_p, C.c_int),
        }
        for name, signature in signatures.items():
            setattr(self, name, bind(sdl, name, *signature))
        self.handle = None
        self.pump_os_events = macos_event_pump()
        self.SetHint(b"SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS", b"1")
        if not self.Init(0x2000):  # SDL_INIT_GAMEPAD
            raise OSError(self.GetError().decode(errors="replace"))

    def sample(self):
        if self.pump_os_events:
            self.pump_os_events()
        self.PumpEvents()
        self.FlushEvents(0, 0xFFFF)  # State is polled, so do not keep queued events.
        if self.handle and not self.GamepadConnected(self.handle):
            self.CloseGamepad(self.handle)
            self.handle = None
        if not self.handle:
            count = C.c_int()
            ids = self.GetGamepads(C.byref(count))
            if ids:
                try:
                    for index in range(count.value):
                        self.handle = self.OpenGamepad(ids[index])
                        if self.handle:
                            break
                finally:
                    self.free(ids)
        if not self.handle:
            return None

        # Translate SDL's positional controls into the browser's Standard Gamepad order.
        button_ids = (0, 1, 2, 3, 9, 10, None, None, 4, 6, 7, 8, 11, 12, 13, 14, 5)
        buttons = []
        for index, button in enumerate(button_ids):
            if button is None:
                axis = index - 2
                if not self.GamepadHasAxis(self.handle, axis):
                    buttons.append(None)
                    continue
                value = self.GetGamepadAxis(self.handle, axis) / 32767
                pressed = value > 0.5
            else:
                pressed = self.GetGamepadButton(self.handle, button)
                value = int(pressed)
            buttons.append({"pressed": pressed, "value": value})
        axes = [max(-1, self.GetGamepadAxis(self.handle, axis) / 32767) for axis in range(4)]
        name = self.GetGamepadName(self.handle) or b"Gamepad"
        return {"id": name.decode(errors="replace"), "axes": axes, "buttons": buttons}

    def close(self):
        if self.handle:
            self.CloseGamepad(self.handle)
        self.Quit()


class OverlayServer(ThreadingHTTPServer):
    def __init__(self, port):
        self.page = (Path(__file__).resolve().parents[2] / "workbench/ui/obs-gamepad.html").read_bytes()
        self.changed = threading.Condition()
        self.state = b"null"
        super().__init__(("127.0.0.1", port), OverlayHandler)

    def publish(self, pad):
        state = json.dumps(pad, separators=(",", ":")).encode()
        with self.changed:
            if state != self.state:
                self.state = state
                self.changed.notify_all()


class OverlayHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        port = self.server.server_port
        suffix = "" if port == 80 else f":{port}"
        if self.headers.get("Host") not in (f"127.0.0.1{suffix}", f"localhost{suffix}"):
            self.send_error(403)
            return
        path = self.path.split("?", 1)[0]
        if path in ("/", "/overlay.html"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(self.server.page)))
            self.end_headers()
            self.wfile.write(self.server.page)
        elif path == "/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            previous = None
            try:
                while True:
                    with self.server.changed:
                        self.server.changed.wait_for(lambda: self.server.state != previous, timeout=2)
                        current = self.server.state
                    data = b": keepalive" if current == previous else b"data: " + current
                    self.wfile.write(data + b"\n\n")
                    self.wfile.flush()
                    previous = current
            except (BrokenPipeError, ConnectionResetError):
                pass
        else:
            self.send_error(404)

    def log_message(self, *_):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--sdl", metavar="PATH", help="Path to the SDL3 dynamic library")
    args = parser.parse_args()
    try:
        with OverlayServer(args.port) as server:
            pad = Gamepad(load_sdl(args.sdl))
            try:
                threading.Thread(target=server.serve_forever, daemon=True).start()
                print(f"OBS Browser Source: http://127.0.0.1:{server.server_port}/?bridge=1", flush=True)
                while True:
                    server.publish(pad.sample())
                    time.sleep(1 / 60)
            except KeyboardInterrupt:
                server.shutdown()
            finally:
                pad.close()
    except (OSError, AttributeError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
