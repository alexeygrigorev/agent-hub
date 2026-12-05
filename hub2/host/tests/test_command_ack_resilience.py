"""Intake 8759991d: prompt send/capture acks, 502-tolerant flush, loud native exit evidence."""
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent_hub_host.agent import Bridge, Journal
from agent_hub_host.client import ApiError


class StopServe(BaseException):
    pass


def _bridge(journal, socket, request):
    bridge = Bridge.__new__(Bridge)
    bridge.client = SimpleNamespace(socket=lambda _: socket, request=request)
    bridge.journal = journal
    bridge.budget_paused_until = bridge.budget_safety_paused_until = 0
    bridge.heartbeat, bridge.reconcile = Mock(), Mock()
    return bridge


class CommandAckTests(unittest.TestCase):
    def _serve_one_command(self, request):
        with tempfile.TemporaryDirectory() as temp:
            journal = Journal(Path(temp) / 'journal.sqlite')
            done = threading.Event()
            threads = []
            command = {'id': 'cmd-1', 'kind': 'send', 'session_id': 'sess-1', 'epoch': 1}
            frames = [json.dumps({'type': 'session.command', 'command': command})]
            def recv(timeout=None):
                if frames:
                    return frames.pop()
                if done.wait(5):
                    raise StopServe()
                raise TimeoutError()
            socket = Mock()
            socket.__enter__ = Mock(return_value=socket)
            socket.__exit__ = Mock(return_value=False)
            socket.recv.side_effect = recv
            bridge = _bridge(journal, socket, request)
            def run(cmd):
                threads.append(threading.current_thread().name)
                done.set()
                return {'delivered': True}
            bridge.command = run
            try:
                with self.assertLogs('agent_hub_host.agent', level='INFO') as logs:
                    with self.assertRaises(StopServe):
                        bridge.serve('machine', [])
                return threads, logs.output, socket
            finally:
                journal.close_thread()

    def test_command_for_idle_session_runs_off_the_receive_loop_and_is_logged(self):
        threads, logs, _ = self._serve_one_command(lambda *a, **k: {})
        self.assertEqual(len(threads), 1)
        self.assertTrue(threads[0].startswith('hub2-command'), threads)
        self.assertTrue(any('Host command received kind=send command_id=cmd-1' in line for line in logs), logs)

    def test_hub_502_on_receipt_flush_keeps_the_socket_and_the_outbox(self):
        def request(method, path, body, key):
            raise ApiError('Hub HTTP 502', 502, None)
        with tempfile.TemporaryDirectory() as temp:
            journal = Journal(Path(temp) / 'journal.sqlite')
            try:
                journal.emit('command:c', '/api/sessions/s/commands/c/ack', {'epoch': 1, 'result': {}})
                bridge = _bridge(journal, Mock(), request)
                with self.assertLogs('agent_hub_host.agent', level='WARNING'):
                    bridge._flush_tolerant()  # must not raise
                self.assertTrue(journal.db.execute('SELECT 1 FROM outbox').fetchone())
                ok = Bridge.__new__(Bridge)
                ok.client = SimpleNamespace(request=lambda *a: {})
                ok.journal = journal
                with self.assertLogs('agent_hub_host.agent', level='INFO') as logs:
                    ok._flush_tolerant()
                self.assertFalse(journal.db.execute('SELECT 1 FROM outbox').fetchone())
                self.assertTrue(any('Host command ack delivered key=command:c' in line for line in logs.output))
            finally:
                journal.close_thread()

    def test_budget_pause_still_propagates_from_tolerant_flush(self):
        with tempfile.TemporaryDirectory() as temp:
            journal = Journal(Path(temp) / 'journal.sqlite')
            try:
                journal.emit('k', '/api/sessions/s/finish', {})
                bridge = _bridge(journal, Mock(), Mock(side_effect=ApiError('paused', 429, None, retry_at=1)))
                with self.assertRaises(ApiError):
                    bridge._flush_tolerant()
            finally:
                journal.close_thread()


class NativeExitDiagnosticTests(unittest.TestCase):
    def test_nonzero_exit_names_the_real_error_and_scrubs_secrets(self):
        bridge = Bridge.__new__(Bridge)
        row = {'session_id': 's1', 'operation_id': 'op', 'native_id': 'n1', 'workspace': '/nonexistent', 'epoch': 1,
               'tag': 't'}
        native = {'exit': {'code': 1, 'reason': 'engine_binary_missing'},
                  'error': 'agy: command not found token=abcdef123456789 here'}
        with self.assertLogs('agent_hub_host.agent', level='ERROR') as logs:
            diagnostic = bridge._exit_diagnostic(row, native, 1)
        self.assertEqual(diagnostic['exit_code'], 1)
        self.assertEqual(diagnostic['exit_reason'], 'engine_binary_missing')
        self.assertIn('command not found', diagnostic['native_error'])
        self.assertNotIn('abcdef123456789', diagnostic['native_error'])
        self.assertIn('NATIVE EXIT NONZERO session=s1', logs.output[0])

    def test_no_underlying_error_is_stated_explicitly_never_silent(self):
        bridge = Bridge.__new__(Bridge)
        row = {'session_id': 's1', 'operation_id': 'op', 'native_id': 'n1', 'workspace': '/nonexistent', 'epoch': 1,
               'tag': 't'}
        with self.assertLogs('agent_hub_host.agent', level='ERROR'):
            diagnostic = bridge._exit_diagnostic(row, {'exit': {'code': 1}}, 1)
        self.assertEqual(diagnostic['detail'], 'no_native_error_reported')
        self.assertIn('output_unavailable', diagnostic)


class InteractiveTombstoneDiagnosticTests(unittest.TestCase):
    NATIVE = 'd6cf9872-8597-48a5-be64-990cdef4db31'

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.workspace = Path(self.dir.name) / 'ws'
        self.workspace.mkdir()
        self.state = Path(self.dir.name) / 'state'
        self.bridge = Bridge.__new__(Bridge)
        self.bridge.launcher = Mock(state_dir=str(self.state))
        self.row = {'session_id': 's1', 'operation_id': 'op', 'native_id': self.NATIVE, 'epoch': 1,
                    'workspace': str(self.workspace), 'tag': 'task-hub2-s1', 'interactive': 1}

    def tombstone(self, native_id=None, **overrides):
        document = {'id': self.NATIVE, 'tag': 'task-hub2-s1', 'workspace': str(self.workspace),
                    'cause': 'finished', 'status': 'complete', 'containment_empty': True,
                    'exit': {'code': 1, 'exited_at_ms': 5}, 'output': list(b'boom token=abcdef123456789\n')}
        document.update(overrides)
        directory = self.state / 'retired-sessions' / (native_id or self.NATIVE)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'tombstone.json').write_text(json.dumps({k: v for k, v in document.items() if v is not None}))
        (directory / 'tombstone.json').chmod(0o600)
        directory.chmod(0o700)

    def diagnose(self, row=None):
        # Windows: retained task output is unreadable (no dir_fd/O_NOFOLLOW).
        with patch('agent_hub_host.task_output.capture_task_output', side_effect=RuntimeError('task_output_unavailable')), \
                self.assertLogs('agent_hub_host.agent', level='ERROR') as logs:
            diagnostic = self.bridge._exit_diagnostic(row or self.row, {'exit': {'code': 1}}, 1)
        return diagnostic, '\n'.join(logs.output)

    def test_exact_tombstone_supplies_safe_evidence_without_raw_output(self):
        self.tombstone(output=list(b'{"event": "opencode_auth_expired", "step": "check"}\nsecret=hunter2hunter2\n'))
        diagnostic, log = self.diagnose()
        self.assertEqual(diagnostic['tombstone_output'], 'available')
        self.assertEqual(diagnostic['output_evidence']['source'], 'aplexer_tombstone')
        self.assertEqual(diagnostic['output_evidence']['classification'], 'engine_auth_expired')
        self.assertEqual(diagnostic['exit_code'], 1)
        self.assertNotIn('no_native_error_reported', diagnostic.get('detail', ''))
        for text in (json.dumps(diagnostic), log):
            self.assertNotIn('hunter2', text)
            self.assertNotIn('opencode_auth_expired"', text.replace('engine_auth_expired', ''))
        self.assertNotIn('output_tail', diagnostic)

    def test_unavailable_tombstones_are_named_not_silent(self):
        diagnostic, _ = self.diagnose()
        self.assertEqual(diagnostic['tombstone_output'], 'tombstone_absent')
        self.tombstone(tag='task-other')
        self.assertEqual(self.diagnose()[0]['tombstone_output'], 'tombstone_foreign')
        self.tombstone(workspace=str(Path(self.dir.name) / 'elsewhere'))
        self.assertEqual(self.diagnose()[0]['tombstone_output'], 'tombstone_foreign')
        self.tombstone(output=None)
        self.assertEqual(self.diagnose()[0]['tombstone_output'], 'tombstone_output_absent')
        self.tombstone(status='running')
        self.assertEqual(self.diagnose()[0]['tombstone_output'], 'tombstone_incomplete')
        self.tombstone(output=[1, 'x'])
        self.assertEqual(self.diagnose()[0]['tombstone_output'], 'tombstone_invalid')
        path = self.state / 'retired-sessions' / self.NATIVE / 'tombstone.json'
        path.write_text('{"id": "a", "id": "b"}')
        self.assertEqual(self.diagnose()[0]['tombstone_output'], 'tombstone_invalid')
        path.write_text('x' * (1048576 + 1))
        self.assertEqual(self.diagnose()[0]['tombstone_output'], 'tombstone_too_large')

    @unittest.skipIf(os.name != 'posix', 'symlink fixture')
    def test_links_and_nonprivate_boundaries_are_refused(self):
        self.tombstone()
        path = self.state / 'retired-sessions' / self.NATIVE / 'tombstone.json'
        real = Path(self.dir.name) / 'real.json'
        real.write_text(path.read_text())
        path.unlink()
        path.symlink_to(real)
        self.assertEqual(self.diagnose()[0]['tombstone_output'], 'tombstone_unsafe_path')
        path.unlink()
        self.tombstone()
        path.chmod(0o644)
        self.assertEqual(self.diagnose()[0]['tombstone_output'], 'tombstone_unsafe_path')

    def test_reparse_point_is_refused(self):
        self.tombstone()
        real = os.lstat
        def fake(path, *a, **k):
            info = real(path, *a, **k)
            if str(path).endswith('retired-sessions'):
                return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400)
            return info
        with patch('agent_hub_host.native_launch.os.lstat', side_effect=fake):
            self.assertEqual(self.diagnose()[0]['tombstone_output'], 'tombstone_unsafe_path')

    def test_non_interactive_and_readable_retained_output_never_use_tombstone(self):
        self.tombstone()
        diagnostic, _ = self.diagnose({**self.row, 'interactive': 0})
        self.assertNotIn('tombstone_output', diagnostic)
        with patch('agent_hub_host.task_output.capture_task_output', return_value='plain tail'), \
                self.assertLogs('agent_hub_host.agent', level='ERROR'):
            diagnostic = self.bridge._exit_diagnostic(self.row, {'exit': {'code': 1}}, 1)
        self.assertEqual(diagnostic['output_tail'], 'plain tail')
        self.assertNotIn('tombstone_output', diagnostic)


if __name__ == '__main__':
    unittest.main()
