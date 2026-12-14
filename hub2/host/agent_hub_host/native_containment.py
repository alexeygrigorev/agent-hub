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


def _windows_job_namespace(kernel, terminal):
    current = wintypes.DWORD()
    if not kernel.ProcessIdToSessionId(os.getpid(), ctypes.byref(current)):
        return False
    sessions = ctypes.POINTER(_WindowsSession)()
    count = wintypes.DWORD()
    if not terminal.WTSEnumerateSessionsW(None, 0, 1, ctypes.byref(sessions), ctypes.byref(count)):
        return False
    try:
        # Jobs created by the per-user daemon are local to its Windows
        # session. A disconnected/RDP session can still own a live job.
        if not sessions or not 1 <= count.value <= 256:
            return False
        interactive = {sessions[i].id for i in range(count.value)
                       if sessions[i].id and sessions[i].state != 6}  # WTSListen
        return interactive == {current.value}
    finally:
        terminal.WTSFreeMemory(sessions)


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
            if _windows_job_namespace(kernel, terminal) and _windows_jobs_missing(canonical, kernel, ctypes.get_last_error):
                return 'windows_job_absent'
    except (AttributeError, OSError, TypeError, ValueError):
        pass
    return None
