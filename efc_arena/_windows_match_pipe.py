"""One JSON request/reply per connection on a local, owner-only named pipe."""

import _winapi
from hashlib import sha256
from threading import Event, Thread
from time import monotonic

from ._windows_security import is_private_pipe, open_private_pipe

_REQUEST_LIMIT = 65_536
_REPLY_LIMIT = 1024 * 1024
_SECURITY_SQOS_PRESENT = 0x100000
_SECURITY_IDENTIFICATION = 0x010000


def _address(attempt_id, token):
    name = sha256(f"{attempt_id}\0{token}".encode("utf-8")).hexdigest()
    return rf"\\.\pipe\efc-match-{name}"


def _finish(overlapped, deadline=None, stop=None):
    """Wait for one overlapped operation, cancelling pending I/O before returning."""
    try:
        while True:
            if stop is not None and stop.is_set():
                raise InterruptedError("Match control pipe is closing")
            if deadline is None:
                milliseconds = 50
            else:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("Match control pipe timed out")
                milliseconds = max(1, int(remaining * 1000))
                if stop is not None:
                    milliseconds = min(50, milliseconds)
            if _winapi.WaitForSingleObject(overlapped.event, milliseconds) == _winapi.WAIT_OBJECT_0:
                # CPython signals the event itself if the client connected before
                # ConnectNamedPipe. Use its blocking result path for this case, as
                # multiprocessing.PipeListener does after waiting on the event.
                return overlapped.GetOverlappedResult(True)
    except BaseException:
        overlapped.cancel()
        overlapped.GetOverlappedResult(True)
        raise


def _read(handle, limit, deadline, stop=None):
    overlapped, _ = _winapi.ReadFile(handle, limit + 1, overlapped=True)
    size, error = _finish(overlapped, deadline, stop)
    if error == _winapi.ERROR_MORE_DATA:
        raise ValueError("Match control pipe message has an invalid size")
    if error:
        raise OSError(f"Match control pipe read failed (Windows error {error})")
    if not 0 < size <= limit:
        raise ValueError("Match control pipe message has an invalid size")
    return overlapped.getbuffer()


def _send(handle, data, deadline, stop=None):
    overlapped, _ = _winapi.WriteFile(handle, data, overlapped=True)
    size, error = _finish(overlapped, deadline, stop)
    if error or size != len(data):
        raise OSError(f"Match control pipe write failed (Windows error {error})")


def exchange(attempt_id, token, data, timeout):
    if not 0 < len(data) <= _REQUEST_LIMIT:
        raise ValueError("Match control pipe request has an invalid size")
    deadline = monotonic() + timeout
    address = _address(attempt_id, token)
    flags = _winapi.FILE_FLAG_OVERLAPPED | _SECURITY_SQOS_PRESENT | _SECURITY_IDENTIFICATION
    while True:
        try:
            # Identification level prevents a pipe server from impersonating the client.
            handle = _winapi.CreateFile(address, _winapi.GENERIC_READ | _winapi.GENERIC_WRITE, 0,
                                       _winapi.NULL, _winapi.OPEN_EXISTING, flags, _winapi.NULL)
            break
        except OSError as exc:
            remaining = deadline - monotonic()
            if exc.winerror != _winapi.ERROR_PIPE_BUSY or remaining <= 0:
                raise
            _winapi.WaitNamedPipe(address, max(1, int(remaining * 1000)))
    try:
        if not is_private_pipe(handle):
            raise PermissionError("Match control pipe is not private to this account")
        _winapi.SetNamedPipeHandleState(handle, _winapi.PIPE_READMODE_MESSAGE, None, None)
        _send(handle, data, deadline)
        return _read(handle, _REPLY_LIMIT, deadline)
    finally:
        _winapi.CloseHandle(handle)


class MatchPipe:
    def __init__(self, attempt_id, token, reply):
        self._address = _address(attempt_id, token)
        self._reply = reply
        self._stop = Event()
        first = self._open(first=True)
        self._thread = Thread(target=self._serve, args=(first,), name="arena-match-control", daemon=True)
        try:
            self._thread.start()
        except BaseException:
            _winapi.CloseHandle(first)
            raise

    def _open(self, *, first):
        return open_private_pipe(self._address, first=first, request_limit=_REQUEST_LIMIT + 1,
                                 reply_limit=_REPLY_LIMIT + 1)

    def _serve(self, handle):
        try:
            while not self._stop.is_set():
                try:
                    overlapped = _winapi.ConnectNamedPipe(handle, overlapped=True)
                    _, error = _finish(overlapped, stop=self._stop)
                    if error:
                        raise OSError(f"Match control pipe accept failed (Windows error {error})")
                    data = _read(handle, _REQUEST_LIMIT, monotonic() + 2, self._stop)
                    response = self._reply(data)
                    if len(response) <= _REPLY_LIMIT:
                        _send(handle, response, monotonic() + 2, self._stop)
                        # The client closes after it reads the reply; keep the server
                        # handle alive until then so unread pipe data isn't discarded.
                        _read(handle, 1, monotonic() + 2, self._stop)
                except InterruptedError:
                    break
                except (OSError, ValueError):
                    # Malformed data, timeouts and disconnects only end this request.
                    pass
                if self._stop.is_set():
                    break
                # Keep the name reserved and a fresh instance available while closing
                # the old connection. Never reuse an instance with unread client data.
                next_handle = self._open(first=False)
                _winapi.CloseHandle(handle)
                handle = next_handle
        finally:
            _winapi.CloseHandle(handle)

    def close(self):
        self._stop.set()
        self._thread.join()
