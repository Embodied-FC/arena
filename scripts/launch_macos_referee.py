#!/usr/bin/env python3
"""Launch the installed EFC Referee app's private workbench session."""
from __future__ import annotations

import argparse
import fcntl
import http.client
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path


REFEREE_URL = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/gc/#([A-Za-z0-9_-]{43})")
TIMEOUT = 75


def read_session(runtime: Path) -> str | None:
    try:
        url = (runtime / "session").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None
    match = REFEREE_URL.fullmatch(url)
    if match is None:
        return None
    port, token = match.groups()
    if int(port) > 65535:
        return None
    connection = http.client.HTTPConnection("127.0.0.1", int(port), timeout=1)
    try:
        connection.request("GET", "/api/gc/state", headers={"Authorization": f"Bearer {token}"})
        with connection.getresponse() as response:
            if response.status == 200:
                data = json.load(response)
                if isinstance(data, dict) and "state" in data:
                    return url
    except (OSError, http.client.HTTPException, ValueError):
        pass
    finally:
        connection.close()
    return None


def save_session(runtime: Path, url: str) -> None:
    with tempfile.NamedTemporaryFile(dir=runtime, delete=False, mode="w", encoding="ascii") as target:
        target.write(url + "\n")
    try:
        os.replace(target.name, runtime / "session")
    finally:
        Path(target.name).unlink(missing_ok=True)


def serve(root: Path, binary: Path, runtime: Path, startup_fd: int) -> int:
    command = [
        sys.executable, "-u", str(root / "scripts/pilot_console.py"),
        "--official-gc", "--gc-bin", str(binary), "--seats", "2", "--pitch", "stadium", "--3d",
        "--port", "0", "--no-spectator", "--record", str(runtime / "matches" / str(time.time_ns())),
    ]
    with (runtime / "workbench.log").open("w", encoding="utf-8", buffering=1) as log:
        try:
            proc = subprocess.Popen(command, cwd=root, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, errors="replace")
        except OSError as exc:
            print(f"Could not start the workbench: {exc}", file=log)
            return 1
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                # The CLI prints the authorized GC URL on this line. Consume it instead of logging it.
                key, _, value = line.partition(" ")
                if key == "referee":
                    url = value.strip()
                    if startup_fd >= 0 and REFEREE_URL.fullmatch(url):
                        save_session(runtime, url)
                        os.close(startup_fd)
                        startup_fd = -1
                else:
                    log.write(REFEREE_URL.sub(r"http://127.0.0.1:\1/gc/#<redacted>", line))
        finally:
            proc.stdout.close()
            if proc.poll() is None:
                proc.terminate()
            if startup_fd >= 0:
                os.close(startup_fd)
        return proc.wait()


def get_or_start_session(root: Path, binary: Path, runtime: Path) -> str:
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    runtime.chmod(0o700)
    with (runtime / "launch.lock").open("a") as lock, (runtime / "service.lock").open("a") as live:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            fcntl.flock(live, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            url = read_session(runtime)
            if url:
                return url
            raise RuntimeError(f"已有裁判服务正在运行，但尚未响应。日志：{runtime / 'workbench.log'}") from None
        (runtime / "session").unlink(missing_ok=True)
        proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), str(root), str(binary),
             "--runtime-dir", str(runtime), "--serve", str(lock.fileno()), str(live.fileno())],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, pass_fds=(lock.fileno(), live.fileno()),
        )
        try:
            deadline = time.monotonic() + TIMEOUT
            while proc.poll() is None and time.monotonic() < deadline:
                url = read_session(runtime)
                if url:
                    return url
                time.sleep(0.2)
        except BaseException:
            terminate_start(proc)
            raise
        terminate_start(proc)
    raise RuntimeError(f"裁判服务没有启动。日志：{runtime / 'workbench.log'}")


def terminate_start(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


def show_error(message: str, no_browser: bool) -> None:
    print(message, file=sys.stderr)
    if not no_browser:
        subprocess.run(["/usr/bin/osascript", "-e",
                        'display dialog (system attribute "EFC_ERROR") with title "EFC Referee 无法启动" '
                        'buttons {"好"} default button "好" with icon stop'],
                       env={**os.environ, "EFC_ERROR": message}, capture_output=True, check=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--runtime-dir", type=Path,
                        default=Path.home() / "Library/Application Support/EFC Referee/runtime")
    parser.add_argument("--no-browser", action="store_true", help="start and verify without opening the browser")
    parser.add_argument("--serve", type=int, nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    os.umask(0o077)
    if args.serve is not None:
        startup_fd, service_fd = args.serve
        try:
            return serve(args.root, args.binary, args.runtime_dir, startup_fd)
        finally:
            os.close(service_fd)
    try:
        if not (args.root / "scripts/pilot_console.py").is_file() or not os.access(args.binary, os.X_OK):
            raise RuntimeError("找不到 Arena 工作目录或裁判内核。请重新运行安装脚本。")
        url = get_or_start_session(args.root, args.binary, args.runtime_dir)
        if not args.no_browser:
            # The verified URL has no AppleScript metacharacters; stdin keeps its token out of argv.
            result = subprocess.run(["/usr/bin/osascript"], input=f'open location "{url}"\n',
                                    text=True, capture_output=True, check=False)
            if result.returncode:
                raise RuntimeError("无法打开默认浏览器。请再次打开 EFC Referee。")
        return 0
    except (OSError, RuntimeError) as exc:
        show_error(str(exc), args.no_browser)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
