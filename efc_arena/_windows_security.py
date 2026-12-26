"""Apply and verify an owner-only Windows security descriptor at object creation."""

from contextlib import contextmanager
import ctypes as C
from ctypes import wintypes as W
from functools import lru_cache
import msvcrt
import os

_kernel = C.WinDLL("kernel32", use_last_error=True)
_advapi = C.WinDLL("advapi32", use_last_error=True)
_pointer = C.c_void_p
_pointer_out = C.POINTER(_pointer)
_invalid_handle = _pointer(-1).value
_owner_and_dacl = 0x00000005  # OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION
_file_object = 1
_kernel_object = 6


def _function(dll, name, result, *arguments):
    function = getattr(dll, name)
    function.restype = result
    function.argtypes = arguments
    return function


class _SecurityAttributes(C.Structure):
    _fields_ = [("length", W.DWORD), ("descriptor", _pointer), ("inherit_handle", W.BOOL)]


class _Acl(C.Structure):
    _fields_ = [("revision", W.BYTE), ("padding", W.BYTE), ("size", W.WORD),
                ("ace_count", W.WORD), ("padding2", W.WORD)]


_current_process = _function(_kernel, "GetCurrentProcess", W.HANDLE)
_close_handle = _function(_kernel, "CloseHandle", W.BOOL, W.HANDLE)
_local_free = _function(_kernel, "LocalFree", _pointer, _pointer)
_open_token = _function(_advapi, "OpenProcessToken", W.BOOL, W.HANDLE, W.DWORD, _pointer_out)
_token_info = _function(_advapi, "GetTokenInformation", W.BOOL, W.HANDLE, C.c_int,
                        _pointer, W.DWORD, C.POINTER(W.DWORD))
_sid_to_string = _function(_advapi, "ConvertSidToStringSidW", W.BOOL, _pointer, _pointer_out)
_sddl_to_descriptor = _function(_advapi, "ConvertStringSecurityDescriptorToSecurityDescriptorW",
                                W.BOOL, W.LPCWSTR, W.DWORD, _pointer_out, C.POINTER(W.DWORD))
_get_ace = _function(_advapi, "GetAce", W.BOOL, _pointer, W.DWORD, _pointer_out)
_equal_sid = _function(_advapi, "EqualSid", W.BOOL, _pointer, _pointer)
_get_control = _function(_advapi, "GetSecurityDescriptorControl", W.BOOL,
                         _pointer, C.POINTER(W.WORD), C.POINTER(W.DWORD))
_get_path_security = _function(_advapi, "GetNamedSecurityInfoW", W.DWORD, W.LPCWSTR, C.c_int,
                               W.DWORD, _pointer_out, _pointer_out, _pointer_out, _pointer_out, _pointer_out)
_get_handle_security = _function(_advapi, "GetSecurityInfo", W.DWORD, W.HANDLE, C.c_int,
                                 W.DWORD, _pointer_out, _pointer_out, _pointer_out, _pointer_out, _pointer_out)
_create_directory = _function(_kernel, "CreateDirectoryW", W.BOOL, W.LPCWSTR, C.POINTER(_SecurityAttributes))
_create_file = _function(_kernel, "CreateFileW", W.HANDLE, W.LPCWSTR, W.DWORD, W.DWORD,
                         C.POINTER(_SecurityAttributes), W.DWORD, W.DWORD, W.HANDLE)
_create_pipe = _function(_kernel, "CreateNamedPipeW", W.HANDLE, W.LPCWSTR, W.DWORD, W.DWORD,
                         W.DWORD, W.DWORD, W.DWORD, W.DWORD, C.POINTER(_SecurityAttributes))


def _check(ok):
    if not ok:
        raise C.WinError(C.get_last_error())


def _sid_string(sid):
    text = _pointer()
    _check(_sid_to_string(sid, C.byref(text)))
    try:
        return C.wstring_at(text)
    finally:
        _local_free(text)


@lru_cache(maxsize=1)
def _user_sid():
    token = _pointer()
    _check(_open_token(_current_process(), 0x0008, C.byref(token)))  # TOKEN_QUERY
    try:
        size = W.DWORD()
        _token_info(token, 1, None, 0, C.byref(size))  # TokenUser
        if size.value == 0:
            raise C.WinError(C.get_last_error())
        data = C.create_string_buffer(size.value)
        _check(_token_info(token, 1, data, size, C.byref(size)))
        return _sid_string(_pointer.from_buffer(data))  # TOKEN_USER.User.Sid
    finally:
        _close_handle(token)


@contextmanager
def _owner_only(*, directory=False):
    sid = _user_sid()
    flags = "OICI" if directory else ""  # Object and container inheritance.
    descriptor = _pointer()
    sddl = f"O:{sid}D:P(A;{flags};FA;;;{sid})"
    _check(_sddl_to_descriptor(sddl, 1, C.byref(descriptor), None))
    try:
        attributes = _SecurityAttributes(C.sizeof(_SecurityAttributes), descriptor, False)
        yield C.byref(attributes)
    finally:
        _local_free(descriptor)


def _is_private(get_security, value, object_type):
    owner, dacl, descriptor = _pointer(), _pointer(), _pointer()
    status = get_security(value, object_type, _owner_and_dacl, C.byref(owner), None,
                          C.byref(dacl), None, C.byref(descriptor))
    try:
        if status:
            raise C.WinError(status)
        if not owner or not dacl or _sid_string(owner) != _user_sid():
            return False
        control, revision = W.WORD(), W.DWORD()
        _check(_get_control(descriptor, C.byref(control), C.byref(revision)))
        if not control.value & 0x1000:  # SE_DACL_PROTECTED: no inherited permissions.
            return False
        if _Acl.from_address(dacl.value).ace_count != 1:
            return False
        ace = _pointer()
        _check(_get_ace(dacl, 0, C.byref(ace)))
        # An ordinary ACCESS_ALLOWED_ACE contains header (4), access mask (4), then SID.
        return (C.c_ubyte.from_address(ace.value).value == 0
                and _equal_sid(owner, ace.value + 8))
    finally:
        if descriptor:
            _local_free(descriptor)


def is_private_path(path):
    return _is_private(_get_path_security, os.fspath(path), _file_object)


def is_private_pipe(handle):
    return _is_private(_get_handle_security, handle, _kernel_object)


def private_mkdir(path):
    with _owner_only(directory=True) as attributes:
        _check(_create_directory(os.fspath(path), attributes))
    try:
        if not is_private_path(path):
            raise PermissionError(f"Could not make directory private: {path}")
    except BaseException:
        path.rmdir()
        raise


def open_private_file(path):
    with _owner_only() as attributes:
        # GENERIC_WRITE | READ_CONTROL, CREATE_NEW, FILE_ATTRIBUTE_NORMAL.
        handle = _create_file(os.fspath(path), 0x40020000, 0, attributes, 1, 0x80, None)
        _check(handle != _invalid_handle)
    try:
        if not _is_private(_get_handle_security, handle, _file_object):
            raise PermissionError(f"Could not make file private: {path}")
        return msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
    except BaseException:
        _close_handle(handle)
        path.unlink()
        raise


def open_private_pipe(address, *, first, request_limit, reply_limit):
    # Duplex, overlapped, first instance must not already exist.
    mode = 0x40000003 | (0x00080000 if first else 0)
    # Message type/read mode, blocking overlapped I/O, reject remote clients.
    pipe_mode = 0x0000000E
    with _owner_only() as attributes:
        handle = _create_pipe(address, mode, pipe_mode, 2, reply_limit, request_limit, 1000, attributes)
        _check(handle != _invalid_handle)
    try:
        if first and not is_private_pipe(handle):
            raise PermissionError("Could not make the Match control pipe private")
        return handle
    except BaseException:
        _close_handle(handle)
        raise
