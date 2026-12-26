"""Single Arena match entry point for desktop, command line and League."""
import argparse
import http.client
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import tempfile
from threading import Event, Lock, Thread
import time
from urllib.parse import urlsplit

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fleet import Fleet, FleetCleanupError, verify_images
from match_control_client import MatchControl, MatchRequestError
from match_roster import (
    HARDWARE_FIELDS, LEGACY_BODY_ID, LEGACY_PRESETS, hardware_body_roster, hardware_seats, resolve_robot_bodies,
)
from hardware_match import describe_match, validate_replay_options

from efc_arena.server.analysis_assets import ANALYSIS_LIBRARY_ENV, load_analysis_plugin, validate_analysis_config
from efc_arena.core.contracts.control import validate_command_cadence

ROBOT_IDS = tuple(robot_id for robot_id, _, _ in hardware_seats(5, 5))
STARTUP_TIMEOUT = 185


class MatchLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep)
        if len(mapping) != len(node.value):
            raise ValueError("Duplicate YAML keys in match configuration")
        return mapping


def validate(data):
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] not in (1, 2, 3):
        raise ValueError("Expected match version: 1, 2 or 3")
    version = data["version"]
    fields = ("version", "duration_s", "field", "referee_balance")
    if version < 3:
        fields = (fields[0], "preset", *fields[1:])
    if version >= 2:
        fields = (*fields, "roster")
        fields += tuple(key for key in ("opening_team", "halves", "perception") if key in data)
        if "sensors" in data:
            fields = (*fields, "sensors")
            sensors = data["sensors"]
            if not isinstance(sensors, dict) or sensors.keys() - {"state_hz", "observation_hz", "rgbd_hz"}:
                raise ValueError("Expected sensors with only state_hz, observation_hz or rgbd_hz")
            for name, hz in sensors.items():
                if type(hz) not in (float, int) or not 0 < hz <= sys.float_info.max:
                    raise ValueError(f"sensors.{name} must be finite and positive")
                if name == "rgbd_hz" and hz < 0.25:
                    raise ValueError("sensors.rgbd_hz must be at least 0.25 Hz")
    if "analysis" in data:
        fields = (*fields, "analysis")
    if data.keys() != set(fields):
        raise ValueError("Expected match fields: " + ", ".join(fields))
    if version in LEGACY_PRESETS:
        preset = LEGACY_PRESETS[version]
        if data["preset"] != preset:
            raise ValueError(f"Expected preset: {preset}")
    if type(data["duration_s"]) is not int or not 1 <= data["duration_s"] <= 32767:
        raise ValueError("Expected duration_s between 1 and 32767 seconds")
    if data["field"] not in HARDWARE_FIELDS:
        raise ValueError("Expected field: " + " or ".join(HARDWARE_FIELDS))
    if type(data["referee_balance"]) is not bool:
        raise ValueError("Expected referee_balance: true or false")
    if "halves" in data and (type(data["halves"]) is not int or data["halves"] not in (1, 2)):
        raise ValueError("Expected halves: 1 or 2; duration_s is per half")
    if data.get("opening_team", "blue") not in ("blue", "red"):
        raise ValueError("Expected opening_team: blue or red")
    if data.get("perception", "geometric") not in ("geometric", "vision"):
        raise ValueError("Expected perception: geometric or vision")
    sensors = data.get("sensors", {})
    if data.get("perception") == "vision" and ("rgbd_hz" not in sensors or "observation_hz" in sensors):
        raise ValueError("vision requires sensors.rgbd_hz and forbids sensors.observation_hz")
    validate_command_cadence(sensors.get("state_hz", 100), referee_balance=data["referee_balance"])
    config = {key: data[key] for key in fields}
    if version == 2:
        roster = data["roster"]
        if not isinstance(roster, dict) or set(roster) != {"blue", "red"}:
            raise ValueError("Expected roster with blue and red player counts")
        hardware_seats(roster["blue"], roster["red"])
        config["roster"] = {side: roster[side] for side in ("blue", "red")}
    elif version == 3:
        seats, _, _ = hardware_body_roster(data["roster"])
        config["roster"] = {name: data["roster"][name] for name, _, _ in seats}
    if version >= 2:
        sides = {name.split("_", 1)[0] for name in _body_ids(config)}
        if "opening_team" in config and config["opening_team"] not in sides:
            raise ValueError("opening_team must have a player in this match")
        if config.get("halves") == 2 and len(sides) != 2:
            raise ValueError("Two halves require players on both sides")
    if "analysis" in config:
        config["analysis"] = validate_analysis_config(config["analysis"], _body_ids(config))
    return config


def _body_ids(config):
    if config["version"] == 1:
        return dict.fromkeys(ROBOT_IDS, LEGACY_BODY_ID)
    if config["version"] == 3:
        return config["roster"]
    seats = hardware_seats(config["roster"]["blue"], config["roster"]["red"])
    return dict.fromkeys((robot_id for robot_id, _, _ in seats), LEGACY_BODY_ID)


def match_options(config):
    """One physical configuration for both offline inspection and the match process."""
    options = ["--duration", str(config["duration_s"]), "--field", config["field"]]
    if config["referee_balance"]:
        options.append("--referee-balance")
    if "opening_team" in config:
        options.extend(["--opening-team", "1" if config["opening_team"] == "blue" else "2"])
    if "halves" in config:
        options.extend(["--halves", str(config["halves"])])
    if "perception" in config:
        options.extend(["--perception", config["perception"]])
    if config["version"] == 2:
        options.extend(["--blue-players", str(config["roster"]["blue"]),
                        "--red-players", str(config["roster"]["red"])])
    elif config["version"] == 3:
        options.extend(["--robot-bodies", json.dumps(config["roster"], separators=(",", ":"))])
    for key, value in config.get("sensors", {}).items():
        if key == "rgbd_hz":
            options.append("--rgbd")
        options.extend(["--" + key.replace("_", "-"), str(value)])
    if "analysis" in config:
        options.extend(["--analysis", json.dumps(config["analysis"], separators=(",", ":"), allow_nan=False)])
    return options


def check_match_runtime(config):
    if "rgbd_hz" in config.get("sensors", {}):
        from efc_arena.server.rgbd import find_rgbd_browser

        try:
            find_rgbd_browser()
        except RuntimeError as exc:
            raise ValueError(str(exc)) from exc


def load_config(text):
    if not isinstance(text, str) or len(text) > 16384:
        raise ValueError("Expected a match YAML document up to 16 KiB")
    try:
        return validate(yaml.load(text, Loader=MatchLoader))
    except (yaml.YAMLError, RecursionError) as exc:
        raise ValueError("Invalid match YAML") from exc


def _watch_url(out, *, private=True):
    try:
        url = json.loads((out / "match/view.json").read_text(encoding="utf-8"))["watch_url"]
        parsed = urlsplit(url)
        if (parsed.scheme == "http" and parsed.hostname == "127.0.0.1" and parsed.port and parsed.path
                and parsed.username is None and parsed.password is None):
            return url if private else parsed._replace(query="", fragment="").geturl()
    except (FileNotFoundError, KeyError, TypeError, ValueError):
        pass
    return None


def _robots_status(status, robot_ids):
    rows = {robot["robot_id"]: robot for robot in status["robots"]}
    pending = {blocker.removeprefix("waiting_for_robot:") for blocker in status["blockers"]
               if blocker.startswith("waiting_for_robot:")}
    result = []
    for name in robot_ids:
        row = rows.get(name, {})
        connected = row.get("connected", False)
        # In-process development hosts may only report connection and startup blockers.
        state = row.get("status", "ready" if connected and name not in pending else "connecting")
        result.append({"robot_id": name, "connected": connected, "status": state,
                       "ready": connected and name not in pending and state in ("ready", "active")})
    return result


def _failure(out, code):
    result = out / "match/match_result.json"
    if result.is_file():
        try:
            reason = json.loads(result.read_text(encoding="utf-8")).get("reason")
        except (OSError, ValueError):
            reason = None
        if reason and code in (1, 130):
            return f"{reason} (run: {out.name})"
    for name in ("host", "gc"):
        log = out / f"{name}.log"
        if not log.is_file():
            continue
        with log.open("rb") as stream:
            stream.seek(max(0, os.fstat(stream.fileno()).st_size - 4096))
            lines = stream.read().decode(errors="replace").strip().splitlines()
        if lines:
            return f"{lines[-1][:500]} (run: {out.name})"
    return f"Native Arena runner exited {code} (run: {out.name})."


class MatchRunner:
    parse = staticmethod(load_config)

    @staticmethod
    def export(data):
        return yaml.safe_dump(validate(data), sort_keys=False)

    def __init__(self, folder: Path, *, host_args=(), hardware_bind=None, gc_targets=None,
                 team_interfaces=None, identity_dir: Path | None = None,
                 debug=False, replay_from: Path | None = None, replay_time: float | None = None,
                 official_gc=False):
        validate_replay_options(debug, replay_from, replay_time)
        if official_gc and debug:
            raise ValueError("The manual referee console cannot run in debug mode")
        self._official_gc = official_gc
        self._external_routing = bool(host_args or hardware_bind or gc_targets or team_interfaces or identity_dir)
        self._host_args = list(host_args)
        if official_gc:
            self._host_args.append("--official-gc")
        self._identity_dir = identity_dir.absolute() if identity_dir is not None else None
        self._debug = debug
        if debug:
            self._host_args.append("--debug")
        if replay_from is not None:
            self._host_args.extend(["--replay-from", str(replay_from.resolve()), "--replay-time", str(replay_time)])
        if hardware_bind:
            self._host_args.extend(["--hardware-bind", hardware_bind])
        self._gc_targets = list(gc_targets or ([] if "--gc-routes" in host_args else ["127.0.0.1"]))
        for interface in team_interfaces or []:
            self._host_args.extend(["--gc-team-interface", interface])
        self._folder = Path(folder)
        self._defaults = load_config((ROOT / "config/match.yaml").read_text(encoding="utf-8"))
        self._lock = Lock()
        self._stop = Event()
        self._thread = None
        self._closed = False
        self._robot_ids = ROBOT_IDS
        self._reset()

    def _reset(self):
        self._endpoints = {}
        self._state = "idle"
        self._url = self._error = self._out = self._replay_error = None
        self._cleanup_failed = False
        self._managed = False
        self._robots = _robots_status({"robots": [], "blockers": []}, self._robot_ids)

    def snapshot(self):
        with self._lock:
            return {
                "defaults": dict(self._defaults), "endpoints": self._endpoints,
                "gc_targets": [] if self._managed else self._gc_targets,
                "state": self._state, "url": self._url, "robots": [dict(row) for row in self._robots],
                "error": self._error, "run_dir": str(self._out) if self._out is not None else None,
                "replay_error": self._replay_error, "cleanup_failed": self._cleanup_failed,
                **({"view_file": str(self._out / "match/view.json") if self._url else None} if self._debug else {}),
            }

    def start(self, data, out=None, *, fleet_plan=None, assignments=None):
        config = validate(data)
        version = config["version"]
        if fleet_plan is not None and (self._external_routing or self._debug):
            raise ValueError("Managed matches own their credentials and routes and cannot use --debug")
        if fleet_plan is None and assignments is not None:
            raise ValueError("--fleet-assignments requires --fleet")
        if version >= 2 and self._identity_dir is None and fleet_plan is None:
            raise ValueError(f"Match version {version} requires --identity-dir")
        bodies = _body_ids(config)
        if version == 3:
            resolve_robot_bodies(ROOT, bodies)
        if "analysis" in config:
            load_analysis_plugin(ROOT, config["analysis"], bodies)
        robot_ids = tuple(bodies)
        with self._lock:
            if self._closed:
                raise RuntimeError("Launcher is shutting down.")
            if self._thread is not None and self._thread.is_alive():
                raise RuntimeError("Stop the current match before starting another.")
            self._robot_ids = robot_ids
            self._reset()
            self._managed = fleet_plan is not None
            self._state = "starting"
            self._stop.clear()
            self._thread = Thread(target=self._run, args=(config, out, fleet_plan, assignments),
                                  name="arena-match", daemon=True)
            self._thread.start()

    def stop(self):
        with self._lock:
            if self._state in ("starting", "running", "stopping"):
                self._state = "stopping"
                self._url = None
                self._stop.set()
            elif self._state == "error" and not self._closed:
                self._reset()

    def close(self):
        with self._lock:
            self._closed = True
        self.stop()
        with self._lock:
            thread = self._thread
        if thread is not None:
            thread.join()

    def _run(self, config, out, fleet_plan=None, assignments=None):
        error = replay_error = None
        cleanup_failed = False
        try:
            if out is None:
                runs = self._folder / "matches"
                runs.mkdir(mode=0o700, parents=True, exist_ok=True)
                out = Path(tempfile.mkdtemp(prefix="match-", dir=runs)).resolve()
            out.mkdir(mode=0o700, parents=True, exist_ok=True)
            if any(path.name not in {"arena.log", "league-match.json", "fleet"} for path in out.iterdir()):
                raise ValueError("Choose an empty match output directory")
            with (out / "match.yaml").open("x", encoding="utf-8") as stream:
                stream.write(self.export(config))
            with self._lock:
                self._out = out
            fleet = None
            if fleet_plan is not None:
                fleet = Fleet(out, _body_ids(config), config["field"], fleet_plan, assignments=assignments)
            try:
                self._host(out, config, fleet)
            finally:
                if fleet is not None:
                    fleet.close()
            # The host may have sealed its result between two status polls.
            # Its spectator endpoint is no longer live during replay export.
            with self._lock:
                self._state, self._url = "stopping", None
            if not self._stop.is_set():
                try:
                    self._export_replay(out)
                except (OSError, RuntimeError) as exc:
                    replay_error = str(exc)
        except Exception as exc:
            cleanup_failed = isinstance(exc, FleetCleanupError)
            if not isinstance(exc, InterruptedError) or not self._stop.is_set():
                error = str(exc) or type(exc).__name__
        finally:
            with self._lock:
                self._reset()
                self._out = out
                self._replay_error = replay_error
                self._cleanup_failed = cleanup_failed
                if error:
                    self._state, self._error = "error", error
                self._thread = None

    def _export_replay(self, out):
        # A failed export must neither replace a sealed result nor publish partial HTML.
        with tempfile.TemporaryDirectory(dir=out) as staging, (out / "export.log").open("wb") as log:
            replay = Path(staging) / "replay.html"
            cmd = [sys.executable, "-X", "utf8", str(ROOT / "launcher/export_replay.py"),
                   str(out / "match"), "--html", str(replay)]
            flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
            with subprocess.Popen(cmd, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, **flags) as export:
                deadline = time.monotonic() + 90
                while export.poll() is None:
                    if self._stop.wait(0.2):
                        export.kill()
                        return
                    if time.monotonic() >= deadline:
                        export.kill()
                        raise TimeoutError("Replay export timed out")
                if export.returncode:
                    raise RuntimeError(f"Replay export failed; see {out / 'export.log'}")
            if not self._stop.is_set():
                replay.replace(out / "replay.html")

    def _host(self, out, config, fleet=None):
        if self._stop.is_set():
            return
        cmd = [sys.executable, "-X", "utf8", "-u", str(ROOT / "launcher/hardware_match.py"),
               "--out", str(out / "match"), *match_options(config),
               "--view", "--observation-workers", "2", "--async-send", *self._host_args]
        if self._identity_dir is not None:
            cmd.extend(["--identity-dir", str(self._identity_dir)])
        if fleet is None:
            for target in self._gc_targets:
                cmd.extend(["--gc-target", target])
        else:
            cmd.extend(fleet.prepare(self._stop.is_set))
            if self._stop.is_set():
                return
        env = {k: v for k, v in os.environ.items() if not k.startswith("LEAGUE_")}
        for key in (*ANALYSIS_LIBRARY_ENV, "EFC_PROJECT_ROBOT_ASSETS", "EFC_ROBOT_ASSETS"):
            if env.get(key):
                env[key] = str(Path(env[key]).absolute())
        with MatchControl.open(out.name) as control, (out / "host.log").open("wb") as log:
            flags = ({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt"
                     else {"start_new_session": True})
            process = subprocess.Popen(cmd, env=control.environment(env), cwd=ROOT, stdout=log,
                                       stderr=subprocess.STDOUT, **flags)
            try:
                self._supervise(out, control, process, bodies=config["roster"] if config["version"] == 3 else None,
                                fleet=fleet, halves=config.get("halves", 2 if self._official_gc else 1))
            finally:
                self._cleanup(control, process)

    def _supervise(self, out, control, process, *, bodies=None, fleet=None, halves=1):
        deadline = time.monotonic() + STARTUP_TIMEOUT
        next_check = 0.
        configured = running = False
        start_id = secrets.token_hex(16)
        endpoints = out / "match/hardware_endpoints.json"
        while process.poll() is None and not self._stop.is_set():
            if not configured and time.monotonic() >= deadline:
                raise TimeoutError(f"Hardware endpoints were not published before timeout (run: {out.name}).")
            if not configured and endpoints.is_file():
                rows = json.loads(endpoints.read_bytes())
                if rows.keys() != set(self._robot_ids):
                    raise ValueError("Published hardware endpoints do not match the selected roster")
                if bodies is not None and {name: row.get("body_id") for name, row in rows.items()} != bodies:
                    raise ValueError("Published hardware endpoints do not match the selected robot bodies")
                if fleet is not None:
                    fleet.connect(endpoints, lambda: self._stop.is_set() or process.poll() is not None)
                with self._lock:
                    self._endpoints = {
                        name: {"host": row["host"], "port": row["port"], "gc_port": 3838,
                               **{key: row[key] for key in ("transport", "body_id") if key in row}}
                        for name, row in rows.items()
                    }
                configured = True
            try:
                status = control.call("status")
                control.check_identity(status)
            except (OSError, http.client.RemoteDisconnected):
                self._stop.wait(.2)
                continue
            try:
                live = status["state"] in ("running", "paused")
                running = running or live
                robots = _robots_status(status, self._robot_ids)
                # Automatic matches end at this GC boundary. Sealing the
                # recording can take longer than shutting down the controllers.
                gc = status.get("gc") or {}
                finished = gc.get("state") == "finished" and (halves == 1 or gc.get("phase") == "second_half")
                if (fleet is not None and configured and not finished and time.monotonic() >= next_check
                        and status["state"] in ("preparing", "ready")):
                    fleet.check_running(cancelled=self._stop.is_set)
                    next_check = time.monotonic() + 1.
                url = _watch_url(out, private=not self._debug) if live and not finished else None
                with self._lock:
                    if not self._stop.is_set():
                        self._robots = robots
                        if running:
                            self._state = "running" if url else "stopping"
                            self._url = url
                last = status["last_operation"] or {}
                if last.get("request_id") == start_id and last.get("applied") is False:
                    start_id = secrets.token_hex(16)
                if (configured and status["state"] == "ready" and not status["pending"]
                        and all(robot["ready"] for robot in robots) and not self._stop.is_set()):
                    try:
                        reply = control.call("start", request_id=start_id, expected_revision=status["revision"])
                        if reply.get("accepted") is not True:
                            raise RuntimeError("Arena did not accept the match start request.")
                    except MatchRequestError as exc:
                        if exc.code not in ("invalid_state", "stale_revision"):
                            raise
                        start_id = secrets.token_hex(16)
            except (OSError, http.client.RemoteDisconnected):
                # The host may still be loading or may have closed after sealing its result.
                if running and (out / "match/match_result.json").is_file():
                    with self._lock:
                        self._state, self._url = "stopping", None
            self._stop.wait(0.2)
        if self._stop.is_set():
            return
        if process.returncode:
            raise RuntimeError(_failure(out, process.returncode))
        control.final_progress(out / "match")

    def _cleanup(self, control, process):
        if process.poll() is not None:
            return
        if control.cancel("Match stopped by operator"):
            try:
                process.wait(timeout=8)
                return
            except subprocess.TimeoutExpired:
                pass
        if os.name == "nt":
            # The host owns a kill-on-close job, so reaping it also closes
            # any GC and renderer processes that failed to exit normally.
            process.kill()
            process.wait()
            return
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("images", help="resolve a JSON map of local robot images on stdin and check the GC image")
    actions.add_parser("validate").add_argument("config", type=Path)
    describe = actions.add_parser("describe", help="inspect compiled hardware without starting a match")
    describe.add_argument("config", type=Path)
    describe.add_argument("--check-runtime", action="store_true", help="also check required host executables")
    run = actions.add_parser("run")
    run.add_argument("config", type=Path)
    run.add_argument("--out", type=Path)
    run.add_argument("--hardware-bind")
    run.add_argument("--identity-dir", type=Path, help="private hardware seat credentials")
    run.add_argument("--fleet", type=Path, help="Arena-managed deployment plan (JSON)")
    run.add_argument("--fleet-assignments", type=Path, help="private output for remote seat credentials")
    run.add_argument("--official-gc", action="store_true", help="enable the private manual referee console")
    run.add_argument("--debug", action="store_true", help="enable private local clock controls and robot telemetry")
    run.add_argument("--replay-from", type=Path, help="seed the physical scene from a recorded match directory")
    run.add_argument("--replay-time", type=float, help="absolute simulation time in the source recording")
    routes = run.add_mutually_exclusive_group()
    routes.add_argument("--gc-target", action="append")
    routes.add_argument("--gc-routes", type=Path)
    run.add_argument("--gc-command", metavar="JSON_ARGV")
    run.add_argument("--gc-team-interface", action="append", metavar="TEAM_ID=IP")
    args = parser.parse_args()
    try:
        if args.action == "images":
            source = sys.stdin.read(262145)
            if len(source) > 262144:
                raise ValueError("Image map is too large")
            print(json.dumps(verify_images(json.loads(source)), allow_nan=False))
            return 0
        config = load_config(args.config.read_text(encoding="utf-8"))
        if args.action == "describe":
            if args.check_runtime:
                check_match_runtime(config)
            os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
            print(json.dumps(describe_match(ROOT, match_options(config)), allow_nan=False, separators=(",", ":")))
            return 0
        check_match_runtime(config)
        if args.action == "validate":
            if config["version"] == 3:
                resolve_robot_bodies(ROOT, config["roster"])
            if "analysis" in config:
                load_analysis_plugin(ROOT, config["analysis"], _body_ids(config))
            print(MatchRunner.export(config), end="")
            return 0
        fleet_plan = None
        if args.fleet is not None:
            fleet_plan = json.loads(args.fleet.read_text(encoding="utf-8"))
            if not isinstance(fleet_plan, dict):
                raise ValueError("Expected a fleet plan object")
        if args.official_gc and args.debug:
            raise ValueError("--official-gc cannot be combined with --debug")
        validate_replay_options(args.debug, args.replay_from, args.replay_time)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))
    host_args = []
    if args.gc_routes:
        host_args.extend(["--gc-routes", str(args.gc_routes.resolve())])
    if args.gc_command:
        host_args.extend(["--gc-command", args.gc_command])
    runner = MatchRunner(Path.cwd(), host_args=host_args, hardware_bind=args.hardware_bind, gc_targets=args.gc_target,
                         team_interfaces=args.gc_team_interface, identity_dir=args.identity_dir,
                         debug=args.debug, replay_from=args.replay_from, replay_time=args.replay_time,
                         official_gc=args.official_gc)
    cancelled = Event()
    if os.name == "nt":
        from _windows_process import contain_children, watch_console

        contain_children()
        watch_console(cancelled)
        if cancelled.is_set():
            return 130
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: cancelled.set())
    try:
        try:
            runner.start(config, args.out.resolve() if args.out else None,
                         fleet_plan=fleet_plan, assignments=args.fleet_assignments)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        previous = None
        while True:
            if cancelled.is_set():
                runner.close()
            state = runner.snapshot()
            seats = state["robots"]
            progress = (state["state"], state["run_dir"], seats, state["url"], state["endpoints"],
                        state["error"], state["replay_error"], state["cleanup_failed"])
            if progress != previous:
                print(json.dumps({**state, "robots": sum(seat["ready"] for seat in seats), "seats": seats}), flush=True)
                previous = progress
            if state["cleanup_failed"]:
                return 78
            if state["error"]:
                return 1
            if state["state"] == "idle":
                return 130 if cancelled.is_set() else 0
            cancelled.wait(.2)
    except BrokenPipeError:
        # Prevent a second failed flush during interpreter shutdown.
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
        return 1
    finally:
        runner.close()


if __name__ == "__main__":
    sys.exit(main())
