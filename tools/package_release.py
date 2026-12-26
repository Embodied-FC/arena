"""Build a portable, body-free Arena distribution from clean CPython and wheel trees."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory
import tomllib

from package_hardware_host import EXECUTABLES, ROOT, source_bytes, sources, write_files


ENTRY = b"""#!/bin/sh
set -eu
root=$(CDPATH= cd -P "$(dirname "$0")" && pwd)
unset PYTHONHOME PYTHONPATH
export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
case "${1:-}" in
  '') set -- launcher ;;
  match|seat_identity|export_replay)
    script=$1
    shift
    exec "$root/.venv/bin/python" "$root/launcher/$script.py" "$@" ;;
esac
exec "$root/.venv/bin/python" "$root/launcher/arena-server" "$@"
"""

DOCKERFILE = b"""FROM scratch
COPY --chmod=755 arena-gc /usr/local/bin/arena-gc
COPY LICENSE THIRD_PARTY_NOTICES.txt /usr/share/doc/arena-gc/
COPY notices/ /usr/share/doc/arena-gc/notices/
USER 65532:65532
ENTRYPOINT ["/usr/local/bin/arena-gc"]
"""

LIB = "lib/python3.11"
WHEELS = {"msgpack", "mujoco_core", "numpy", "pyyaml", "websockets"}
MODULES = {"_yaml", "yaml", "msgpack", "mujoco", "mujoco_core.libs", "numpy", "websockets"}


def runtime(python, deps, mac):
    yield ".venv/bin/python", source_bytes(python / "bin/python3.11", python)
    if not mac:
        lib = "lib/libpython3.11.so.1.0"
        yield ".venv/" + lib, source_bytes(python / lib, python)

    metadata = {p.name for p in deps.glob("*.dist-info")}
    if {name.split("-")[0] for name in metadata} != WHEELS or len(metadata) != len(WHEELS):
        raise ValueError(f"Expected a clean host dependency directory; got {sorted(metadata)}")
    if any((deps / name).exists() for name in ("numpy.libs", "numpy/.dylibs")):
        raise ValueError("Use NumPy with Accelerate (macOS) or built-in LAPACK (Linux)")
    for base, dest in ((python / LIB, LIB), (deps, LIB + "/site-packages")):
        for path in sorted(base.rglob("*")):
            rel = path.relative_to(base)
            if not path.is_file() or {"__pycache__", "tests", "test", "testdata"} & set(rel.parts):
                continue
            if base == deps:
                package = rel.parts[0]
                if package in metadata:
                    if rel.parts[1] not in {"licenses", "METADATA", "WHEEL"}:
                        continue
                elif (package not in MODULES or path.name.endswith("_test.py")
                      or any(part.endswith(".app") for part in rel.parts)
                      or not (path.suffix in {".py", ".so", ".dylib"} or path.name.startswith("libmujoco.so."))):
                    continue
            elif (rel.parts[0] in {"site-packages", "ensurepip", "idlelib", "tkinter", "turtledemo"}
                  or path.name.startswith("_tkinter") or path.suffix not in {".py", ".so", ".txt"}):
                continue
            data = source_bytes(path, base)
            if base != deps and path.name.startswith("_sysconfigdata_"):
                # uv records the install directory, but the release can be moved.
                data = data.replace(str(python.resolve()).encode(), b"@ARENA_RUNTIME@")
                data += b"""
import sys
for key, value in build_time_vars.items():
    if isinstance(value, str):
        build_time_vars[key] = value.replace("@ARENA_RUNTIME@", sys.base_prefix)
"""
            yield f".venv/{dest}/{rel.as_posix()}", data


def host_files(gc_binary):
    for name, data in sources(gc_binary, None):
        if name.startswith(("tests/", "examples/", "docs/")) or name in {
            "tools/build_batch_pd.sh", "efc_arena/core/backends/mujoco/batch_pd.c", "requirements/hardware.txt",
        }:
            continue
        yield name, data
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    yield "VERSION", f"{version}\n".encode()
    yield "README.md", source_bytes(ROOT / "docs/BINARY.md")
    yield "gc/Dockerfile", DOCKERFILE


def release_files(args):
    yield from host_files(args.mac_gc or args.linux_gc)
    yield "arena", ENTRY
    yield "gc/arena-gc", args.linux_gc.read_bytes()
    for prefix in ("RUST-", "MUSL-", "GCC-"):
        notices = sorted(args.gc_notices.glob(prefix + "*"))
        if not notices:
            raise ValueError(f"Missing {prefix} notice")
        for path in notices:
            yield "gc/notices/" + path.name, source_bytes(path, args.gc_notices)
    if args.mac_gc:
        yield "notices/RUST-macOS.html", args.mac_notice.read_bytes()
    if not (args.python_notices / "LICENSE.cpython.txt").is_file():
        raise ValueError("Missing python-build-standalone licenses")
    for path in sorted(args.python_notices.glob("LICENSE.*.txt")):
        yield "notices/python/" + path.name, source_bytes(path, args.python_notices)
    yield from runtime(args.python, args.deps, bool(args.mac_gc))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    for flag in ("python", "deps", "linux-gc", "gc-notices", "python-notices"):
        parser.add_argument("--" + flag, type=Path, required=True)
    parser.add_argument("--mac-gc", type=Path, help="macOS host executable; Linux GC is still needed for Docker")
    parser.add_argument("--mac-notice", type=Path, help="macOS Rust COPYRIGHT-library.html")
    args = parser.parse_args()
    if bool(args.mac_gc) != bool(args.mac_notice):
        parser.error("--mac-gc and --mac-notice must be supplied together")
    with TemporaryDirectory(dir=args.output.parent) as directory:
        staged = Path(directory) / "arena.tar.gz"
        write_files(staged, release_files(args), EXECUTABLES | {"arena", ".venv/bin/python", "gc/arena-gc"})
        args.output.hardlink_to(staged)
