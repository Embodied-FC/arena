"""Create and check files reserved for the account running Arena."""

from contextlib import contextmanager
import os
from pathlib import Path
import secrets
import shutil
import stat
import tempfile

if os.name == "nt":
    from . import _windows_security


def private_mkdir(path: Path) -> None:
    if os.name == "nt":
        _windows_security.private_mkdir(path)
    else:
        path.mkdir(mode=0o700)
        try:
            path.chmod(0o700)
        except BaseException:
            path.rmdir()
            raise


def private_write(path: Path, data: bytes) -> None:
    """Create a new file with private permissions before writing any data."""
    if os.name == "nt":
        fd = _windows_security.open_private_file(path)
    else:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        if os.name != "nt":
            os.fchmod(stream.fileno(), 0o600)
        stream.write(data)


def require_private(path: Path, *, directory: bool = False, exact: bool = True) -> None:
    info = path.lstat()
    kind, mode = (stat.S_ISDIR, 0o700) if directory else (stat.S_ISREG, 0o600)
    private = False
    if kind(info.st_mode):
        if os.name == "nt":
            private = (not info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                       and _windows_security.is_private_path(path))
        else:
            permissions = stat.S_IMODE(info.st_mode)
            private = info.st_uid == os.geteuid() and (
                permissions == mode if exact else not permissions & 0o077
            )
    if not private:
        raise ValueError(f"Path must be owned by this account and private: {path}")


@contextmanager
def private_temporary_directory(*, prefix: str, dir: Path | str | None = None):
    if os.name != "nt":
        with tempfile.TemporaryDirectory(prefix=prefix, dir=dir) as name:
            yield Path(name)
        return
    parent = Path(tempfile.gettempdir() if dir is None else dir)
    while True:
        path = parent / (prefix + secrets.token_hex(8))
        try:
            private_mkdir(path)
            break
        except FileExistsError:
            continue
    try:
        yield path
    finally:
        shutil.rmtree(path)
