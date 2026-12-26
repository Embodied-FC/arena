#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import signal
import stat
import subprocess
import tempfile
from pathlib import Path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Launch a detached background process and record its pid.")
    parser.add_argument("--cwd", type=Path, required=True)
    parser.add_argument("--log-file", type=Path, required=True)
    parser.add_argument("--pid-file", type=Path, required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        raise SystemExit("missing command")

    args.log_file.parent.mkdir(parents=True, exist_ok=True)
    args.pid_file.parent.mkdir(parents=True, exist_ok=True)

    try:
        pid_mode = args.pid_file.lstat().st_mode
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(pid_mode):
            raise OSError(f"PID path is not a regular file: {args.pid_file}")

    # Create the staging file before launch and publish only a complete PID.
    staged_pid = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=args.pid_file.parent, prefix=".pid-", delete=False
    )
    staged_path = Path(staged_pid.name)
    proc = None
    try:
        with staged_pid, args.log_file.open("wb") as log_handle:
            proc = subprocess.Popen(
                command,
                cwd=str(args.cwd),
                env=os.environ.copy(),
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
            staged_pid.write(f"{proc.pid}\n")
        staged_path.replace(args.pid_file)
    except BaseException as failure:
        try:
            if proc is not None and (isinstance(failure, Exception) or staged_path.exists()):
                # A completed rename means the PID has already been published.
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
        except OSError as cleanup_error:
            failure.add_note(f"Could not reap unregistered process: {cleanup_error}")
        finally:
            try:
                staged_path.unlink(missing_ok=True)
            except OSError as cleanup_error:
                failure.add_note(f"Could not remove staged PID file: {cleanup_error}")
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
