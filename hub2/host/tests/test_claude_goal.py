"""Claude native Stop-hook goal receipts must identify the launched conversation."""
import hashlib
import itertools
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_hub_host import claude_goal as cg
from agent_hub_host import native_launch as nl


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class ExternalIncludesApprovalTest(unittest.TestCase):
    def test_approves_workspace_and_keeps_other_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / '.claude.json'
            path.write_text(json.dumps({'x': 1, 'projects': {'/w': {'hasTrustDialogAccepted': True}}}))
            self.assertTrue(cg.approve_external_includes(directory, '/w'))
            self.assertTrue(cg.approve_external_includes(directory, '/v'))
            data = json.loads(path.read_text())
            self.assertEqual(data['x'], 1)
            self.assertEqual(data['projects']['/w'], {'hasTrustDialogAccepted': True, 'hasClaudeMdExternalIncludesApproved': True})
            self.assertTrue(data['projects']['/v']['hasClaudeMdExternalIncludesApproved'])

    def test_worktree_approves_canonical_main_checkout(self):
        # Claude reads the flag under the main checkout for a linked worktree
        # (live repro 25 Nov 2026: worktree-only approval still showed the dialog).
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            main = base / 'repo'
            subprocess.run(['git', 'init', '-q', str(main)], check=True)
            subprocess.run(['git', '-C', str(main), '-c', 'user.name=t', '-c', 'user.email=t@t',
                            'commit', '-q', '--allow-empty', '-m', 'i'], check=True)
            tree = main / '.local' / 'hub-worktrees' / 'abc'
            subprocess.run(['git', '-C', str(main), 'worktree', 'add', '-q', '--detach', str(tree)], check=True)
            config = base / 'cfg'
            config.mkdir()
            (config / '.claude.json').write_text(json.dumps({'projects': {str(main): {
                'hasClaudeMdExternalIncludesApproved': False, 'hasClaudeMdExternalIncludesWarningShown': True}}}))
            self.assertEqual(cg.claude_project_keys(tree), [str(tree), str(main)])
            self.assertEqual(cg.claude_project_keys(main / 'sub'), [str(main / 'sub'), str(main)])
            self.assertTrue(cg.approve_external_includes(str(config), tree))
            projects = json.loads((config / '.claude.json').read_text())['projects']
            self.assertTrue(projects[str(tree)]['hasClaudeMdExternalIncludesApproved'])
            self.assertTrue(projects[str(main)]['hasClaudeMdExternalIncludesApproved'])

    def test_malformed_config_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / '.claude.json'
            path.write_text('[1]')
            self.assertFalse(cg.approve_external_includes(directory, '/w'))
            self.assertEqual(path.read_text(), '[1]')


class ClaudeGoalStoreTest(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[3] / '.local/tmp'
        root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=root, prefix='claude-goal-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = str(self.root / 'workspace')
        self.command = cg.conversation_argv(['claude', '--model', 'opus'], 'task', 'operation:0', 1)
        self.thread = self.command[-1]
        self.row = {'workspace': self.workspace, 'created_at_ms': int(time.time() * 1000), 'command': self.command}
        self.path = self.root / 'projects' / re.sub(r'[^A-Za-z0-9]', '-', self.workspace) / (self.thread + '.jsonl')
        self.path.parent.mkdir(parents=True)
        self.event = {'type': 'attachment', 'isSidechain': False, 'sessionId': self.thread,
                      'cwd': self.workspace, 'timestamp': datetime.now(timezone.utc).isoformat(),
                      'attachment': {'type': 'goal_status', 'met': False, 'sentinel': True, 'condition': 'finish objective'}}

    def write(self, *events):
        self.path.write_text(''.join(json.dumps(event) + '\n' for event in events))

    def read(self):
        return cg.goal_store(self.row, self.root, self.thread, digest)

    def test_status_cannot_replace_the_launch_pinned_conversation(self):
        start = {**self.row, 'id': 'd6cf9872-8597-48a5-be64-990cdef4db31',
                 'tag': 'task-launch', 'engine': 'claude', 'phase': 'running'}
        other = cg.conversation_argv(['claude', '--model', 'opus'], 'other-task', 'other-operation', 1)
        other_thread = other[-1]
        self.path.with_name(other_thread + '.jsonl').write_text(json.dumps({
            **self.event, 'sessionId': other_thread}) + '\n')
        status = {**start, 'command': other}
        adapter = nl.NativeLauncher({})
        with mock.patch.object(adapter, 'status', return_value=status), \
             mock.patch.object(adapter, 'native') as send:
            with self.assertRaisesRegex(RuntimeError, '^native_goal_identity_unverified$'):
                adapter.register_goal(start, {'workspace': self.workspace}, 'finish objective',
                                      time.time() + 10, claude_config_dir=self.root)
            send.assert_not_called()
        self.assertIsNone(cg.goal_store(status, self.root, self.thread, digest))

    def goal_send(self, outcome, *, deadline=2.0, screen='', capture_code=0, proof_after_send=False):
        """Drive register_goal with a scripted `a send` outcome; returns (result|error, native calls)."""
        Path(self.workspace).mkdir(exist_ok=True)
        start = {**self.row, 'id': 'd6cf9872-8597-48a5-be64-990cdef4db31',
                 'tag': 'task-launch', 'engine': 'claude', 'phase': 'running'}
        calls = []

        def native(*args, **options):
            calls.append((args, options))
            if args[0] == 'capture':
                return subprocess.CompletedProcess(args, capture_code, screen, '')
            if proof_after_send:
                self.write(self.event)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        adapter = nl.NativeLauncher({})
        with mock.patch.object(adapter, 'status', return_value=start), \
             mock.patch.object(adapter, 'native', side_effect=native):
            try:
                result = adapter.register_goal(start, {'workspace': self.workspace}, 'finish objective',
                                               time.time() + deadline, claude_config_dir=self.root)
            except RuntimeError as error:
                result = error
        return result, calls

    def receipt(self, code=0, **delivery):
        payload = {'id': 'd6cf9872-8597-48a5-be64-990cdef4db31',
                   'delivery': {'engine': 'claude', 'ready': True, 'landed': True, 'submitted': True,
                                'status': 'submitted', 'sends': 1, 'enter_presses': 1, **delivery}}
        return subprocess.CompletedProcess(['a'], code, json.dumps(payload), '')

    def test_goal_send_parent_outlives_aplexer_ready_and_delivery_budget(self):
        # Intake 2699b8d7: 25 s readiness plus aplexer's post-ready delivery
        # cannot fit a 30 s parent; the parent must not cut `a send` short.
        result, calls = self.goal_send(self.receipt(), deadline=600, proof_after_send=True)
        self.assertEqual(result['objective_hash'], digest('finish objective'))
        (args, options), = calls
        ready = int(args[args.index('--ready-timeout') + 1])
        self.assertEqual(ready, nl.GOAL_READY_TIMEOUT_SECONDS)
        self.assertGreaterEqual(options['timeout'], ready + nl.GOAL_DELIVERY_ALLOWANCE_SECONDS)
        self.assertGreaterEqual(nl.GOAL_DELIVERY_ALLOWANCE_SECONDS, 2 + 2 + 10 + 3 * 1.5 + 3 + 5)
        self.assertEqual(args[args.index('--resends') + 1], '0')

    def test_timed_out_send_is_never_replayed_and_store_proof_still_wins(self):
        timeout = subprocess.TimeoutExpired(['a', 'send'], 60)
        result, calls = self.goal_send(timeout, proof_after_send=True)
        self.assertEqual(result, {'status': 'active', 'thread_id': self.thread,
                                  'objective_hash': digest('finish objective')})
        self.assertEqual([args[0] for args, _ in calls], ['send'])

    def test_timed_out_send_without_proof_reports_closed_screen_facts_only(self):
        from agent_hub_host import agent
        secret = 'sk-ant-oat01-SECRETSECRET /goal finish objective'
        cases = [('Welcome back\n' + secret + '\n? for shortcuts', 0, 'screen_ready'),
                 ('Select login method ' + secret, 0, 'screen_unrecognized'),
                 ('', 0, 'screen_blank'), ('ignored', 1, 'screen_unavailable'),
                 ('Accessing workspace:\n' + self.workspace + '\nYes, I trust this folder\n❯ No, exit', 0,
                  'screen_trust_prompt')]
        for screen, code, expected in cases:
            with self.subTest(expected=expected):
                error, calls = self.goal_send(subprocess.TimeoutExpired(['a'], 60), deadline=0.5,
                                              screen=screen, capture_code=code)
                self.assertIsInstance(error, RuntimeError)
                self.assertEqual(str(error), 'native_goal_delivery_unverified reason=send_timeout failure=' + expected)
                self.assertEqual([args[0] for args, _ in calls], ['send', 'capture'])
                reason, detail = agent.closed_host_failure(error)
                self.assertEqual(reason, 'native_goal_delivery_unverified')
                self.assertTrue(detail.endswith('(reason=send_timeout failure=%s)' % expected), detail)
                self.assertNotIn('SECRET', detail)
                self.assertNotIn('finish objective', detail)

    def test_rejected_receipts_name_the_unproven_step(self):
        cases = [(self.receipt(ready=False, landed=None, submitted=None, status='failed'),
                  'reason=delivery_rejected status=failed step=not_ready'),
                 (self.receipt(landed=None, submitted=None, status='submitted'),
                  'reason=delivery_rejected status=submitted step=unknown_landed'),
                 (self.receipt(sends=2), 'reason=delivery_rejected status=submitted'),
                 (self.receipt(engine='codex'), 'reason=delivery_rejected status=submitted step=receipt_identity'),
                 (self.receipt(status='Bad Status!'), 'reason=delivery_rejected'),
                 (subprocess.CompletedProcess(['a'], 3, 'not json', ''), 'reason=send_failed exit_code=3'),
                 (subprocess.CompletedProcess(['a'], 0, '[]', ''), 'reason=receipt_invalid')]
        for outcome, facts in cases:
            with self.subTest(facts=facts):
                error, calls = self.goal_send(outcome, deadline=0.3, screen='? for shortcuts')
                self.assertEqual(str(error), 'native_goal_delivery_unverified %s failure=screen_ready' % facts)
                self.assertEqual(len([1 for args, _ in calls if args[0] == 'send']), 1)

    def launch_delivered(self, *events, deadline=2.0, screen='? for shortcuts'):
        """register_goal for a pane whose launch argv already carries /goal."""
        Path(self.workspace).mkdir(exist_ok=True)
        command = [*self.command, '/goal finish objective']
        start = {**self.row, 'command': command, 'id': 'd6cf9872-8597-48a5-be64-990cdef4db31',
                 'tag': 'task-launch', 'engine': 'claude', 'phase': 'running'}
        calls = []

        def native(*args, **options):
            calls.append(args[0])
            if args[0] == 'capture':
                return subprocess.CompletedProcess(args, 0, screen, '')
            raise AssertionError('launch-delivered goals are never pasted')
        adapter = nl.NativeLauncher({})
        if events:
            self.write(*events)
        with mock.patch.object(adapter, 'status', return_value=start), \
             mock.patch.object(adapter, 'native', side_effect=native):
            try:
                result = adapter.register_goal(start, {'workspace': self.workspace}, 'finish objective',
                                               time.time() + deadline, claude_config_dir=self.root)
            except RuntimeError as error:
                result = error
        return result, calls

    def test_launch_argv_goal_is_proven_without_any_paste(self):
        # Intake ac5e1c39: the goal rides Claude's initial prompt, so the host
        # sends nothing and only the pinned conversation's goal_status counts.
        result, calls = self.launch_delivered(self.event)
        self.assertEqual(result, {'status': 'active', 'thread_id': self.thread,
                                  'objective_hash': digest('finish objective')})
        self.assertEqual(calls, [])

    def test_pasted_content_transcript_never_proves_a_goal(self):
        # Claude Code 2.1.33x wraps a pasted "/goal ..." in <pasted_content>; no
        # goal_status is written, so the launch fails closed with screen facts.
        pasted = {'type': 'user', 'isSidechain': False, 'sessionId': self.thread, 'cwd': self.workspace,
                  'timestamp': datetime.now(timezone.utc).isoformat(),
                  'message': {'role': 'user', 'content': '\n\n<pasted_content id="f155">\n/goal finish objective\n</pasted_content>'}}
        error, calls = self.launch_delivered(pasted, deadline=0.6)
        self.assertIsInstance(error, RuntimeError)
        self.assertEqual(str(error), 'native_goal_registration_unverified failure=screen_ready')
        self.assertEqual(calls, ['capture'])

    def test_wrong_objective_from_launch_argv_is_a_conflict(self):
        other = {**self.event, 'attachment': {**self.event['attachment'], 'condition': 'other objective'}}
        error, calls = self.launch_delivered(other)
        self.assertEqual(str(error), 'native_goal_objective_conflict')
        self.assertEqual(calls, [])

    def test_attempt_identity_is_stable_but_never_shared_with_another_attempt(self):
        self.assertEqual(self.command, cg.conversation_argv(self.command[:-2], 'task', 'operation:0', 1))
        for task, operation, epoch in [('other', 'operation:0', 1), ('task', 'operation:1', 1), ('task', 'operation:0', 2)]:
            self.assertNotEqual(self.thread, cg.conversation_argv([], task, operation, epoch)[-1])

    def test_native_sentinel_proves_exact_goal_registration(self):
        self.write(self.event)
        self.assertEqual(self.read(), {'status': 'active', 'thread_id': self.thread, 'objective_hash': digest('finish objective')})

    def test_user_text_and_model_claims_do_not_prove_registration(self):
        for kind in ['user', 'assistant']:
            self.write({**self.event, 'type': kind, 'message': {'content': '/goal finish objective'}})
            self.assertIsNone(self.read())

    def test_other_conversations_workspaces_sidechains_and_stale_events_do_not_count(self):
        for change in [{'sessionId': 'other'}, {'cwd': '/other'}, {'isSidechain': True},
                       {'timestamp': '2020-01-01T00:00:00Z'}, {'timestamp': '2100-01-01T00:00:00Z'},
                       {'timestamp': '2026-11-12T00:00:00'}]:
            with self.subTest(change=change):
                self.write({**self.event, **change})
                self.assertIsNone(self.read())

    def test_never_selects_a_nearby_transcript(self):
        self.write(self.event)
        self.path.rename(self.path.with_name('other.jsonl'))
        self.assertIsNone(self.read())

    def test_latest_native_state_supersedes_earlier_condition(self):
        newer = {**self.event, 'attachment': {**self.event['attachment'], 'condition': 'new objective'}}
        self.write(self.event, newer)
        self.assertEqual(self.read()['objective_hash'], digest('new objective'))

    def test_goal_evaluator_completion_failure_and_user_clear_are_distinct(self):
        for changes, status in [({'met': True, 'sentinel': False}, 'complete'),
                                ({'failed': True}, 'blocked'), ({'met': True}, 'paused')]:
            self.write(self.event, {**self.event, 'attachment': {**self.event['attachment'], **changes}})
            self.assertEqual(self.read()['status'], status)

    def test_malformed_partial_lines_and_unrelated_events_are_safe(self):
        self.write(self.event, None, {'type': 'attachment', 'attachment': None})
        with self.path.open('ab') as stream:
            stream.write(b'{"unfinished":')
        self.assertEqual(self.read()['status'], 'active')

    def test_missing_and_ambiguous_command_identity_fail_closed(self):
        self.write(self.event)
        for command in [[], ['claude', '--session-id'], ['claude', '--session-id', 'bad'], self.command + self.command[-2:]]:
            self.row['command'] = command
            self.assertIsNone(self.read())

    @unittest.skipUnless(hasattr(os, 'O_NOFOLLOW'), 'requires no-follow open')
    def test_symlink_and_oversized_transcripts_are_rejected(self):
        self.write(self.event)
        other = self.path.with_suffix('.saved')
        self.path.rename(other)
        self.path.symlink_to(other)
        self.assertIsNone(self.read())
        self.path.unlink()
        with self.path.open('wb') as stream:
            stream.truncate(8 * 1024 * 1024 + 1)
        self.assertIsNone(self.read())


class ClaudeGoalLaunchTest(unittest.TestCase):
    def test_opus_and_sonnet_install_native_goal_from_the_launch_prompt(self):
        # Intake ac5e1c39: a pasted /goal is <pasted_content> on Claude Code
        # 2.1.33x, so the goal is Claude's initial prompt and nothing is sent.
        parent = Path(__file__).resolve().parents[3] / '.local/tmp'
        parent.mkdir(parents=True, exist_ok=True)
        for model, private in itertools.product(['opus', 'sonnet'], [False, True]):
            with self.subTest(model=model, private=private), tempfile.TemporaryDirectory(dir=parent) as temporary:
                root = Path(temporary)
                workspace = str(root / 'workspace')
                Path(workspace).mkdir()
                config = root / 'claude-config'
                row, sends = {}, []
                native_id = 'd6cf9872-8597-48a5-be64-990cdef4db31'
                spec = {'workspace': workspace, 'engine': 'claude', 'model': model,
                        'prompt': 'Complete the exact objective', 'interactive': True,
                        'with_goal': True, 'effort': 'medium', 'timeout_seconds': 600,
                        'session_id': 'session', 'operation_id': 'operation:0', 'epoch': 1}
                if private:
                    spec.update(provider_home=str(root / 'provider'), client=mock.Mock())

                def runner(argv, **options):
                    if argv[1] == 'start':
                        prefix = argv[:argv.index('--')]
                        child = argv[argv.index('--') + 1:]
                        self.assertEqual(prefix[prefix.index('--engine') + 1], 'claude')
                        self.assertNotIn(spec['prompt'], child)
                        self.assertNotIn('-p', child)
                        self.assertEqual(child[child.index('--model') + 1], f'claude-{model}-5-6')
                        self.assertIn('CLAUDE_CONFIG_DIR=' + str(config), prefix)
                        self.assertTrue(child[-1].startswith('/goal '))
                        self.assertEqual([arg for arg in child if arg.startswith('/goal ')], [child[-1]])
                        row.update(id=native_id, tag='task-launch', workspace=workspace,
                                   engine='claude', command=child, created_at_ms=int(time.time() * 1000), phase='running')
                        # Claude runs the initial /goal itself and records goal_status.
                        thread = child[child.index('--session-id') + 1]
                        transcript = config / 'projects' / re.sub(r'[^A-Za-z0-9]', '-', workspace) / (thread + '.jsonl')
                        transcript.parent.mkdir(parents=True)
                        transcript.write_text(json.dumps({'type': 'attachment', 'isSidechain': False,
                            'cwd': workspace, 'sessionId': thread, 'timestamp': datetime.now(timezone.utc).isoformat(),
                            'attachment': {'type': 'goal_status', 'met': False, 'sentinel': True, 'condition': child[-1][6:]}}) + '\n')
                        payload = row
                    elif argv[1] == 'status':
                        payload = row
                    elif argv[1] == 'send':
                        sends.append(argv)
                        payload = {}
                    else:
                        self.fail('unexpected native command')
                    return subprocess.CompletedProcess(argv, 0, json.dumps(payload), '')

                adapter = nl.NativeLauncher({'private_provider_homes': private,
                    'routes': {'claude': {'provider': 'claude'}}}, runner=runner)
                with mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(config)}), \
                     mock.patch.object(nl, 'native_environment', return_value={'CLAUDE_CONFIG_DIR': str(config)}), \
                     mock.patch.object(nl, 'session_binding', return_value={'engine_binary_path': '/synthetic/claude',
                         'runtime_deadline': int(time.time() * 1000) + 500000}):
                    receipt = adapter.launch('launch', spec)
                self.assertEqual(sends, [])
                self.assertEqual(receipt['goal_registration']['status'], 'active')
                self.assertEqual(receipt['goal_registration']['objective_hash'],
                                 nl.objective_hash(row['command'][-1][6:]))
                self.assertTrue(receipt['interactive_verified'])
                self.assertEqual(receipt['model'], model)

    def test_available_claude_advertises_goal_without_losing_codex_or_zai(self):
        adapter = nl.NativeLauncher({})
        with mock.patch.object(nl.shutil, 'which', return_value='/synthetic/binary'), \
                mock.patch.object(nl.NativeLauncher, 'codex_exec_readiness', return_value={'ok': 1}):
            capabilities = adapter.capabilities()
        for provider in ['claude', 'codex', 'zai']:
            self.assertEqual(capabilities[provider], {'headless', 'interactive', 'goal', 'effort'})
