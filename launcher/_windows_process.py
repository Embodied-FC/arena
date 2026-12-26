"""Win32 process and instance primitives used by the native launcher."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import errno
import msvcrt
import os
import time


_k32 = ctypes.WinDLL("kernel32", use_last_error=True)


def _api(name, result, *args):
    call = getattr(_k32, name)
    call.restype, call.argtypes = result, args
    return call


_close = _api("CloseHandle", wintypes.BOOL, wintypes.HANDLE)
_open = _api("OpenProcess", wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_wait = _api("WaitForSingleObject", wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD)
_times = _api("GetProcessTimes", wintypes.BOOL, wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4))


def process_stamp(pid):
    """Return the creation time of a live process. A recycled PID gets a different stamp."""
    if not 1 < pid <= 0xFFFFFFFF:
        return None
    handle = _open(0x101000, False, pid)  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        creation, exit_time, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if _times(handle, creation, exit_time, kernel, user) and _wait(handle, 0) == 0x102:  # WAIT_TIMEOUT
            return creation.dwHighDateTime << 32 | creation.dwLowDateTime
        return None
    finally:
        _close(handle)


class _BasicLimit(ctypes.Structure):
    _fields_ = [
        ("per_process_user_time", ctypes.c_longlong), ("per_job_user_time", ctypes.c_longlong),
        ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
        ("max_working_set", ctypes.c_size_t), ("active_process_limit", wintypes.DWORD),
        ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD),
    ]


class _ExtendedLimit(ctypes.Structure):
    _fields_ = [
        ("basic", _BasicLimit), ("io_counters", ctypes.c_ulonglong * 6),
        ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
        ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t),
    ]


_create_job = _api("CreateJobObjectW", wintypes.HANDLE, ctypes.c_void_p, wintypes.LPCWSTR)
_set_job = _api("SetInformationJobObject", wintypes.BOOL, wintypes.HANDLE, ctypes.c_int,
                ctypes.c_void_p, wintypes.DWORD)
_assign_job = _api("AssignProcessToJobObject", wintypes.BOOL, wintypes.HANDLE, wintypes.HANDLE)
_current_process = _api("GetCurrentProcess", wintypes.HANDLE)
_job = None


def watch_console(stop):
    """Cancel a foreground command when its native console entry is terminated."""
    from threading import Thread

    parent = os.getppid()
    if os.environ.pop("EFC_ARENA_WINDOWS_PARENT", None) != str(parent):
        return
    handle = _open(0x100000, False, parent)  # SYNCHRONIZE
    if not handle:
        stop.set()
        return

    def watch():
        try:
            _wait(handle, 0xFFFFFFFF)  # INFINITE
            stop.set()
        finally:
            _close(handle)

    Thread(target=watch, name="arena-console", daemon=True).start()


def contain_children():
    """Keep descendants in a job owned by this process until it exits."""
    global _job
    if _job is not None:
        return
    handle = _create_job(None, None)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    limit = _ExtendedLimit()
    limit.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not (_set_job(handle, 9, ctypes.byref(limit), ctypes.sizeof(limit))  # JobObjectExtendedLimitInformation
            and _assign_job(handle, _current_process())):
        error = ctypes.WinError(ctypes.get_last_error())
        _close(handle)
        raise error
    # Non-inheritable. Windows closes it even if this process is forcibly stopped.
    _job = handle


@contextmanager
def instance_lock(file):
    file.seek(0)
    while True:
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            break
        except OSError as exc:
            if exc.errno != errno.EACCES:
                raise
            time.sleep(0.1)
    try:
        yield
    finally:
        file.seek(0)
        msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
