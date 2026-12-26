"""Portable match drafts and the Arena desktop's local execution modes."""

from io import BytesIO
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
from tempfile import mkdtemp
from threading import Event, RLock, Thread
from unicodedata import category
from zipfile import ZipFile, ZipInfo

from fleet import verify_images
from fleet_network import local_docker_host
from match import (
    ROOT, MatchRunner, _body_ids, check_match_runtime, describe_match, match_options, resolve_robot_bodies,
    validate as validate_config,
)
from match_roster import BODY_ID, HARDWARE_FIELDS, LEGACY_BODY_ID
from seat_identity import issue
from efc_arena.core.robot.assets import discover
from efc_arena.server.analysis_assets import list_installed_analysis_assets, load_analysis_plugin, validate_analysis_config

MAX_FILE_BYTES = 64 * 1024
OPTIONAL_RULES = {"opening_team", "halves", "perception"}
ACTIVE = {"starting", "waiting", "running", "stopping"}
SEAT_ID = re.compile(r"(?:blue|red)_[1-5]")
CONTROL_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,31}")
ENDPOINT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
IMAGE_REF = re.compile(r"[a-z0-9][a-zA-Z0-9_.:/@-]{0,254}")
PROTOTYPE_KEYS = {"__proto__", "constructor", "prototype", "toString", "valueOf", "toLocaleString", "hasOwnProperty",
                  "propertyIsEnumerable", "isPrototypeOf", "__defineGetter__", "__defineSetter__", "__lookupGetter__",
                  "__lookupSetter__"}
REQUIRED = {"version", "name", "field", "duration_s", "referee_balance", "controllers", "robots"}


def unique_json_pairs(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("JSON 包含重复字段。")
    return result


def _plain_text(value, limit):
    return (isinstance(value, str) and len(value) <= limit and
            all(category(char) not in ("Cc", "Cs") for char in value))


def _match_field(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def portable_plan(data):
    """Validate the exchange format, including unfinished and Studio-only drafts."""
    if (not isinstance(data, dict) or not REQUIRED <= data.keys() or
            data.keys() - REQUIRED - OPTIONAL_RULES - {"sensors", "analysis"} or
            type(data["version"]) is not int or data["version"] != 2):
        raise ValueError("需要有效的 .efcmatch v2 文件。")
    name, duration = data["name"], data["duration_s"]
    if not _plain_text(name, 120):
        raise ValueError("请填写不超过 120 个字符的比赛名称。")
    if duration != "" and (type(duration) not in (int, float) or not -sys.float_info.max <= duration <= sys.float_info.max):
        raise ValueError("比赛时长须为有效数字。")
    if data["field"] not in HARDWARE_FIELDS or type(data["referee_balance"]) is not bool:
        raise ValueError("请选择有效的场地和裁判平衡设置。")
    if data.get("opening_team", "blue") not in ("blue", "red"):
        raise ValueError("首开球方须为蓝队或红队。")
    halves = data.get("halves", 1)
    if type(halves) is not int or halves not in (1, 2):
        raise ValueError("半场数须为 1 或 2。")
    if data.get("perception", "geometric") not in ("geometric", "vision"):
        raise ValueError("请选择几何感知或视觉感知。")
    if "sensors" in data:
        sensors = data["sensors"]
        if not isinstance(sensors, dict) or sensors.keys() - {"state_hz", "observation_hz", "rgbd_hz"}:
            raise ValueError("无效的传感器设置。")
        for field, hz in sensors.items():
            if (type(hz) not in (int, float) or not 0 < hz <= sys.float_info.max or
                    (field == "rgbd_hz" and hz < 0.25)):
                raise ValueError(f"无效的传感器频率：{field}。")
    controllers = data["controllers"]
    if not isinstance(controllers, dict):
        raise ValueError("无效的控制器列表。")
    for key, control in controllers.items():
        if not _match_field(key, CONTROL_ID) or key in PROTOTYPE_KEYS or not isinstance(control, dict):
            raise ValueError("无效的控制器 ID 或设置。")
        kind = control.get("type")
        if kind == "image" and control.keys() == {"type", "image"} and _match_field(control["image"], IMAGE_REF):
            continue
        if (kind == "project" and control.keys() == {"type", "path"} and _plain_text(control["path"], MAX_FILE_BYTES)
                and control["path"].strip()):
            continue
        if kind == "endpoint" and control.keys() == {"type", "endpoint"} and _match_field(control["endpoint"], ENDPOINT_ID):
            continue
        if kind == "reference" and control.keys() == {"type"}:
            continue
        raise ValueError(f"控制器 {key} 的格式无效。")
    robots = data["robots"]
    if not isinstance(robots, list) or len(robots) > 10:
        raise ValueError("每队最多五台机器人。")
    seats = set()
    for row in robots:
        if not isinstance(row, dict) or not {"id", "controller"} <= row.keys() <= {"id", "controller", "body"}:
            raise ValueError("无效的机器人席位。")
        seat, controller = row["id"], row["controller"]
        if not _match_field(seat, SEAT_ID) or seat in seats:
            raise ValueError("机器人席位无效或重复。")
        if not isinstance(controller, str) or (controller and controller not in controllers):
            raise ValueError(f"{seat}：控制器绑定不存在。")
        if "body" in row and (not _match_field(row["body"], BODY_ID) or any(len(p) > 64 for p in row["body"].split("/"))):
            raise ValueError(f"{seat}：机体标识须包含机型和版本。")
        seats.add(seat)
    for seat in seats:
        if seat[-1] != "1" and (seat[:-1] + str(int(seat[-1]) - 1)) not in seats:
            raise ValueError("同队席位须从 1 连续编号。")
    if "analysis" in data:
        data = {**data, "analysis": validate_analysis_config(data["analysis"], seats)}
    return data


def arena_config(plan):
    data = {key: plan[key] for key in {"field", "duration_s", "referee_balance", "sensors", "analysis"} | OPTIONAL_RULES
            if key in plan}
    return validate_config({"version": 3, **data,
                            "roster": {row["id"]: row.get("body", LEGACY_BODY_ID) for row in plan["robots"]}})


def parse_file(text, filename):
    if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_FILE_BYTES or not _plain_text(filename, 255):
        raise ValueError("比赛文件须不超过 64 KiB。")
    if filename.lower().endswith(".efcmatch"):
        try:
            data = json.loads(text, object_pairs_hook=unique_json_pairs)
        except json.JSONDecodeError as exc:
            raise ValueError(".efcmatch 不是有效的 JSON。") from exc
        return {"plan": portable_plan(data), "mode": "docker"}
    if not filename.lower().endswith((".yaml", ".yml")):
        raise ValueError("请选择 .efcmatch 或 Arena 比赛 YAML。")
    config = MatchRunner.parse(text)
    name = Path(filename).stem[:120] or "外接比赛"
    plan = dict(version=2, name=name, controllers={}, robots=[
        {"id": seat, "controller": "", "body": body} for seat, body in _body_ids(config).items()])
    for key in {"field", "duration_s", "referee_balance", "sensors", "analysis"} | OPTIONAL_RULES:
        if key in config:
            plan[key] = config[key]
    return {"plan": plan, "mode": "external", "notice": (
        "已导入比赛配置。外接比赛使用本场签发的逐席双向 TLS 凭据。" if config["version"] < 3 else "已导入比赛配置。")}


def docker_health():
    binary = shutil.which("docker")
    if binary is None:
        return {"state": "missing"}
    try:
        check = subprocess.run([binary, "--host", local_docker_host(), "info", "--format", "{{.OSType}}"],
                               capture_output=True, timeout=5)
    except ValueError:
        return {"state": "remote"}
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return {"state": "offline"}
    if check.returncode or not check.stdout.strip():
        return {"state": "offline"}
    return {"state": "ready" if check.stdout.strip() == b"linux" else "unsupported"}


def _resolve_images(plan):
    references = {}
    for row in plan["robots"]:
        control = plan["controllers"].get(row["controller"])
        if not control or control["type"] != "image":
            raise ValueError(f"{row['id']}：请选择本机 Docker 镜像。")
        references[row["id"]] = control["image"]
    state = docker_health()["state"]
    if state != "ready":
        raise RuntimeError({
            "missing": "未找到 Docker。请安装并启动本机 Docker。",
            "offline": "无法连接 Docker。请启动本机 Docker 或检查当前用户的访问权限。",
            "remote": "请选择本机 Docker 引擎。",
            "unsupported": "请将 Docker Desktop 切换到 Linux 容器模式。",
        }[state])
    return {"schema": 1, "robots": verify_images(references), "network": {}}


class DesktopComposer:
    def __init__(self, folder, **host_options):
        self.folder = Path(folder).resolve()
        self._host_options = host_options
        self._lock = RLock()
        self._closed = Event()
        self._runner = None
        self._launch = None
        self._identity = None
        self._replay_token = None
        self._cancelled = False

    def assets(self):
        registry = discover(ROOT)
        bodies = []
        for key in registry.keys:
            try:
                bodies.append({"key": key, "name": registry.get(key).display_name})
            except (OSError, ValueError):
                continue
        return {"bodies": bodies, "defaultBody": LEGACY_BODY_ID, "analysisAssets": list_installed_analysis_assets(ROOT),
                "platform": sys.platform}

    def preflight(self, plan, mode):
        if mode not in ("docker", "external"):
            raise ValueError("请选择容器或外接启动。")
        plan = portable_plan(plan)
        if not plan["name"].strip():
            raise ValueError("请填写比赛名称。")
        config = arena_config(plan)
        resolve_robot_bodies(ROOT, config["roster"])
        check_match_runtime(config)
        if "analysis" in config:
            load_analysis_plugin(ROOT, config["analysis"], config["roster"])
        return config, _resolve_images(plan) if mode == "docker" else None

    def inspect(self, plan, seat):
        if not _match_field(seat, SEAT_ID):
            raise ValueError("无效的机器人席位。")
        config = arena_config(portable_plan(plan))
        result = describe_match(ROOT, match_options(config))
        if seat not in result:
            raise ValueError("Arena 未返回此席位的设备配置。")
        return result[seat]

    def start(self, plan, mode):
        with self._lock:
            self._can_start()
        config, fleet = self.preflight(plan, mode)
        with self._lock:
            self._can_start()
            self.folder.mkdir(mode=0o700, exist_ok=True, parents=True)
            identity = None
            if mode == "external":
                if os.name == "nt":
                    from efc_arena.private_paths import private_mkdir

                    identity = self.folder / (".external-" + secrets.token_hex(16))
                    private_mkdir(identity)
                else:
                    identity = Path(mkdtemp(dir=self.folder, prefix=".external-"))
            try:
                identity_dir = identity / "identity" if identity else None
                if identity_dir:
                    try:
                        issue(identity_dir, config["roster"])
                    except subprocess.TimeoutExpired as exc:
                        raise RuntimeError("签发外接席位凭据超时。") from exc
                runner = MatchRunner(self.folder, **(self._host_options if identity else {}), identity_dir=identity_dir)
                runner.start(config, **({"fleet_plan": fleet} if fleet is not None else {}))
            except BaseException:
                if identity:
                    self._clear_identity(identity)
                raise
            self._runner = runner
            self._launch = {"plan": plan, "mode": mode, "id": secrets.token_urlsafe(12)}
            self._identity = identity
            self._replay_token = secrets.token_urlsafe(24)
            self._cancelled = False
            if identity:
                Thread(target=self._clear_after_match, args=(runner, identity), daemon=True,
                       name="external-seat-cleanup").start()

    def _can_start(self):
        if self._closed.is_set():
            raise RuntimeError("Arena 启动器正在关闭。")
        if self._runner and self._runner.snapshot()["state"] in ACTIVE:
            raise RuntimeError("请先停止正在运行的比赛。")
        if self._identity:
            self._clear_identity(self._identity)
            self._identity = None

    @staticmethod
    def _clear_identity(identity):
        if identity.exists():
            shutil.rmtree(identity)

    def _clear_after_match(self, runner, identity):
        while not self._closed.wait(.3):
            if runner.snapshot()["state"] not in ACTIVE:
                with self._lock:
                    if self._identity is identity:
                        self._identity = None
                    self._clear_identity(identity)
                return

    def stop(self):
        with self._lock:
            if self._runner and self._runner.snapshot()["state"] in ACTIVE:
                self._cancelled = True
                self._runner.stop()

    def close(self):
        with self._lock:
            self._closed.set()
            if self._runner:
                self._runner.close()
            if self._identity:
                self._clear_identity(self._identity)
                self._identity = None

    def snapshot(self):
        with self._lock:
            if not self._runner:
                return {"state": "idle"}
            view = self._runner.snapshot()
            replay = self._replay_file(view)
            if view["state"] == "idle":
                view["state"] = "stopped" if self._cancelled else "finished"
            elif view["state"] == "starting" and view["endpoints"]:
                view["state"] = "waiting"
            external_ready = (self._identity is not None and view["state"] in {"starting", "waiting", "running"})
            fields = ("state", "robots", "url", "error", "replay_error", "gc_targets")
            return {**{field: view[field] for field in fields if field in view}, "launch": self._launch,
                    "endpoints": view["endpoints"] if external_ready else {}, "externalReady": external_ready,
                    "replay": f"/replay/{self._replay_token}" if replay else None, "hasOutput": bool(view["run_dir"])}

    def _replay_file(self, view):
        if view["state"] != "idle" or not view["run_dir"]:
            return None
        path = Path(view["run_dir"]) / "replay.html"
        return path if path.is_file() and path.stat().st_size else None

    def replay_file(self, token):
        with self._lock:
            if self._runner is not None and secrets.compare_digest(token, self._replay_token):
                return self._replay_file(self._runner.snapshot())
        return None

    def output(self):
        with self._lock:
            path = (self._runner.snapshot() if self._runner else {}).get("run_dir")
            if not path:
                raise ValueError("此场比赛尚无输出。")
            rows = []
            names = ["host.log", "gc.log", "export.log"]
            names.extend(str(log.relative_to(path)) for log in sorted((Path(path) / "docker-logs").glob("*.log"))[:11])
            for name in names:
                log = Path(path) / name
                if log.is_file():
                    with log.open("rb") as stream:
                        stream.seek(max(0, log.stat().st_size - 24 * 1024))
                        rows.append(f"=== {name} ===\n{stream.read(24 * 1024).decode(errors='replace')}")
            return "\n\n".join(rows) or "正在等待比赛进程输出。"

    def seat_bundle(self, seat):
        if not _match_field(seat, SEAT_ID):
            raise ValueError("无效的机器人席位。")
        with self._lock:
            if self._identity is None or not self._runner:
                raise ValueError("当前没有外接席位凭据。")
            view = self._runner.snapshot()
            published = view["endpoints"].get(seat)
            if not published or not view["run_dir"] or view["state"] not in {"starting", "waiting", "running"}:
                raise ValueError("此席位目前无法接入。")
            endpoints = Path(view["run_dir"]) / "match" / "hardware_endpoints.json"
            try:
                row = json.loads(endpoints.read_bytes())[seat]
                if row["transport"] != "mtls" or any(row[key] != published[key] for key in ("host", "port")):
                    raise ValueError("外接端点未匹配当前席位。")
            except (KeyError, OSError, TypeError, ValueError) as exc:
                raise ValueError("暂时无法读取此席位的设备配置。") from exc
            plan = self._launch["plan"]
            endpoint = {**row, "robot_id": seat, "server_name": "arena.local", "gc_port": published["gc_port"],
                        "gc_bind": "0.0.0.0", "gc_targets": view["gc_targets"], "pitch": plan["field"],
                        "team_size": sum(robot["id"].split("_")[0] == seat.split("_")[0] for robot in plan["robots"])}
            folder = self._identity / "identity" / "clients" / seat
            bundle = BytesIO()
            with ZipFile(bundle, "w") as archive:
                for name, contents in [(name, (folder / name).read_bytes()) for name in ("ca.pem", "cert.pem", "key.pem")] + [
                    ("endpoint.json", json.dumps(endpoint, indent=2).encode() + b"\n")]:
                    member = ZipInfo(name)
                    member.external_attr = 0o100600 << 16
                    archive.writestr(member, contents)
        return bundle.getvalue()
