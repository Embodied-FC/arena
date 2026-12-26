"""Exercise an extracted Windows Arena host with synthetic robots.

Run from the source checkout with an external Python 3.13 environment:
    python tests/launcher/windows_release.py C:\\path\\to\\arena-host

The test interpreter needs msgpack and numpy. Arena runs exclusively through
the executable in the supplied distribution. Run serially with other GC tests
because the robot-facing GameController port is UDP 3838.
"""

import argparse
from contextlib import ExitStack
from hashlib import sha256
import http.client
from io import BytesIO
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from efc_arena.core.arena.game_controller import parse_gc_packet
from efc_arena.private_paths import private_mkdir, private_write
from tests.robot_fixture import MIXED_MATCH_BODIES, mixed_match_bodies

PROBE = ROOT / "docs/zh/examples/seat_probe.py"
CERT_FILES = ("ca.pem", "cert.pem", "key.pem")
JOINTS = {"blue_1": ["hinge"], "red_1": ["lift", "swing"]}
HALF_S = 2


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def wait_for(read, accept, timeout, label):
    deadline = time.monotonic() + timeout
    while True:
        state = read()
        if accept(state):
            return state
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for {label}")
        time.sleep(0.1)


def run_arena(executable, workspace, env, *flags, code=0, timeout=45):
    process = subprocess.run([executable, *flags], cwd=workspace, env=env, stdin=subprocess.DEVNULL,
                             capture_output=True, encoding="utf-8", errors="replace", timeout=timeout)
    check(process.returncode == code,
          f"Arena {flags[0]} exited {process.returncode}; expected {code}\n{process.stderr.strip()}")
    return process.stdout.strip()


class LauncherAPI:
    def __init__(self, endpoint):
        parsed = urlsplit(endpoint)
        check(parsed.scheme == "http" and parsed.hostname == "127.0.0.1" and parsed.path == "/"
              and parsed.port and parsed.netloc == f"127.0.0.1:{parsed.port}" and not parsed.query
              and re.fullmatch(r"[A-Za-z0-9_-]{43}", parsed.fragment), "Invalid launcher capability URL")
        self.port = parsed.port
        self.headers = {"Origin": f"http://127.0.0.1:{self.port}", "X-Arena-Launcher": parsed.fragment}

    def request(self, path, payload=None, *, status=200, authorized=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        headers = self.headers.copy() if authorized else {}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        try:
            conn.request("GET" if payload is None else "POST", path,
                         None if payload is None else json.dumps(payload), headers)
            response = conn.getresponse()
            raw = response.read()
            if response.status != status:
                detail = raw[:1000].decode("utf-8", errors="replace") if response.status >= 400 else ""
                raise RuntimeError(f"Launcher API returned HTTP {response.status}; expected {status}: {detail}")
            return raw
        finally:
            conn.close()

    def json(self, action, payload=None, *, status=200):
        return json.loads(self.request(f"/api/launcher/{action}", payload, status=status))

    def state(self):
        state = self.json("state")
        check(state["state"] != "error", f"Launcher reported a match failure: {state.get('error')}")
        return state


def get_credentials(api, endpoints, workspace, name):
    data = api.request("/api/launcher/credentials", {"seat": name})
    folder = workspace / name
    private_mkdir(folder)
    with ZipFile(BytesIO(data)) as archive:
        check(sorted(archive.namelist()) == sorted((*CERT_FILES, "endpoint.json")), f"Unexpected seat ZIP: {name}")
        endpoint = json.loads(archive.read("endpoint.json"))
        for file in CERT_FILES:
            private_write(folder / file, archive.read(file))
    check(endpoint["robot_id"] == name and endpoint["body_id"] == MIXED_MATCH_BODIES[name]
          and endpoint["transport"] == "mtls" and endpoint["server_name"] == "arena.local"
          and endpoint["host"] == "127.0.0.1" and endpoint["port"] == endpoints[name]["port"]
          and endpoint["joint_names"] == JOINTS[name] and endpoint["gc_port"] == 3838
          and [item["name"] for item in endpoint["hardware"]["joints"]] == JOINTS[name],
          f"Invalid endpoint or hardware contract: {name}")
    return endpoint, folder


def check_rejected(blue, blue_dir, red_dir):
    for identity in (None, red_dir):
        context = ssl.create_default_context(cafile=blue_dir / "ca.pem")
        if identity is not None:
            context.load_cert_chain(identity / "cert.pem", identity / "key.pem")
        with socket.create_connection((blue["host"], blue["port"]), timeout=5) as tcp:
            try:
                with context.wrap_socket(tcp, server_hostname="arena.local") as tls:
                    # Seat identity can be rejected after the TLS handshake.
                    if not tls.recv(1):
                        continue
            except (ssl.SSLError, ConnectionResetError, ConnectionAbortedError):
                continue
        raise RuntimeError("Blue hardware sent sensor data to a missing or wrong seat identity")


def start_probe(stack, workspace, name, endpoint, identity):
    path = workspace / f"{name}-endpoint.json"
    path.write_text(json.dumps({name: endpoint}), encoding="utf-8")
    log = stack.enter_context((workspace / f"{name}.log").open("wb"))
    process = subprocess.Popen([sys.executable, "-X", "utf8", PROBE, path, name, "--identity", identity],
                               cwd=workspace, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)

    def reap():
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)

    stack.callback(reap)
    return process


def assert_archive(out, api, finished):
    result = json.loads((out / "match/match_result.json").read_bytes())
    check(result["complete"] and result["state"] == "finished" and result["half"] == 2
          and result["gc"]["phase"] == "second_half" and result["gc"]["state"] == "finished"
          and math.isclose(result["sim_time_s"], 2 * HALF_S, abs_tol=1e-6),
          "Match result does not show two complete halves and the official final whistle")
    configuration = result["configuration"]
    check(configuration["halves"] == 2 and configuration["duration_s"] == HALF_S
          and configuration["opening_team_id"] == 118 and configuration["roster"] == MIXED_MATCH_BODIES,
          "Sealed match configuration differs from the submitted plan")
    health = json.loads((out / "match/match.json").read_bytes())["robots"]
    check(set(health) == set(JOINTS) and all(row["state_count"] > 0 and row["observation_count"] > 0
                                           and row["commands_during_play"] > 0
                                           and row["applied_command_steps"] > 0 for row in health.values()),
          "The match did not record applied hardware commands and both sensor streams for both seats")
    events = [json.loads(line) for line in (out / "match/physical_events.jsonl").read_bytes().splitlines()]
    check(sum(event["kind"] == "start" for event in events) == 1, "Match did not start exactly once")
    kinds = {artifact["type"] for artifact in result["artifacts"]}
    check({"summary", "physical_events", "replay_manifest", "replay_frames_0"} <= kinds,
          "Sealed result omits required evidence")
    for artifact in result["artifacts"]:
        data = (out / "match" / artifact["ref"]).read_bytes()
        check(len(data) == artifact["size"] and sha256(data).hexdigest() == artifact["sha256"],
              f"Artifact does not match the sealed result: {artifact['type']}")
    replay = (out / "replay.html").read_bytes()
    check(b'id="offline-archive"' in replay and b'id="offline-modules"' in replay
          and api.request(finished["replay"]) == replay, "Launcher did not serve the sealed offline HTML replay")
    print(f"PASS: two {HALF_S}-second halves, {len(result['artifacts'])} verified artifacts, "
          f"{len(replay):,}-byte offline HTML replay", flush=True)


def external_match(api, run, workspace, plan, udp):
    payload = {"plan": plan, "mode": "external"}
    api.json("validate", payload)
    api.json("start", payload, status=202)
    ready = wait_for(api.state, lambda state: set(state.get("endpoints", {})) == set(JOINTS)
                     and state["externalReady"], 45, "published mTLS hardware endpoints")
    endpoints = ready["endpoints"]
    identity_workspace = workspace / "席位 credentials"
    private_mkdir(identity_workspace)
    try:
        seats = {name: get_credentials(api, endpoints, identity_workspace, name) for name in JOINTS}
        check_rejected(*seats["blue_1"], seats["red_1"][1])
        print("PASS: missing and wrong seat certificates received no sensor data", flush=True)
        out, = run.glob("servers/launcher/matches/match-*")
        with ExitStack() as stack:
            blue_probe = start_probe(stack, workspace, "blue_1", *seats["blue_1"])

            def gc_waiting():
                snapshot = api.state()
                check(blue_probe.poll() is None, "Blue probe exited before kickoff; see blue_1.log")
                connected = {row["robot_id"]: row for row in snapshot["robots"]}
                return snapshot, connected

            hold = wait_for(gc_waiting, lambda pair: pair[1]["blue_1"]["ready"], 12, "blue seat readiness")[0]
            check(hold["state"] == "waiting" and not hold["url"], "Match started before the red seat connected")
            waiting = json.loads((out / "match/match_status.json").read_bytes())
            check(waiting["sim_time_s"] == 0 and waiting["gc"]["clock_s"] == 0
                  and "waiting_for_robot:red_1" in waiting["blockers"], "Clock ran while a seat was absent")
            red_probe = start_probe(stack, workspace, "red_1", *seats["red_1"])
            played_halves = set()

            def read_play():
                for _ in range(256):
                    try:
                        packet, _ = udp.recvfrom(4096)
                    except BlockingIOError:
                        break
                    gc = parse_gc_packet(packet)
                    check({team.team_number for team in gc.teams} == {117, 118}
                          and gc.players_per_team == 1, "Official GC UDP roster differs from the match")
                    if gc.state == 3:
                        played_halves.add(1 if gc.first_half else 2)
                return api.state()

            finished = wait_for(read_play, lambda state: state["state"] == "finished", 60, "the finished match")
            check(played_halves == {1, 2}, "Did not capture official UDP PLAYING packets in both halves")
            for name, proc in (("blue_1", blue_probe), ("red_1", red_probe)):
                check(proc.wait(timeout=5) == 0, f"{name} probe failed; see {name}.log")
    finally:
        shutil.rmtree(identity_workspace)
    check(not finished["externalReady"] and not finished["endpoints"] and finished["replay"]
          and not finished["replay_error"], "Finished launcher did not retire credentials and publish replay")
    api.request("/api/launcher/credentials", {"seat": "blue_1"}, status=400)
    assert_archive(out, api, finished)


def verify(bundle, workspace):
    executable = bundle / "Arena.exe"
    assets = workspace / "合成 bodies"
    run = workspace / "比赛 runtime"
    check(mixed_match_bodies(assets) == MIXED_MATCH_BODIES, "Unexpected synthetic body IDs")
    system_root = Path(os.environ["SystemRoot"])
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(("EFC_", "ROBOCUP_", "PYTHON", "OPENSSL_", "LEAGUE_"))
           and key.upper() != "PATH"}
    env.update(PATH=os.pathsep.join(map(str, (system_root / "System32", system_root))),
               EFC_ROBOT_ASSETS=str(assets), ROBOCUP_RUN_DIR=str(run), EFC_ARENA_PORT="0")

    def arena(*flags, **options):
        return run_arena(executable, workspace, env, *flags, **options)

    plan = dict(version=2, name="Windows 外接双席验收", field="stadium", duration_s=HALF_S,
                halves=2, opening_team="red", referee_balance=False, controllers={},
                robots=[dict(id=name, controller="", body=body) for name, body in MIXED_MATCH_BODIES.items()])
    api = None
    try:
        url = arena("launcher", "--no-browser")
        api = LauncherAPI(url)
        check(arena("launcher", "--no-browser") == url, "Reopening the launcher replaced the live instance")
        check(url in arena("status", "--name", "launcher"), "CLI status did not identify the ready launcher")
        check(json.loads(api.request("/healthz")) == {"launcher": "arena-composer"}
              and b'src="/launcher.js"' in api.request("/"), "Launcher health or desktop assets failed")
        api.request("/api/launcher/state", status=403, authorized=False)
        check(api.state() == {"state": "idle"}, "Fresh launcher did not start idle")
        installed = api.json("assets")
        check(installed["platform"] == "win32" and set(MIXED_MATCH_BODIES.values()) <= {
            body["key"] for body in installed["bodies"]}, "Native launcher did not discover both synthetic bodies")
        print("PASS: native desktop startup, reopen, status and authenticated launcher API", flush=True)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            udp.bind(("127.0.0.1", 3838))
            udp.setblocking(False)
            external_match(api, run, workspace, plan, udp)
    finally:
        failed = sys.exc_info()[0] is not None
        try:
            arena("stop", "--name", "launcher", timeout=105)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            if not failed:
                raise
            print(f"Cleanup failed: {exc}", file=sys.stderr)
    check("not running" in arena("status", "--name", "launcher", code=3), "Stopped desktop still reports liveness")
    try:
        api.request("/healthz")
    except ConnectionRefusedError:
        pass
    else:
        raise RuntimeError("Launcher port still accepts connections after stop")
    print("PASS: desktop stop released the instance and its HTTP port", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path, help="extracted arena-host directory containing Arena.exe")
    parser.add_argument("--keep", action="store_true", help="keep synthetic output even on success")
    args = parser.parse_args()
    if sys.platform != "win32" or sys.version_info[:2] != (3, 13):
        parser.error("use an external Windows Python 3.13 interpreter")
    bundle = args.bundle.resolve()
    if not (bundle / "Arena.exe").is_file():
        parser.error("bundle must contain Arena.exe")
    if not PROBE.is_file():
        parser.error("run from a source checkout containing docs/zh/examples/seat_probe.py")
    workspace = Path(tempfile.mkdtemp(prefix="Arena Windows 验收 "))
    try:
        verify(bundle, workspace)
    except BaseException:
        print(f"Acceptance test failed; output preserved in {workspace}", file=sys.stderr, flush=True)
        raise
    if args.keep:
        print(f"Output preserved in {workspace}", flush=True)
    else:
        shutil.rmtree(workspace)


if __name__ == "__main__":
    main()
