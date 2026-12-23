"""Local-only boundary between the Arena workbench and Studio's Walk Starter."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from secrets import token_hex
import signal
import subprocess
from threading import Lock, Thread


_ROUTE = "/api/academy"
_ACTIONS = frozenset({"train", "evaluate", "adopt", "tryout", "open-studio"})
_OPENERS = (
    Path("/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code"),
    Path("/usr/local/bin/code"),
    Path("/usr/bin/code"),
)
_PROJECT = {
    "name": "Walk Starter", "task": "T2 Walk", "mode": "walk_residual",
    "base_policy": "T2 已发布步态", "steps": 4096, "episodes": 20, "seconds": 5,
}
_RUN_ID = re.compile(r"academy-\d{8}T\d{12}Z-[a-f0-9]{8}")
_MAX_RECEIPT = 256 * 1024


def _receipt(data: bytes) -> dict:
    if len(data) > _MAX_RECEIPT:
        raise ValueError("Studio 返回的运行记录过大")
    result = json.loads(data)
    if (not isinstance(result, dict) or not isinstance(result.get("id"), str) or
            not _RUN_ID.fullmatch(result["id"]) or not isinstance(result.get("train"), dict) or
            any(key not in result or (result[key] is not None and not isinstance(result[key], dict))
                for key in ("evaluation", "adoption", "tryout"))):
        raise ValueError("Studio 返回了无效的运行记录")
    return result


class AcademyBridge:
    """Own at most one local Studio process; never run a browser-provided command."""

    def __init__(self, arena_root: Path) -> None:
        self.arena_root = arena_root.resolve()
        self.starter = self.arena_root.parent / "Walk-Starter"
        self.tactics = self.arena_root.parent / "starter-team"
        self.lab = self.arena_root.parent / "studio" / "lab"
        self.python = self.lab / ".venv" / "bin" / "python"
        self._lock = Lock()
        self._history: list[dict] = []
        self._run = self._restore_run()
        self._active: dict | None = None
        self._last: dict | None = None
        self._worker: Thread | None = None
        self._process: subprocess.Popen | None = None
        self._closed = False

    def _remember(self, run: dict) -> None:
        lab = (run["evaluation"] or {}).get("lab")
        if not isinstance(lab, dict):
            return
        trial = run["tryout"] or {}
        row = {"id": run["id"], "success": lab.get("success_rate"), "falls": lab.get("fall_rate"),
               "distance": trial.get("forward_displacement_m"), "seconds": trial.get("sim_time_s")}
        self._history = [row] + [item for item in self._history if item["id"] != row["id"]][:7]

    def _restore_run(self) -> dict | None:
        dirs = [self.starter, self.starter / "runs", self.starter / "runs" / "academy"]
        if any(not path.is_dir() or path.is_symlink() for path in dirs):
            return None
        latest = None
        try:
            for folder in sorted(dirs[-1].iterdir(), reverse=True):
                if folder.is_symlink() or not _RUN_ID.fullmatch(folder.name):
                    continue
                path = folder / "status.json"
                try:
                    if path.is_symlink() or not path.is_file():
                        continue
                    with path.open("rb") as receipt:
                        result = _receipt(receipt.read(_MAX_RECEIPT + 1))
                    if result["id"] == folder.name:
                        if latest is None:
                            latest = result
                        self._remember(result)
                        if len(self._history) == 8:
                            break
                except (OSError, ValueError):
                    continue
        except OSError:
            pass
        self._history.reverse()
        return latest

    def _dependency_message(self) -> str | None:
        for folder in (self.starter, self.starter / "tasks"):
            if folder.is_symlink() or not folder.is_dir():
                return "找不到本机 Walk Starter 课程项目。"
        for path in (self.starter / "efc.yaml", self.starter / "tasks" / "walk.py"):
            if path.is_symlink() or not path.is_file():
                return "Walk Starter 缺少项目清单或 T2 行走任务。"
        if not os.access(self.python, os.X_OK) or not (self.lab / "efc_lab" / "academy.py").is_file():
            return "请先准备同级 EFC Studio 的 Lab Python 环境。"
        return None

    def _studio_command(self) -> tuple[str, ...] | None:
        project = self.tactics / "efc.yaml"
        if self.tactics.is_symlink() or project.is_symlink() or not project.is_file():
            return None
        for path in _OPENERS:
            if path.is_file() and os.access(path, os.X_OK):
                return (str(path), "--new-window", str(self.tactics))
        return None

    def _snapshot(self) -> dict:
        message = self._dependency_message()
        studio = self._studio_command() is not None
        return {
            "available": message is None, "message": message, "project": _PROJECT,
            "studio": {"available": studio, "label": "EFC Starter Team",
                       "message": None if studio else "找不到本机 EFC Starter Team 或 VS Code。"},
            "busy": self._active is not None, "active": self._active,
            "last": self._last, "run": self._run, "history": self._history,
        }

    def status(self) -> dict:
        with self._lock:
            return self._snapshot()

    def _start(self, action: str) -> tuple[int, dict]:
        with self._lock:
            if self._closed:
                return 503, {"error": "Academy 服务正在关闭。"}
            if self._active is not None:
                return 409, {"error": "请等待当前 Academy 操作结束。"}
            if action == "open-studio":
                command = self._studio_command()
                if command is None:
                    return 503, {"error": "找不到本机 EFC Starter Team 或 VS Code。"}
                cwd = self.tactics
            else:
                message = self._dependency_message()
                if message:
                    return 503, {"error": message}
                cwd = self.starter
                command = (str(self.python), "-I", "-m", "efc_lab.academy", action,
                           "--arena-root", str(self.arena_root))
                if action != "train":
                    if self._run is None:
                        return 409, {"error": "请先完成一次训练。"}
                    if action == "adopt" and self._run["evaluation"] is None:
                        return 409, {"error": "请先完成评估。"}
                    if action == "adopt" and self._run["adoption"] is not None:
                        return 409, {"error": "这次训练已装配到自己的球队。"}
                    if action == "tryout" and self._run["adoption"] is None:
                        return 409, {"error": "请先采用这次训练的技能。"}
                    command += ("--run-id", self._run["id"])
            request = {"id": token_hex(8), "action": action}
            self._active = request
            self._worker = Thread(target=self._execute, args=(request, command, cwd),
                                  daemon=True, name="academy-studio")
            self._worker.start()
            return 202, self._snapshot()

    def _execute(self, request: dict, command: tuple[str, ...], cwd: Path) -> None:
        action = request["action"]
        result, error = None, None
        # Launch Studio from its own installed environment, leaving Arena's
        # environment, Python paths, ML switches and command search untouched.
        env = {key: os.environ[key] for key in ("HOME", "USER", "LANG", "TMPDIR",
                                               "DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR",
                                               "DBUS_SESSION_BUS_ADDRESS") if key in os.environ}
        env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
        try:
            with self._lock:
                if self._closed:
                    return
                process = self._process = subprocess.Popen(
                    command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                )
            try:
                stdout, stderr = process.communicate(timeout={"train": 180, "open-studio": 20}.get(action, 90))
            except subprocess.TimeoutExpired:
                self._signal(process, signal.SIGKILL)
                process.communicate()
                raise RuntimeError("Studio 操作超时，请在 Studio 检查课程环境。") from None
            if process.returncode:
                lines = stderr.decode(errors="replace").strip().splitlines()
                raise RuntimeError(lines[-1][:300] if lines else f"Studio 进程退出 ({process.returncode})")
            if action != "open-studio":
                result = _receipt(stdout)
        except (OSError, RuntimeError, ValueError) as exc:
            error = str(exc)
        finally:
            with self._lock:
                if result is not None:
                    self._run = result
                    self._remember(result)
                self._last = {**request, "state": "failed" if error else "succeeded", "message": error}
                self._active = self._process = None

    @staticmethod
    def _signal(process: subprocess.Popen, sig: int) -> None:
        if process.poll() is None:
            try:
                os.killpg(process.pid, sig)
            except ProcessLookupError:
                pass

    def close(self) -> None:
        with self._lock:
            self._closed = True
            worker, process = self._worker, self._process
        if process is not None:
            self._signal(process, signal.SIGTERM)
        if worker is not None:
            worker.join(timeout=1)
            if worker.is_alive() and process is not None:
                self._signal(process, signal.SIGKILL)
                worker.join(timeout=1)

    @staticmethod
    def _respond(handler, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Content-Type-Options", "nosniff")
        if handler.close_connection:
            handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(body)

    def handle(self, handler) -> bool:
        if handler.path != _ROUTE and not handler.path.startswith((_ROUTE + "/", _ROUTE + "?")):
            return False
        headers = handler.headers
        hosts = headers.get_all("Host", [])
        origins = headers.get_all("Origin", [])
        sites = headers.get_all("Sec-Fetch-Site", [])
        port = handler.server.server_port
        acceptable = (f"127.0.0.1:{port}", f"localhost:{port}")
        write = handler.command == "POST"
        # The actual socket peer and bind address must both be local. The
        # exact Host check also blocks a DNS name that resolves to loopback.
        if (handler.client_address[0] != "127.0.0.1" or
                handler.server.server_address[0] != "127.0.0.1" or
                len(hosts) != 1 or hosts[0] not in acceptable or
                ((write or origins) and origins != [f"http://{hosts[0]}"]) or
                (sites and sites != ["same-origin"])):
            handler.close_connection = True
            self._respond(handler, 403, {"error": "Academy 仅接受当前本机页面的请求。"})
            return True
        if handler.command == "GET" and handler.path == _ROUTE:
            self._respond(handler, 200, self.status())
            return True
        action = handler.path.removeprefix(_ROUTE + "/")
        if not write or action not in _ACTIONS:
            handler.close_connection = True
            self._respond(handler, 404, {"error": "未知的 Academy 操作。"})
            return True
        lengths = headers.get_all("Content-Length", [])
        if (headers.get_all("Content-Type", []) != ["application/json"] or
                headers.get_all("Transfer-Encoding") or len(lengths) != 1 or
                not re.fullmatch(r"[1-9]\d?", lengths[0]) or int(lengths[0]) > 32):
            handler.close_connection = True
            self._respond(handler, 422, {"error": "Academy 操作只接受空 JSON 对象。"})
            return True
        handler.connection.settimeout(3)
        try:
            length = int(lengths[0])
            raw = handler.rfile.read(length)
            valid = len(raw) == length and json.loads(raw) == {}
        except (OSError, ValueError):
            valid = False
        finally:
            handler.connection.settimeout(None)
        if not valid:
            handler.close_connection = True
            self._respond(handler, 422, {"error": "Academy 操作只接受空 JSON 对象。"})
            return True
        status, payload = self._start(action)
        self._respond(handler, status, payload)
        return True
