"""Intake 5d958e2d: interactive codex /goal launches on DESKTOP-FP4OP26.

Session 114ced21: codex-cli 0.171.0 opened an "Update available" modal before
the composer, so the /goal send never landed (native_goal_delivery_unverified),
and the typed failure frame was sent on a socket that had already reconnected
(websocket_send_unavailable), leaving Hub with only launch_timeout_no_native.
"""
import unittest

from agent_hub_host import native_launch as nl
from agent_hub_host.agent import Bridge


class InteractiveCodexUpdateModalTests(unittest.TestCase):
    def test_interactive_codex_disables_the_startup_update_modal(self):
        base = nl.adapter_argv('codex', 'brief', 'gpt-6.2-sol')
        self.assertNotIn('check_for_update_on_startup=false', base, 'exec argv stays unchanged')
        for with_goal in (True, False):
            argv = nl.interactive_argv('codex', base, 'brief', model='gpt-6.2-sol', effort='medium', with_goal=with_goal)
            index = argv.index('check_for_update_on_startup=false')
            self.assertEqual(argv[index - 1], '-c')
            self.assertEqual(argv.count('check_for_update_on_startup=false'), 1)
            self.assertNotIn('exec', argv)
            self.assertEqual(nl.command_effort(argv), 'medium', 'effort proof still reads the effort override')
            self.assertEqual(nl.native_command_model(argv), 'gpt-6.2-sol')

    def test_zai_interactive_keeps_its_single_override(self):
        base = nl.adapter_argv('zai', 'brief', 'glm-5.3')
        argv = nl.interactive_argv('zai', base, 'brief', model='glm-5.3', with_goal=True)
        self.assertEqual(argv.count('check_for_update_on_startup=false'), 1)


class _Socket:
    def __init__(self, dead=False):
        self.dead, self.sent = dead, []

    def send(self, frame):
        if self.dead:
            raise RuntimeError('websocket_send_unavailable')
        self.sent.append(frame)


class HostErrorResendTests(unittest.TestCase):
    def agent(self, current):
        agent = Bridge.__new__(Bridge)
        agent._managed_socket = current
        return agent

    def test_live_socket_sends_once(self):
        live = _Socket()
        self.agent(live).send_host_error(live, '{"type":"host.error"}', wait_seconds=0)
        self.assertEqual(live.sent, ['{"type":"host.error"}'])

    def test_failure_frame_reaches_hub_on_the_reconnected_socket(self):
        dead, current = _Socket(dead=True), _Socket()
        self.agent(current).send_host_error(dead, '{"type":"host.error","reason":"native_goal_delivery_unverified"}',
                                            wait_seconds=0)
        self.assertEqual(current.sent, ['{"type":"host.error","reason":"native_goal_delivery_unverified"}'])

    def test_no_reconnect_still_fails_loudly(self):
        dead = _Socket(dead=True)
        with self.assertRaisesRegex(RuntimeError, 'websocket_send_unavailable'):
            self.agent(dead).send_host_error(dead, '{}', wait_seconds=0)
        with self.assertRaisesRegex(RuntimeError, 'websocket_send_unavailable'):
            self.agent(None).send_host_error(dead, '{}', wait_seconds=0)


class WindowsCodexAtomicSendTests(unittest.TestCase):
    """Intake 3c04ee97: Windows ConPTY does not pass bracketed paste through.

    Session 14d0f51a submitted only the first 50 chars
    ("/goal First tool action: run aplexer whoami --json") and left the rest
    in the composer. The Windows codex path must paste without Enter, wait
    for the full payload (both ends), and only then press Enter.
    """

    def test_partial_first_burst_never_counts_as_landed(self):
        payload = ("/goal First tool action: run aplexer whoami --json and write its complete JSON "
                   "to first-action-x.json. Then read and verify SHA256 abc of goal-briefs/y.md, "
                   "and fulfill that complete objective.")
        partial = "/goal First tool action: run aplexer whoami --json"
        screen_partial = "› " + partial + "\n\n GPT-6 · model"
        self.assertFalse(nl.windows_codex_goal_landed(screen_partial, payload),
                         'head-only partial must not count as landed')
        screen_full = "› " + payload + "\n\n GPT-6 · model"
        self.assertTrue(nl.windows_codex_goal_landed(screen_full, payload))
        self.assertTrue(nl.windows_codex_goal_landed("› [Pasted Content 300 chars]\n\n GPT-6 · model", payload))
        self.assertFalse(nl.windows_codex_goal_landed("› something else\n\n GPT-6 · model", payload))
        self.assertFalse(nl.windows_codex_goal_landed("", payload))

    def test_windows_codex_pastes_then_enters_only_after_full_landing(self):
        import subprocess
        import tempfile
        import time
        from pathlib import Path
        from unittest import mock
        objective = ("First tool action: run aplexer whoami --json and write its complete JSON "
                     "to first-action-x.json. Then read and verify SHA256 abc.")
        payload = "/goal " + objective
        native_id = 'd6cf9872-8597-48a5-be64-990cdef4db31'
        with tempfile.TemporaryDirectory() as workspace:
            row = {'id': native_id, 'tag': 'task-win', 'workspace': workspace,
                   'engine': 'codex', 'created_at_ms': 111, 'phase': 'running'}
            start = dict(row, command=['codex', 'prog'])
            proof = {'status': 'active', 'thread_id': 't', 'objective_hash': nl.objective_hash(objective)}
            calls = []
            partial_screen = "› /goal First tool action: run aplexer whoami --json\n\n GPT · model"
            full_screen = "› " + payload + "\n\n GPT · model"
            captures = [partial_screen, full_screen]

            def fake_native(*args, **kwargs):
                calls.append(args)
                if args[0] == 'send' and args[2:3] == ("--hex",):
                    return subprocess.CompletedProcess(args, 0, '', '')
                if args[0] == 'send':
                    self.assertNotIn('--enter', args, 'Windows paste must not carry Enter')
                    return subprocess.CompletedProcess(args, 0, '{"id":"%s"}' % native_id, '')
                if args[0] == 'capture':
                    return subprocess.CompletedProcess(args, 0, captures.pop(0) if captures else full_screen, '')
                raise AssertionError(args)

            adapter = nl.NativeLauncher({})
            with mock.patch.object(adapter, 'status', return_value=dict(row)), \
                 mock.patch.object(adapter, 'native', side_effect=fake_native), \
                 mock.patch.object(nl, 'goal_store', side_effect=[None, None, None, proof]):
                result = adapter.register_goal(start, {'workspace': workspace}, objective,
                                               time.time() + 5, codex_home='/synthetic', is_windows=True)
            self.assertEqual(result, proof)
            sends = [c for c in calls if c[0] == 'send']
            self.assertEqual(len(sends), 2, 'one paste plus one lone Enter, never a single --enter send')
            self.assertEqual(sends[0][:3], ('send', native_id, payload))
            self.assertNotIn('--enter', sends[0])
            self.assertEqual(sends[1][:4], ('send', native_id, '--hex', '0d'))
            self.assertTrue(any(c[0] == 'capture' for c in calls), 'must poll the screen before Enter')

    def test_windows_codex_never_enters_on_a_partial_composer(self):
        import subprocess
        import tempfile
        import time
        from unittest import mock
        objective = ("First tool action: run aplexer whoami --json and write its complete JSON "
                     "to first-action-x.json. Then read and verify SHA256 abc.")
        native_id = 'd6cf9872-8597-48a5-be64-990cdef4db32'
        with tempfile.TemporaryDirectory() as workspace:
            row = {'id': native_id, 'tag': 'task-win', 'workspace': workspace,
                   'engine': 'codex', 'created_at_ms': 111, 'phase': 'running'}
            start = dict(row, command=['codex', 'prog'])
            partial = "› /goal First tool action: run aplexer whoami --json\n\n GPT · model"
            calls = []

            def fake_native(*args, **kwargs):
                calls.append(args)
                if args[0] == 'send':
                    return subprocess.CompletedProcess(args, 0, '{}', '')
                return subprocess.CompletedProcess(args, 0, partial, '')

            adapter = nl.NativeLauncher({})
            with mock.patch.object(adapter, 'status', return_value=dict(row)), \
                 mock.patch.object(adapter, 'native', side_effect=fake_native), \
                 mock.patch.object(nl, 'goal_store', return_value=None):
                with self.assertRaisesRegex(RuntimeError, 'native_goal_delivery_unverified reason=landing_unverified'):
                    adapter.register_goal(start, {'workspace': workspace}, objective,
                                          time.time() + 2, codex_home='/synthetic', is_windows=True)
            sends = [c for c in calls if c[0] == 'send']
            self.assertEqual(len(sends), 1, 'no Enter when the full payload never lands')
            self.assertNotIn('--enter', sends[0])
            self.assertNotIn('--hex', sends[0])


if __name__ == '__main__':
    unittest.main()


class WindowsCodexRolloutProofTests(unittest.TestCase):
    """Session 14d0f51a: Windows has no /proc and no codex transcript.json, so
    the goal proof never found the rollout and failed registration_unverified."""

    def setUp(self):
        import json
        import sqlite3
        import tempfile
        import time
        from datetime import datetime, timezone
        from pathlib import Path
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / 'codex'
        self.workspace = str(Path(self.tmp.name) / 'wt')
        self.created = int(time.time() * 1000) - 5000
        born = datetime.fromtimestamp(self.created / 1000)
        day = self.home / 'sessions' / ('%04d' % born.year) / ('%02d' % born.month) / ('%02d' % born.day)
        day.mkdir(parents=True)
        stamp = datetime.fromtimestamp((self.created + 2000) / 1000, timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')

        def rollout(name, thread, cwd):
            meta = {'type': 'session_meta', 'payload': {'id': thread, 'timestamp': stamp, 'cwd': cwd}}
            (day / name).write_text(json.dumps(meta) + '\n', encoding='utf-8')

        rollout('rollout-a-11111111.jsonl', 'thread-mine', self.workspace)
        rollout('rollout-b-22222222.jsonl', 'thread-other', str(Path(self.tmp.name) / 'other'))
        self.objective = 'Live canary objective'
        with sqlite3.connect(self.home / 'goals_1.sqlite') as db:
            db.execute('CREATE TABLE thread_goals (thread_id TEXT, status TEXT, objective TEXT)')
            db.execute('INSERT INTO thread_goals VALUES (?,?,?)', ('thread-mine', 'active', self.objective))
            db.execute('INSERT INTO thread_goals VALUES (?,?,?)', ('thread-other', 'active', 'other'))
        self.row = {'id': 'ac08f4be-dba7-43a1-bcf6-f2823d11e97d', 'workspace': self.workspace,
                    'created_at_ms': self.created, 'workload_pid': 999999999,
                    'history_path': str(Path(self.tmp.name) / 'state' / 'ac08f4be-dba7-43a1-bcf6-f2823d11e97d' / 'history.bin')}

    def test_windows_proof_binds_the_panes_own_rollout(self):
        proof = nl.goal_store(self.row, proc_root=self.tmp.name, codex_home=str(self.home), scan_rollouts=True)
        self.assertEqual(proof, {'status': 'active', 'thread_id': 'thread-mine',
                                 'objective_hash': nl.objective_hash(self.objective)})

    def test_scan_is_off_where_exact_fd_routes_exist(self):
        self.assertIsNone(nl.goal_store(self.row, proc_root=self.tmp.name, codex_home=str(self.home), scan_rollouts=False))

    def test_two_rollouts_for_one_pane_prove_nothing(self):
        import shutil
        day = next(self.home.glob('sessions/*/*/*'))
        shutil.copy(day / 'rollout-a-11111111.jsonl', day / 'rollout-c-33333333.jsonl')
        self.assertIsNone(nl.goal_store(self.row, proc_root=self.tmp.name, codex_home=str(self.home), scan_rollouts=True))

    def test_rollouts_older_than_the_pane_are_not_candidates(self):
        import os
        for path in self.home.glob('sessions/*/*/*/rollout-*.jsonl'):
            old = (self.created - 60000) / 1000
            os.utime(path, (old, old))
        self.assertEqual(nl.windows_codex_rollouts(self.row, str(self.home)), set())

    def test_register_goal_passes_the_child_codex_home(self):
        import inspect
        source = inspect.getsource(nl.NativeLauncher)
        self.assertIn("codex_home=child_env.get('CODEX_HOME')", source)
        self.assertIn('goal_store(row, codex_home=codex_home)', source)
