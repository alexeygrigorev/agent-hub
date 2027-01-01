"""Read-only kernel checks for a capped aplexer workload missing from its registry."""

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import sys
import time
import uuid


_CGROUP_ROOT = Path('/sys/fs/cgroup')


def _raise_walk_error(error):
    raise error


def _linux_scope_missing(native_id, root=_CGROUP_ROOT):
    expected = f'aplexer-workload-{native_id}.scope'
    deadline = time.monotonic() + 1
    for index, (_, dirs, _) in enumerate(os.walk(root, onerror=_raise_walk_error)):
        if expected in dirs or index >= 8192 or time.monotonic() > deadline:
            return False
    return True


def _full_linux_hierarchy():
    if not Path('/proc/self/ns/cgroup').samefile('/proc/1/ns/cgroup'):
        return False
    for line in Path('/proc/self/mountinfo').read_text(encoding='ascii').splitlines():
        mount, _, backing = line.partition(' - ')
        fields = mount.split()
        if fields[4] == str(_CGROUP_ROOT):
            return fields[3] == '/' and backing.startswith('cgroup2 ')
    return False


class _WindowsSession(ctypes.Structure):
    _fields_ = [('id', wintypes.DWORD), ('station', wintypes.LPWSTR), ('state', ctypes.c_int)]


def _windows_sessions(kernel, terminal):
    current = wintypes.DWORD()
    if not kernel.ProcessIdToSessionId(os.getpid(), ctypes.byref(current)):
        return None
    sessions = ctypes.POINTER(_WindowsSession)()
    count = wintypes.DWORD()
    if not terminal.WTSEnumerateSessionsW(None, 0, 1, ctypes.byref(sessions), ctypes.byref(count)):
        return None
    try:
        # Jobs created by the per-user daemon are local to its Windows
        # session. A disconnected/RDP session can still own a live job.
        if not sessions or not 1 <= count.value <= 256:
            return None
        interactive = {sessions[i].id for i in range(count.value)
                       if sessions[i].id and sessions[i].state != 6}  # WTSListen
        return frozenset(interactive) if current.value in interactive or (current.value == 0 and interactive) else None
    finally:
        terminal.WTSFreeMemory(sessions)


class _UnicodeString(ctypes.Structure):
    _fields_ = [('length', wintypes.USHORT), ('maximum', wintypes.USHORT), ('buffer', wintypes.LPWSTR)]


class _ObjectAttributes(ctypes.Structure):
    _fields_ = [('length', wintypes.ULONG), ('root', wintypes.HANDLE),
                ('name', ctypes.POINTER(_UnicodeString)), ('attributes', wintypes.ULONG),
                ('security', ctypes.c_void_p), ('quality', ctypes.c_void_p)]


def _job_name_absent(name, kernel):
    # Win32 Local only addresses the caller's session. Query other sessions
    # by absolute NT object name, with the same read-only JOB_OBJECT_QUERY.
    open_job = ctypes.WinDLL('ntdll').NtOpenJobObject
    open_job.argtypes = [ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, ctypes.POINTER(_ObjectAttributes)]
    open_job.restype = wintypes.LONG
    size = len(name.encode('utf-16-le'))
    string = _UnicodeString(size, size + 2, name)
    attrs = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), None, ctypes.pointer(string), 64, None, None)
    handle = wintypes.HANDLE()
    status = open_job(ctypes.byref(handle), 4, ctypes.byref(attrs))
    if handle:
        kernel.CloseHandle(handle)
        return False
    return (status & 0xffffffff) == 0xC0000034  # STATUS_OBJECT_NAME_NOT_FOUND only


def _windows_absent(native_id, kernel, terminal):
    sessions = _windows_sessions(kernel, terminal)
    if sessions is None or not _windows_jobs_missing(native_id, kernel, ctypes.get_last_error):
        return False
    for session in sessions:
        if not _job_name_absent(rf'\Sessions\{session}\BaseNamedObjects\aplexer-{native_id}', kernel):
            return False
    return sessions == _windows_sessions(kernel, terminal)


def _windows_jobs_missing(native_id, kernel, last_error):
    for prefix in ('Local', 'Global'):
        handle = kernel.OpenJobObjectW(0x0004, False, f'{prefix}\\aplexer-{native_id}')  # JOB_OBJECT_QUERY
        if handle:
            kernel.CloseHandle(handle)
            return False
        if last_error() != 2:  # ERROR_FILE_NOT_FOUND; access errors retain custody.
            return False
    return True


def missing(native_id):
    """Return qualified containment evidence, or None for present/unknown."""
    try:
        canonical = str(uuid.UUID(native_id))
        if native_id.lower() != canonical:
            return None
        if sys.platform == 'linux' and _full_linux_hierarchy() and _linux_scope_missing(canonical):
            return 'linux_cgroup_absent'
        if sys.platform == 'win32':
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            terminal = ctypes.WinDLL('wtsapi32', use_last_error=True)
            kernel.OpenJobObjectW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
            kernel.OpenJobObjectW.restype = wintypes.HANDLE
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
            terminal.WTSEnumerateSessionsW.argtypes = [
                wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                ctypes.POINTER(ctypes.POINTER(_WindowsSession)), ctypes.POINTER(wintypes.DWORD),
            ]
            terminal.WTSFreeMemory.argtypes = [ctypes.c_void_p]
            terminal.WTSFreeMemory.restype = None
            if _windows_absent(canonical, kernel, terminal):
                return 'windows_job_absent'
    except (AttributeError, OSError, TypeError, ValueError):
        pass
    return None
