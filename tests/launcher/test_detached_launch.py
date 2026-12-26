import errno
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest


LAUNCHER = Path(__file__).resolve().parents[2] / "launcher/_detached_launch.py"


def launcher_args(directory, *command):
    return [
        str(LAUNCHER), "--cwd", str(directory), "--log-file", str(directory / "service.log"),
        "--pid-file", str(directory / "service.pid"), "--", *command,
    ]


def test_invalid_pid_target_prevents_launch(tmp_path):
    pid_path = tmp_path / "service.pid"
    pid_path.mkdir()
    result = subprocess.run(
        [sys.executable, *launcher_args(tmp_path, sys.executable, "-c", "raise AssertionError")],
        capture_output=True, text=True, timeout=5,
    )
    assert result.returncode != 0
    assert "PID path is not a regular file" in result.stderr
    assert not (tmp_path / "service.log").exists()
    assert pid_path.is_dir()


@pytest.mark.skipif(os.name == "nt", reason="exercises POSIX fork and process groups")
def test_failed_pid_publication_preserves_old_pid_and_kills_group(tmp_path, monkeypatch):
    import fcntl
    import runpy

    pid_path = tmp_path / "service.pid"
    pid_path.write_text("99\n")
    worker = """
import fcntl, os, signal
from pathlib import Path
if os.fork() == 0:
    with open('child.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        Path('ready').touch()
        signal.pause()
signal.pause()
"""
    pgid = None

    def reject_publish(staged_path, target):
        nonlocal pgid
        pgid = int(staged_path.read_text())
        deadline = time.monotonic() + 5
        while not (tmp_path / "ready").exists():
            assert time.monotonic() < deadline, "descendant did not start"
            time.sleep(0.01)
        assert target == pid_path
        assert target.read_text() == "99\n"
        raise OSError(errno.ENOSPC, "injected failure publishing PID")

    monkeypatch.setattr(Path, "replace", reject_publish)
    monkeypatch.setattr(sys, "argv", launcher_args(tmp_path, sys.executable, "-c", worker))
    try:
        with pytest.raises(OSError, match="injected failure publishing PID"):
            runpy.run_path(str(LAUNCHER), run_name="__main__")
        assert pid_path.read_text() == "99\n"
        assert not list(tmp_path.glob(".pid-*"))
        with (tmp_path / "child.lock").open() as lock:
            deadline = time.monotonic() + 5
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    assert time.monotonic() < deadline, "descendant outlived launch failure"
                    time.sleep(0.01)
    finally:
        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
