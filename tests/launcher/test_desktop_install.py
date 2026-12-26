from pathlib import Path
import os
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def checkout(tmp_path):
    root = tmp_path / "checkout"
    launcher = root / "launcher"
    launcher.mkdir(parents=True)
    shutil.copy2(ROOT / "launcher/setup.sh", launcher / "setup.sh")
    home = tmp_path / "home"
    home.mkdir()
    commands = tmp_path / "commands"
    commands.mkdir()
    # Check installer preconditions without touching the real HOME on any platform.
    uname = commands / "uname"
    uname.write_text("#!/bin/sh\nprintf 'Darwin\\n'\n")
    uname.chmod(0o755)
    env = dict(os.environ, HOME=str(home), PATH=f"{commands}:{os.environ['PATH']}")
    return root, home, env


def test_check_requires_existing_environment_before_installing_app(checkout):
    root, home, env = checkout
    checked = subprocess.run(
        [root / "launcher/setup.sh", "--macos-app", "--check"],
        env=env, capture_output=True, text=True, timeout=5,
    )
    assert checked.returncode == 1
    assert "Expected a Python 3.11+ virtual environment" in checked.stderr
    assert not (home / "Applications").exists()
    assert not (root / ".venv").exists()


def test_refuses_to_replace_an_unrelated_app(checkout):
    root, home, env = checkout
    dest = home / "Applications/EFC Arena.app"
    dest.mkdir(parents=True)
    marker = dest / "keep.txt"
    marker.write_text("unrelated")
    checked = subprocess.run(
        [root / "launcher/setup.sh", "--macos-app"],
        env=env, capture_output=True, text=True, timeout=5,
    )
    assert checked.returncode == 1
    assert "Refusing to replace an unrelated app" in checked.stderr
    assert marker.read_text() == "unrelated"
    assert not (root / ".venv").exists()
