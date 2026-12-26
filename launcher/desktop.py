"""Serve Arena's advanced match launcher on an authenticated loopback endpoint."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
from threading import Event
from urllib.parse import urlsplit

WEB = Path(__file__).resolve().parents[1] / "efc_arena/web"
ASSETS = {"/": WEB / "launcher/index.html", "/mark.svg": WEB / "ui/mark.svg"}
for name in ("composer.css", "composer.js", "device.css", "device.js", "launcher.js"):
    ASSETS["/" + name] = WEB / "launcher" / name
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
       "base-uri 'none'; form-action 'none'; object-src 'none'; frame-ancestors 'none'")


class LauncherHandler(BaseHTTPRequestHandler):
    def _local(self):
        return (self.client_address[0] == "127.0.0.1" and
                self.headers.get_all("Host") == [f"127.0.0.1:{self.server.server_port}"])

    def do_GET(self):
        if not self._local():
            return self.send_error(403)
        route = urlsplit(self.path).path
        if route == "/healthz":
            return self._json(200, {"launcher": "arena-composer"})
        if route.startswith("/api/launcher/"):
            return self._api(route.removeprefix("/api/launcher/"))
        if re.fullmatch(r"/replay/[A-Za-z0-9_-]{32}", route):
            path = self.server.composer.replay_file(route.rsplit("/", 1)[-1])
            if path is None:
                return self.send_error(404)
            with path.open("rb") as stream:
                self._headers(200, os.fstat(stream.fileno()).st_size, "text/html; charset=utf-8")
                shutil.copyfileobj(stream, self.wfile)
            return
        asset = ASSETS.get(route)
        if asset is None:
            return self.send_error(404)
        if not asset.is_file():
            return self.send_error(503, f"Missing launcher asset: {asset.name}")
        mime = mimetypes.guess_type(asset.name)[0] or "application/octet-stream"
        self._send(200, asset.read_bytes(), mime + ("; charset=utf-8" if asset.suffix != ".svg" else ""), csp=CSP)

    def do_POST(self):
        route = urlsplit(self.path).path
        if not route.startswith("/api/launcher/"):
            return self._json(404, {"error": "not_found"})
        self._api(route.removeprefix("/api/launcher/"))

    def log_request(self, code="-", size="-"):
        # Capability URLs are never logged. Normal polling does not need logs.
        if str(code) not in {"200", "202"} and not self.path.startswith("/replay/"):
            super().log_request(code, size)

    def _headers(self, code, length, mime, *, csp=None):
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        if csp:
            self.send_header("Content-Security-Policy", csp)
        self.end_headers()

    def _send(self, code, body, mime, *, csp=None):
        self._headers(code, len(body), mime, csp=csp)
        self.wfile.write(body)

    def _json(self, status, data):
        self._send(status, json.dumps(data, ensure_ascii=True, allow_nan=False).encode(), "application/json")

    def _read_json(self):
        from desktop_composer import unique_json_pairs

        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,7}", lengths[0]):
            raise ValueError("无效的请求长度。")
        length = int(lengths[0])
        if self.headers.get_content_type() != "application/json" or not 0 < length <= 160 * 1024:
            raise ValueError("请求太大或格式无效。")
        self.connection.settimeout(3.0)
        payload = json.loads(self.rfile.read(length), object_pairs_hook=unique_json_pairs)
        if not isinstance(payload, dict):
            raise ValueError("无效的比赛请求。")
        return payload

    def _api(self, action):
        from desktop_composer import arena_config, docker_health, parse_file, portable_plan
        from match import MatchRunner

        secrets_received = self.headers.get_all("X-Arena-Launcher", [])
        origins = self.headers.get_all("Origin", [])
        write = self.command == "POST"
        if (not self._local() or (origins or write) and origins != [f"http://127.0.0.1:{self.server.server_port}"]
                or self.headers.get("Sec-Fetch-Site") not in (None, "same-origin")
                or len(secrets_received) != 1 or not secrets.compare_digest(secrets_received[0].encode(), self.server.token)):
            return self._json(403, {"error": "请通过 Arena 桌面入口重新打开启动器。"})
        composer = self.server.composer
        try:
            if not write:
                if action == "state":
                    return self._json(200, composer.snapshot())
                if action == "assets":
                    return self._json(200, composer.assets())
                if action == "docker":
                    return self._json(200, docker_health())
                if action == "output":
                    return self._send(200, composer.output().encode(), "text/plain; charset=utf-8")
                return self._json(404, {"error": "not_found"})
            data = self._read_json()
            if action == "import" and data.keys() == {"text", "filename"}:
                return self._json(200, parse_file(data["text"], data["filename"]))
            if action in ("file", "yaml") and data.keys() == {"plan"}:
                plan = portable_plan(data["plan"])
                if action == "file":
                    return self._json(200, {"text": json.dumps(plan, ensure_ascii=False, indent=2, allow_nan=False) + "\n"})
                return self._json(200, {"text": MatchRunner.export(arena_config(plan))})
            if action == "inspect" and data.keys() == {"plan", "seat"}:
                return self._json(200, composer.inspect(data["plan"], data["seat"]))
            if action == "validate" and data.keys() == {"plan", "mode"}:
                composer.preflight(data["plan"], data["mode"])
                return self._json(200, {"notice": "配置校验通过。机器人就绪状态会在启动后确认。"})
            if action == "start" and data.keys() == {"plan", "mode"}:
                composer.start(data["plan"], data["mode"])
            elif action == "stop" and not data:
                composer.stop()
            elif action == "credentials" and data.keys() == {"seat"}:
                return self._send(200, composer.seat_bundle(data["seat"]), "application/zip")
            else:
                raise ValueError("无效的比赛请求。")
            return self._json(202, composer.snapshot())
        except (ValueError, RecursionError, TypeError) as exc:
            self._json(400, {"error": str(exc) or "比赛配置无效。"})
        except (OSError, RuntimeError) as exc:
            self._json(409, {"error": str(exc)})


def main():
    from desktop_composer import DesktopComposer

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-id")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--hardware-bind")
    parser.add_argument("--gc-target", action="append")
    parser.add_argument("--gc-team-interface", action="append", metavar="TEAM_ID=IP")
    args = parser.parse_args()
    ready = Path(os.environ["EFC_SERVER_READY"]) if args.server_id else None
    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    with ThreadingHTTPServer(("127.0.0.1", args.port), LauncherHandler) as server:
        folder = ready.parent if ready else Path(os.environ.get("ROBOCUP_RUN_DIR") or WEB.parents[1] / "logs")
        server.composer = DesktopComposer(folder, hardware_bind=args.hardware_bind, gc_targets=args.gc_target,
                                         team_interfaces=args.gc_team_interface)
        server.timeout = 0.25
        token = secrets.token_urlsafe(32)
        server.token = token.encode()
        url = f"http://127.0.0.1:{server.server_port}/#{token}"
        print(url if not ready else url.split("#", 1)[0], flush=True)
        if ready:
            pending = ready.with_suffix(f".{token}.tmp")
            with os.fdopen(os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
                stream.write(f"{args.server_id} {url}\n")
            pending.replace(ready)
        try:
            while not stop.is_set():
                server.handle_request()
        finally:
            server.composer.close()
            if ready:
                ready.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
