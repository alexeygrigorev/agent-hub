"""Intake 8759991d: prompt send/capture acks, 502-tolerant flush, loud native exit evidence."""
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent_hub_host.agent import Bridge, Journal, OfferAcknowledgementInterrupted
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

    def test_unverified_offer_ack_is_deferred_without_a_host_error_frame(self):
        bridge = Bridge.__new__(Bridge)
        socket = Mock()
        bridge.offer = Mock(side_effect=OfferAcknowledgementInterrupted())
        offer = {'session_id': 's1', 'operation_id': 'op1', 'epoch': 1}
        with self.assertLogs('agent_hub_host.agent', level='WARNING') as logs:
            self.assertIs(bridge.dispatch({'type': 'session.offer', 'offer': offer}, socket, Mock()), False)
        self.assertIn('Offer ACK interrupted', logs.output[0])
        socket.send.assert_not_called()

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

    def test_busy_wait_budget_stays_well_under_60s_ack_sla(self):
        # Intake 0852bf19: worst-case wait_until_ready + 2x observe_input_queue
        # must stay strictly below the 60s operator-visible ack expectation.
        self.assertLessEqual(Bridge.BUSY_WAIT_SECONDS, 20.0)
        self.assertLess(Bridge.BUSY_WAIT_SECONDS + 2 * Bridge.INPUT_OBSERVE_SECONDS, 60.0)

    def test_capture_runs_concurrently_with_inflight_send_and_duplicate_send_is_deduped(self):
        # Intake 0852bf19: a slow send on sess-1 (plus repeated Hub redeliveries
        # of that same send) must not block read-only capture --screen on sess-1
        # or saturate the 4-worker command pool.
        with tempfile.TemporaryDirectory() as temp:
            journal = Journal(Path(temp) / 'journal.sqlite')
            send_started = threading.Event()
            release_send = threading.Event()
            capture_done = threading.Event()
            send_done = threading.Event()
            send_calls = []
            acked = []

            send_cmd = {'id': 'cmd-send-1', 'kind': 'send', 'session_id': 'sess-1', 'epoch': 1, 'text': 'hi'}
            cap_cmd = {'id': 'cmd-cap-1', 'kind': 'capture', 'mode': 'screen', 'session_id': 'sess-1', 'epoch': 1}
            frames = [
                json.dumps({'type': 'session.command', 'command': send_cmd}),
                # 4 duplicate redeliveries while send is still running must not clog _command_pool.
                json.dumps({'type': 'session.command', 'command': send_cmd}),
                json.dumps({'type': 'session.command', 'command': send_cmd}),
                json.dumps({'type': 'session.command', 'command': send_cmd}),
                json.dumps({'type': 'session.command', 'command': send_cmd}),
                json.dumps({'type': 'session.command', 'command': cap_cmd}),
            ]

            def recv(timeout=None):
                if frames:
                    return frames.pop(0)
                if send_done.wait(5):
                    raise StopServe()
                raise TimeoutError()

            def request(method, path, body, key):
                acked.append(path)
                if path == '/api/sessions/sess-1/commands/cmd-send-1/ack':
                    send_done.set()
                return {'acknowledged': True}

            socket = Mock()
            socket.__enter__ = Mock(return_value=socket)
            socket.__exit__ = Mock(return_value=False)
            socket.recv.side_effect = recv
            bridge = _bridge(journal, socket, request)

            def run(cmd):
                if cmd['kind'] == 'send':
                    send_calls.append(cmd['id'])
                    send_started.set()
                    # Block until capture completes, proving capture did NOT wait on sess-1 lock.
                    self.assertTrue(capture_done.wait(5), 'capture was blocked behind in-flight send')
                    release_send.wait(5)
                    journal.emit('command:' + cmd['id'], f"/api/sessions/sess-1/commands/{cmd['id']}/ack",
                                 {'epoch': 1, 'result': {'delivery': 'native_acknowledged'}})
                    return {'delivery': 'native_acknowledged'}
                self.assertTrue(send_started.wait(5))
                journal.emit('command:' + cmd['id'], f"/api/sessions/sess-1/commands/{cmd['id']}/ack",
                             {'epoch': 1, 'result': {'output': 'live-screen'}})
                capture_done.set()
                release_send.set()
                return {'output': 'live-screen'}

            bridge.command = run
            try:
                with self.assertRaises(StopServe):
                    bridge.serve('machine', [])
                self.assertEqual(send_calls, ['cmd-send-1'], 'in-flight send redeliveries must be deduplicated')
                self.assertIn('/api/sessions/sess-1/commands/cmd-cap-1/ack', acked)
                self.assertIn('/api/sessions/sess-1/commands/cmd-send-1/ack', acked)
            finally:
                journal.close_thread()

    def test_transient_502_in_command_worker_preserves_outbox_and_delivers_ack_on_retry(self):
        # Intake 0852bf19 AC3: after native delivery, a transient 502 during the
        # worker's immediate flush must not lose the ack or crash the worker; the
        # next flush delivers native_acknowledged so Hub ledger matches delivery.
        with tempfile.TemporaryDirectory() as temp:
            journal = Journal(Path(temp) / 'journal.sqlite')
            attempts = {'n': 0}
            delivered = threading.Event()
            command = {'id': 'cmd-retry-1', 'kind': 'send', 'session_id': 'sess-1', 'epoch': 1, 'text': 'hi'}
            frames = [json.dumps({'type': 'session.command', 'command': command})]

            def recv(timeout=None):
                if frames:
                    return frames.pop(0)
                if delivered.wait(5):
                    raise StopServe()
                raise TimeoutError()

            def request(method, path, body, key):
                attempts['n'] += 1
                if attempts['n'] == 1:
                    raise ApiError('Hub HTTP 502', 502, None)
                delivered.set()
                return {'acknowledged': True}

            socket = Mock()
            socket.__enter__ = Mock(return_value=socket)
            socket.__exit__ = Mock(return_value=False)
            socket.recv.side_effect = recv
            bridge = _bridge(journal, socket, request)

            def run(cmd):
                journal.emit('command:' + cmd['id'], f"/api/sessions/sess-1/commands/{cmd['id']}/ack",
                             {'epoch': 1, 'result': {'delivery': 'native_acknowledged'}})
                return {'delivery': 'native_acknowledged'}

            bridge.command = run
            try:
                with self.assertRaises(StopServe):
                    bridge.serve('machine', [])
                self.assertGreaterEqual(attempts['n'], 2)
                self.assertTrue(delivered.is_set())
                self.assertIsNone(journal.db.execute('SELECT 1 FROM outbox').fetchone())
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

    def test_deadline_kill_is_a_warning_not_a_native_exit_error(self):
        bridge = Bridge.__new__(Bridge)
        row = {'session_id': 's1', 'operation_id': 'op', 'native_id': 'n1', 'workspace': '/nonexistent', 'epoch': 1,
               'tag': 't'}
        with self.assertLogs('agent_hub_host.agent', level='WARNING') as logs:
            diagnostic = bridge._exit_diagnostic(row, {}, -1, True)
        self.assertEqual(diagnostic['detail'], 'native_deadline_exceeded')
        self.assertIn('NATIVE EXIT AT DEADLINE', logs.output[0])
        self.assertNotIn('NATIVE EXIT NONZERO', logs.output[0])

    def test_managed_stop_records_exact_native_for_later_exit_diagnostic(self):
        with tempfile.TemporaryDirectory() as temp:
            journal = Journal(Path(temp) / 'journal.sqlite')
            self.addCleanup(journal.close_thread)
            bridge = Bridge.__new__(Bridge)
            bridge.journal = journal
            with journal.db:
                journal.db.execute(
                    "INSERT INTO launches(operation_id,session_id,epoch,digest,workspace,tag,native_id,state) "
                    "VALUES('op','s1',1,'digest','/nonexistent','t','n1','running')")
            bridge.resolve_launch_native = Mock(return_value=('n1', {'phase': 'running'}))
            bridge.native = Mock()
            native = {'phase': 'exited', 'containment_empty': True, 'exit': {'code': None, 'signal': 1}}
            bridge.lookup = Mock(return_value=native)
            self.assertTrue(bridge.command({'kind': 'stop', 'id': 'stop-1', 'session_id': 's1', 'epoch': 1})['stopped'])
            bridge.native.assert_called_once_with('kill', 'n1')
            row = dict(journal.db.execute('SELECT * FROM launches').fetchone())
            with self.assertLogs('agent_hub_host.agent', level='WARNING') as logs:
                diagnostic = bridge._exit_diagnostic(row, native, -1)
            self.assertEqual(diagnostic['detail'], 'native_stopped_by_request')
            self.assertIn('NATIVE EXIT AFTER STOP', logs.output[0])
            for observed, exit_details in (({**row, 'epoch': 2}, native),
                                           ({**row, 'native_id': 'other'}, native),
                                           (row, {'exit': {'code': -1, 'signal': 9}})):
                with self.assertLogs('agent_hub_host.agent', level='ERROR'):
                    diagnostic = bridge._exit_diagnostic(observed, exit_details, -1)
                self.assertNotEqual(diagnostic.get('detail'), 'native_stopped_by_request')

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

    def test_oversize_tombstone_names_loss_with_sizes(self):
        # Intake 3e0dc527: failed go sessions left >64 KiB with no retained
        # tail. The loss is named with byte counts, never tombstone_invalid.
        self.tombstone(output={'status': 'oversize', 'limit_bytes': 65536, 'observed_bytes': 108295})
        diagnostic, _ = self.diagnose()
        self.assertEqual(diagnostic['tombstone_output'], 'tombstone_oversize')
        self.assertEqual(diagnostic['output_evidence'],
                         {'source': 'aplexer_tombstone', 'observed_bytes': 108295, 'limit_bytes': 65536})
        self.assertNotIn('output_tail', diagnostic)
        json.dumps(diagnostic)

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
