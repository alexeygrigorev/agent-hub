"""Intake 8759991d: prompt send/capture acks, 502-tolerant flush, loud native exit evidence."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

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


if __name__ == '__main__':
    unittest.main()
