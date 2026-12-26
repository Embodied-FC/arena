"""Entry-point smoke tests for the native match host."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

MATCH_ENTRY = str(REPO_ROOT / "launcher" / "start_match.sh")


def test_shell_entry_parses():
    result = subprocess.run(
        ["bash", "-n", MATCH_ENTRY],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


@pytest.fixture
def match_cli(tmp_path):
    runtime = tmp_path / "match runtime"
    env = {**os.environ, "ROBOCUP_RUN_DIR": str(runtime), "ROBOCUP_MATCH_PYTHON": sys.executable,
           "KMP_DUPLICATE_LIB_OK": "TRUE", "CORE_BRIDGES": "", "CORE_SEATS_PER_TEAM": ""}

    def invoke(*args, env=env):
        return subprocess.run([MATCH_ENTRY, *map(str, args)], cwd=tmp_path, env=env,
                              capture_output=True, text=True, timeout=30)

    return invoke, runtime


def test_start_match_rejects_software_workbench_arguments(match_cli):
    invoke, runtime = match_cli
    for option in ("--robots=1", "--no-3d", "--ou=unmanaged"):
        result = invoke(option)
        assert result.returncode == 2
        assert "unsupported native match option" in result.stderr
    assert not runtime.exists()


def test_start_match_rejects_rgbd_rate_below_minimum(match_cli):
    invoke, _ = match_cli
    result = invoke("--rgbd", "--rgbd-hz", "0.2")
    assert result.returncode == 2
    assert "--rgbd-hz must be finite and at least 0.25" in result.stderr
