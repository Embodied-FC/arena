"""Capture Arena's standalone 3D replay page as an H.264 MP4.

Requires Chrome or Chromium, FFmpeg with libx264, and Arena's Python
dependencies. Set ARENA_CHROME to use a custom browser executable.
"""

from __future__ import annotations

import base64
from bisect import bisect_right
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
from urllib.request import ProxyHandler, build_opener


WIDTH, HEIGHT = 1600, 900


def _chrome():
    custom = os.environ.get("ARENA_CHROME")
    if custom:
        candidates = [custom]
    else:
        candidates = [
            "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ]
    for name in candidates:
        if path := shutil.which(name):
            return path
    raise RuntimeError("Chrome or Chromium is required; set ARENA_CHROME to its executable")


class _Page:
    def __init__(self, connection):
        self.connection = connection
        self.next_id = 0

    def call(self, method, **params):
        self.next_id += 1
        self.connection.send(json.dumps({"id": self.next_id, "method": method, "params": params}))
        while True:
            result = json.loads(self.connection.recv(timeout=60))
            if result.get("id") == self.next_id:
                if "error" in result:
                    raise RuntimeError(f"{method}: {result['error']['message']}")
                return result["result"]

    def evaluate(self, expression):
        response = self.call("Runtime.evaluate", expression=expression,
                             awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in response:
            detail = response["exceptionDetails"]
            raise RuntimeError(detail.get("exception", {}).get("description", detail["text"]))
        return response["result"].get("value")


@contextmanager
def _browser(html):
    from websockets.sync.client import connect

    with tempfile.TemporaryDirectory(prefix="arena-video-browser-") as temp:
        profile = Path(temp)
        with (profile / "chrome.log").open("w+b") as log:
            with subprocess.Popen([
                _chrome(), "--headless", f"--user-data-dir={profile}",
                "--remote-debugging-port=0", "--no-first-run", "--disable-background-networking",
                "--enable-unsafe-swiftshader", "--hide-scrollbars", "about:blank",
            ], stdout=subprocess.DEVNULL, stderr=log) as chrome:
                try:
                    address = profile / "DevToolsActivePort"
                    start = time.monotonic()
                    while not address.exists():
                        if chrome.poll() is not None or time.monotonic() - start > 15:
                            log.seek(0)
                            detail = log.read().decode(errors="replace").strip()
                            raise RuntimeError(f"Chrome did not start: {detail}")
                        time.sleep(.05)
                    port = int(address.read_text().splitlines()[0])
                    with build_opener(ProxyHandler({})).open(f"http://127.0.0.1:{port}/json/list",
                                                           timeout=5) as response:
                        targets = json.load(response)
                    url = next(target["webSocketDebuggerUrl"] for target in targets if target["type"] == "page")
                    # A local socket also works with versions of websockets that precede proxy support.
                    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                        sock.settimeout(None)
                        with connect(url, sock=sock, max_size=16 * 1024 * 1024,
                                     close_timeout=2) as connection:
                            page = _Page(connection)
                            page.call("Emulation.setDeviceMetricsOverride", width=WIDTH, height=HEIGHT,
                                      deviceScaleFactor=1, mobile=False)
                            page.call("Network.enable")
                            page.call("Network.setBlockedURLs", urls=["http://*", "https://*", "ws://*", "wss://*"])
                            page.call("Page.navigate", url=html.as_uri())
                            yield page
                finally:
                    if chrome.poll() is None:
                        chrome.terminate()
                        try:
                            chrome.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            chrome.kill()


_REPLAY_TIMES = """(async () => {
    const deadline = performance.now() + 45000;
    while (performance.now() < deadline) {
        const main = document.querySelector("main");
        if (main && !main.hidden) {
            const spatial = document.getElementById("spatial");
            if (!spatial || spatial.disabled)
                throw Error("This Arena replay does not contain a 3D scene.");
            const status = document.getElementById("scene-status");
            if (spatial.getAttribute("aria-pressed") !== "true")
                throw Error(status.textContent || "Chrome could not start the 3D replay.");
            const canvas = document.querySelector("#spatial-view .arena-canvas");
            if (status.hidden && canvas && canvas.clientWidth && canvas.clientHeight) {
                // Current exports publish their reader for packed motion. Earlier
                // pages embed a gzip-encoded JSON archive instead.
                let archive;
                if (window.readOfflineArchive) {
                    archive = await window.readOfflineArchive();
                } else {
                    const bytes = Uint8Array.from(atob(window.analysisArchive), c => c.charCodeAt(0));
                    const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream("gzip"));
                    archive = await new Response(stream).json();
                }
                await document.fonts.ready;
                return archive.frames.map(f => f.t);
            }
        } else if (location.protocol === "file:" && document.readyState === "complete" &&
                   !window.analysisArchive && !document.getElementById("offline-archive")) {
            throw Error("Expected a standalone Arena replay HTML.");
        }
        await new Promise(resolve => setTimeout(resolve, 50));
    }
    throw Error(document.getElementById("status")?.textContent || "3D replay did not load.");
})()"""


def _seek_value(times, instant):
    index = bisect_right(times, instant) - 1
    if index >= len(times) - 1:
        return index
    return index + (instant - times[index]) / (times[index + 1] - times[index])


def _encode(page, times, start, count, fps, ffmpeg, output, log):
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "image2pipe", "-framerate", str(fps), "-c:v", "mjpeg", "-i", "pipe:0",
        "-c:v", "libx264", "-preset", "fast", "-crf", "18", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart", str(output),
    ]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stderr=log) as encoder:
        try:
            for i in range(count):
                slider = _seek_value(times, start + i / fps)
                page.evaluate(f"""(() => {{
                    const seek = document.getElementById("seek");
                    seek.value = {slider!r};
                    seek.dispatchEvent(new Event("input", {{bubbles: true}}));
                    if (document.getElementById("spatial").getAttribute("aria-pressed") !== "true")
                        throw Error("The 3D replay stopped rendering.");
                }})()""")
                capture = page.call("Page.captureScreenshot", format="jpeg", quality=95, fromSurface=True)
                encoder.stdin.write(base64.b64decode(capture["data"]))
            encoder.stdin.close()
            status = encoder.wait()
        except BrokenPipeError:
            status = encoder.wait()
        except BaseException:
            encoder.kill()
            raise
        if status:
            log.seek(0)
            raise RuntimeError(f"FFmpeg failed: {log.read().decode(errors='replace').strip()}")


def export_video(html: Path, output: Path, *, start=0.0, end=None, fps=30) -> None:
    """Record match seconds [start, end) at fps, using the page's current 3D view.

    A start before the first recorded frame begins at that frame. A missing
    end uses the last recorded time. The recording uses the original UI and
    the nearest pose available to its time slider.
    """
    html = html.expanduser().resolve(strict=True)
    output = output.expanduser().resolve()
    if html == output or output.suffix.lower() != ".mp4":
        raise ValueError("Choose an MP4 output separate from the replay HTML")
    if not isinstance(fps, int) or isinstance(fps, bool) or fps < 1:
        raise ValueError("FPS must be a positive integer")
    if not math.isfinite(start) or start < 0 or (end is not None and
            (not math.isfinite(end) or end <= start)):
        raise ValueError("Use a nonnegative start and an end after start")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg with libx264 is required on PATH")
    with _browser(html) as page:
        times = page.evaluate(_REPLAY_TIMES)
        start = max(start, times[0])
        end = times[-1] if end is None else end
        if not start < end <= times[-1]:
            raise ValueError(f"Choose a nonempty clip inside {times[0]:g}–{times[-1]:g} s")
        count = max(1, math.ceil(round((end - start) * fps, 9)))
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".arena-video-", dir=output.parent) as temp:
            staged = Path(temp) / "staged.mp4"
            with tempfile.TemporaryFile() as log:
                _encode(page, times, start, count, fps, ffmpeg, staged, log)
            staged.replace(output)
