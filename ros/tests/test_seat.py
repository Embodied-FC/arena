import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import textwrap
from types import ModuleType
import unittest
from unittest.mock import patch

from ros.efc_arena_driver import seat


BODY = {"package": "test_body", "executable": "driver", "sha256": "1" * 64}
ALLOWED = f"{BODY['package']}:{BODY['executable']}:{BODY['sha256']}"


class SeatTests(unittest.TestCase):
    def test_default_and_presourced_custom_launch(self):
        env = {"EFC_ROS_DRIVER": "/local/default.py", "EFC_ROS_BODY_DRIVER": ALLOWED}
        default, _ = seat.driver_launch({}, env)
        self.assertEqual(default, [sys.executable, "-B", "/local/default.py"])
        with patch.object(seat.sys, "platform", "linux"):
            custom, _ = seat.driver_launch({"driver": BODY}, env)
        self.assertEqual(custom, ["ros2", "run", "test_body", "driver"])

    def test_presourced_macos_custom_python_entry_uses_current_ros_interpreter(self):
        with TemporaryDirectory() as tmp:
            program = Path(tmp, "lib", "test_body", "driver")
            program.parent.mkdir(parents=True)
            program.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            program.chmod(0o700)
            package_index = ModuleType("ament_index_python.packages")
            package_index.PackageNotFoundError = LookupError
            package_index.get_package_prefix = lambda name: tmp if name == "test_body" else ""
            env = {"EFC_ROS_BODY_DRIVER": ALLOWED, "DYLD_LIBRARY_PATH": "/local with spaces/lib"}
            with (patch.object(seat.sys, "platform", "darwin"),
                  patch.dict(sys.modules, {"ament_index_python.packages": package_index})):
                command, resolved = seat.driver_launch({"driver": BODY}, env)
            self.assertEqual(command, [sys.executable, "-B", str(program)])
            self.assertIs(resolved, env)

    def test_wrong_or_malformed_custom_driver_cannot_launch_or_load_setup(self):
        env = {"EFC_ROS_BODY_DRIVER": ALLOWED, "EFC_ROS_BODY_DRIVER_OVERLAY": "/installed",
               "EFC_ROS_DRIVER": "/local/default.py"}
        cases = (
            ({}, BODY, "not authorized"),
            (env, dict(BODY, sha256="2" * 64), "not authorized"),
            (env, dict(BODY, executable="../elsewhere"), "Invalid hardware.driver"),
            (env, dict(BODY, package="test_body; echo unexpected"), "Invalid hardware.driver"),
            (env, None, "Invalid hardware.driver"),
        )
        with patch.object(seat.subprocess, "run") as source:
            for environment, descriptor, reason in cases:
                with self.subTest(descriptor=descriptor), self.assertRaisesRegex(ValueError, reason):
                    seat.driver_launch({"driver": descriptor}, environment)
            source.assert_not_called()

    def test_overlay_driver_receives_private_assignment_and_app_only_ros_assignment(self):
        with TemporaryDirectory() as tmp:
            prefix = Path(tmp, "body install")
            driver = prefix / "lib" / "test_body" / "driver"
            driver.parent.mkdir(parents=True)
            (prefix / "local_setup.bash").write_text(
                'test -z "${EFC_ARENA_ROBOT+x}"\n'
                'export TEST_BODY_OVERLAY=loaded\n'
                "export TEST_BODY_MULTILINE=$'one\\ntwo=2'\n"
                'export DYLD_LIBRARY_PATH="/overlay path/lib:$DYLD_LIBRARY_PATH"\n',
                encoding="utf-8",
            )
            driver.write_text(
                "#!/usr/bin/env python3\n" + textwrap.dedent("""\
                import json, os, time
                from pathlib import Path
                robot = json.loads(os.environ["EFC_ARENA_ROBOT"])
                assert robot["transport"] == "mtls" and robot["identity_dir"] == "/private"
                assert robot["hardware"]["driver"]["package"] == "test_body"
                assert os.environ["TEST_BODY_OVERLAY"] == "loaded"
                assert os.environ["TEST_BODY_MULTILINE"] == "one\\ntwo=2"
                assert os.environ["DYLD_LIBRARY_PATH"] == "/overlay path/lib:/preloaded lib"
                Path("driver.started").touch()
                time.sleep(10)
                """), encoding="utf-8",
            )
            driver.chmod(0o700)
            app = textwrap.dedent("""\
                import json, os, time
                from pathlib import Path
                robot = json.loads(os.environ["EFC_ARENA_ROBOT"])
                assert robot["transport"] == "ros2" and robot["robot_id"] == "blue_1"
                assert not ({"host", "port", "server_name", "identity_dir"} & robot.keys())
                assert robot["hardware"]["topics"]["/vendor/state"]["direction"] == "publish"
                assert robot["hardware"]["driver"]["package"] == "test_body"
                assert "EFC_ROS_BODY_DRIVER" not in os.environ
                assert "EFC_ROS_BODY_DRIVER_OVERLAY" not in os.environ
                assert os.environ["TEST_BODY_OVERLAY"] == "loaded"
                assert os.environ["TEST_BODY_MULTILINE"] == "one\\ntwo=2"
                assert os.environ["DYLD_LIBRARY_PATH"] == "/overlay path/lib:/preloaded lib"
                deadline = time.monotonic() + 3
                while not Path("driver.started").exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert Path("driver.started").exists()
                Path("app.ready").touch()
                """)
            assignment = dict(robot_id="blue_1", transport="mtls", host="arena", port=4001,
                              server_name="arena.local", identity_dir="/private",
                              hardware={"driver": BODY, "topics": {"/vendor/state": {"direction": "publish"}}})
            env = dict(os.environ, EFC_ARENA_ROBOT=json.dumps(assignment),
                       EFC_ROS_BODY_DRIVER=ALLOWED, EFC_ROS_BODY_DRIVER_OVERLAY=str(prefix),
                       DYLD_LIBRARY_PATH="/preloaded lib")
            result = subprocess.run(
                [sys.executable, str(Path(seat.__file__).resolve()), sys.executable, "-c", app],
                cwd=tmp, env=env, capture_output=True, text=True, timeout=8,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(Path(tmp, "app.ready").is_file())
