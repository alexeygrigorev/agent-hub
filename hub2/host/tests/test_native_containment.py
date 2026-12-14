import ctypes
from ctypes import wintypes
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from agent_hub_host import native_containment


NATIVE_ID = '11111111-1111-4111-8111-111111111111'


class NativeContainmentTests(unittest.TestCase):
    def test_linux_missing_registry_cannot_hide_a_live_native_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertTrue(native_containment._linux_scope_missing(NATIVE_ID, root))
            scope = root / 'user.slice' / f'aplexer-workload-{NATIVE_ID}.scope'
            scope.mkdir(parents=True)
            (scope / 'cgroup.events').write_text('populated 1\n', encoding='ascii')
            self.assertFalse(native_containment._linux_scope_missing(NATIVE_ID, root))
            with self.assertRaises(FileNotFoundError):
                native_containment._linux_scope_missing(NATIVE_ID, root / 'unavailable')

    def test_windows_only_missing_jobs_are_positive_absence(self):
        kernel = Mock()
        kernel.OpenJobObjectW.return_value = 123
        self.assertFalse(native_containment._windows_jobs_missing(NATIVE_ID, kernel, Mock()))
        kernel.CloseHandle.assert_called_once_with(123)
        kernel.OpenJobObjectW.return_value = None
        self.assertFalse(native_containment._windows_jobs_missing(NATIVE_ID, kernel, lambda: 5))
        self.assertTrue(native_containment._windows_jobs_missing(NATIVE_ID, kernel, lambda: 2))
        self.assertEqual(kernel.OpenJobObjectW.call_args.args[2], f'Global\\aplexer-{NATIVE_ID}')

    def test_windows_disconnected_session_prevents_inference_from_local_namespace(self):
        kernel, terminal = Mock(), Mock()
        session = native_containment._WindowsSession

        def current(_pid, output):
            ctypes.cast(output, ctypes.POINTER(wintypes.DWORD))[0] = 3
            return True

        kernel.ProcessIdToSessionId.side_effect = current
        for disconnected in [False, True]:
            rows = [session(0, None, 4), session(3, None, 0), session(65536, None, 6)]
            if disconnected:
                rows.append(session(4, None, 4))
            buffer = (session * len(rows))(*rows)

            def enumerate_sessions(_server, _reserved, _version, output, count):
                ctypes.cast(output, ctypes.POINTER(ctypes.POINTER(session)))[0] = buffer
                ctypes.cast(count, ctypes.POINTER(wintypes.DWORD))[0] = len(rows)
                return True

            terminal.WTSEnumerateSessionsW.side_effect = enumerate_sessions
            self.assertEqual(native_containment._windows_job_namespace(kernel, terminal), not disconnected)
