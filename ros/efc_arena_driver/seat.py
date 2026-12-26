#!/usr/bin/env python3
"""Supervise an Arena driver and application on one isolated ROS 2 domain."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys


_MACOS_LIBRARY_PATHS = ("DYLD_LIBRARY_PATH", "DYLD_FALLBACK_LIBRARY_PATH")
_MACOS_OVERLAY_SETUP = """\
_efc_overlay_setup=$1
shift
for _efc_overlay_setting; do export "$_efc_overlay_setting"; done
source "$_efc_overlay_setup" >&2
while IFS= read -r _efc_overlay_name; do
    builtin printf '%s=%s\\0' "$_efc_overlay_name" "${!_efc_overlay_name}"
done < <(compgen -e)
"""


def _driver_command(program: Path) -> list[str]:
    if sys.platform == "darwin":
        # The system /usr/bin/env in a Python entry point drops DYLD_*.
        # Use the current ROS interpreter directly for that entry point.
        with program.open("rb") as stream:
            if stream.readline(64).rstrip(b"\r\n") == b"#!/usr/bin/env python3":
                return [sys.executable, "-B", str(program)]
    return [str(program)]


def driver_launch(hardware, environment):
    if "driver" not in hardware:
        script = Path(__file__).resolve()
        driver = environment.get("EFC_ROS_DRIVER", str(script.with_name("driver" + script.suffix)))
        return [sys.executable, "-B", driver], environment

    driver = hardware["driver"]
    # Keep executable identifiers aligned with Core's body manifest parser.
    grammar = (("package", r"[a-z][a-z0-9_]{0,62}"), ("executable", r"[A-Za-z][A-Za-z0-9_-]{0,63}"),
               ("sha256", r"[0-9a-f]{64}"))
    if (not isinstance(driver, dict) or set(driver) != {key for key, _ in grammar}
            or not all(isinstance(driver[key], str) and re.fullmatch(pattern, driver[key])
                       for key, pattern in grammar)):
        raise ValueError("Invalid hardware.driver declaration")
    package, executable, digest = (driver[key] for key, _ in grammar)
    if environment.get("EFC_ROS_BODY_DRIVER") != f"{package}:{executable}:{digest}":
        raise ValueError(f"Body driver {package}/{executable} is not authorized for this seat")

    prefix = environment.get("EFC_ROS_BODY_DRIVER_OVERLAY")
    if prefix is None:
        if sys.platform != "darwin":
            return ["ros2", "run", package, executable], environment
        from ament_index_python.packages import PackageNotFoundError, get_package_prefix

        try:
            program = Path(get_package_prefix(package)) / "lib" / package / executable
        except PackageNotFoundError as exc:
            raise ValueError(f"Body driver package {package} is not in the sourced ROS environment") from exc
        if not program.is_file() or not os.access(program, os.X_OK):
            raise ValueError(f"Body driver {package}/{executable} is missing from the sourced ROS environment")
        return _driver_command(program), environment
    overlay = Path(prefix)
    setup = overlay / "local_setup.bash"
    program = overlay / "lib" / package / executable
    if not overlay.is_absolute() or not setup.is_file() or not program.is_file() or not os.access(program, os.X_OK):
        raise ValueError(f"Body driver {package}/{executable} is missing from the trusted overlay")

    # Setup hooks come from the local overlay. The remote assignment is never
    # sent to this shell or interpolated into its command.
    setup_env = {key: value for key, value in environment.items() if key != "EFC_ARENA_ROBOT"}
    capture = 'source "$1" >&2\nexec env -0'
    library_paths = []
    if sys.platform == "darwin":
        # SIP removes these variables when system bash starts and when the
        # system env utility starts. Restore the inherited search paths as
        # arguments and serialize the resulting overlay with shell builtins.
        capture = _MACOS_OVERLAY_SETUP
        library_paths = [f"{key}={setup_env[key]}" for key in _MACOS_LIBRARY_PATHS if key in setup_env]
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-ec", capture, "efc-seat-overlay", str(setup), *library_paths],
        env=setup_env, stdout=subprocess.PIPE, check=False,
    )
    if result.returncode:
        raise ValueError("Could not source the trusted body driver overlay")
    resolved = dict(os.fsdecode(field).split("=", 1) for field in result.stdout.split(b"\x00") if field)
    resolved["EFC_ARENA_ROBOT"] = environment["EFC_ARENA_ROBOT"]
    return _driver_command(program), resolved


def application_environment(assignment, driver_env):
    public = {key: value for key, value in assignment.items() if key not in ("identity_dir", "host", "port", "server_name")}
    public["transport"] = "ros2"
    env = dict(driver_env, EFC_ARENA_ROBOT=json.dumps(public), EFC_ROS2="1")
    for key in ("EFC_ROS_BODY_DRIVER", "EFC_ROS_BODY_DRIVER_OVERLAY", "EFC_ROS_DRIVER"):
        env.pop(key, None)
    if "EFC_ROBOT_PROFILE" in env:
        raise ValueError("A managed seat cannot also use a standalone robot profile")
    return env


async def run(argv):
    if not argv:
        raise ValueError("Start the seat with the project's play command")
    assignment = json.loads(os.environ["EFC_ARENA_ROBOT"])
    if assignment.get("transport") != "mtls" or not assignment.get("hardware", {}).get("topics"):
        raise ValueError("Expected a private Arena mTLS seat with ROS 2 topics")
    driver, driver_env = driver_launch(assignment["hardware"], os.environ)
    env = application_environment(assignment, driver_env)
    loop = asyncio.get_running_loop()
    stop = loop.create_future()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, lambda: stop.done() or stop.set_result(0))
    children = {}
    # League owns the entire process group on independent hosts, including
    # descendants still alive after an unexpected exit of this supervisor.
    shared_group = os.environ.get("EFC_ROS_SHARED_PROCESS_GROUP") == "1"

    async def launch(name, command, environment):
        proc = await asyncio.create_subprocess_exec(*command, env=environment, start_new_session=not shared_group)
        children[asyncio.create_task(proc.wait())] = (name, proc)
    try:
        await launch("driver", driver, driver_env)
        if env.get("EFC_ROS_RADIO_MODULE") and assignment.get("studio_radio"):
            await launch("team radio", [sys.executable, "-m", env["EFC_ROS_RADIO_MODULE"]], env)
        await launch("application", argv, env)
        done, _ = await asyncio.wait([stop, *children], return_when=asyncio.FIRST_COMPLETED)
        for wait in done:
            if wait is stop:
                continue
            name, _ = children[wait]
            if wait.result() or name == "team radio":
                print(f"EFC {name} exited: {wait.result()}", file=sys.stderr)
                return wait.result() if wait.result() > 0 else 1
        return 0
    finally:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            for task, (_, child) in children.items():
                if not shared_group or not task.done():
                    try:
                        if shared_group:
                            child.send_signal(sig)
                        else:
                            os.killpg(child.pid, sig)
                    except ProcessLookupError:
                        pass
            if not children:
                break
            # A departed group leader can leave children running. A final
            # group SIGKILL is still required even if all direct children exited.
            pending = (await asyncio.wait(children, timeout=2))[1]
            if shared_group and not pending:
                break


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(run(sys.argv[1:])))
    except (ValueError, OSError) as exc:
        sys.exit(f"Cannot run ROS seat: {exc}")
