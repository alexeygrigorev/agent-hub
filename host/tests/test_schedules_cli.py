"""hub schedule CLI against the Hub2 /api/schedules contract (intakes a839dfb6, ab5aa121).

Hub2 keeps schedules per project, so every request carries ?project=; without
it the server answers 400 project_required (the live failure of ab5aa121).
These tests pin the exact paths and payloads, the per-kind create rules, the
guardrails (--yes for cancel) and the bounded diagnostics.
"""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch


class ScheduleCliPayloads(unittest.TestCase):
    def _run_with_status(self, argv, request):
        from agent_hub_host import cli, session_control
        stdout = io.StringIO()
        stderr = io.StringIO()
        exit_code = 0
        with patch.object(sys, 'argv', ['hub'] + argv), \
                patch.object(session_control, 'request', side_effect=request), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                cli.main()
            except SystemExit as exc:
                exit_code = exc.code if isinstance(exc.code, int) else 1
        return stdout.getvalue(), stderr.getvalue(), exit_code

    def _run(self, argv, request):
        stdout, stderr, _ = self._run_with_status(argv, request)
        return stdout, stderr

    P = '?project=alexeygrigorev%2Fagent-hub'
    SID = 'schedule:0123abcd'
    SID_PATH = '/api/schedules/schedule%3A0123abcd'

    def test_list_requires_project_before_any_request(self):
        calls = []
        out, err, code = self._run_with_status(['schedule', 'list'], lambda *a, **k: calls.append(a))
        self.assertEqual(calls, [])
        self.assertEqual(code, 2)
        self.assertIn('--project', err)

    def test_list_sends_project_and_follows_pages(self):
        calls = []
        pages = [
            {'items': [{'id': 'schedule:a', 'kind': 'root', 'cron': '30 9 * * *', 'timezone': 'Europe/Berlin',
                        'overlap': 'skip', 'state': 'active', 'next_due': 1796800000000, 'parent_intake_id': 'intake-1'}],
             'next': 'schedule:a'},
            {'items': [{'id': 'schedule:b', 'kind': 'prompt', 'cron': None, 'interval_ms': 900000, 'timezone': 'UTC',
                        'overlap': 'queue', 'state': 'paused', 'next_due': None, 'parent_intake_id': 'intake-2'}],
             'next': None},
        ]

        def request(method, path, payload=None):
            calls.append((method, path, payload))
            return pages[len(calls) - 1]

        out, err, code = self._run_with_status(['schedule', 'list', '--project', 'alexeygrigorev/agent-hub'], request)
        self.assertEqual(code, 0)
        self.assertEqual(err, '')
        self.assertEqual(calls, [
            ('GET', '/api/schedules' + self.P + '&limit=50', None),
            ('GET', '/api/schedules' + self.P + '&limit=50&after=schedule%3Aa', None),
        ])
        lines = out.splitlines()
        self.assertEqual(lines[0].split(), ['id', 'kind', 'when', 'tz', 'overlap', 'state', 'next', 'due', 'parent', 'intake'])
        self.assertIn('30 9 * * *', lines[1])
        self.assertIn('2026-12-09 07:06:40Z', lines[1])
        self.assertIn('every 900s', lines[2])
        self.assertIn('paused', lines[2])

    def test_list_empty_names_the_project_and_json_keeps_items(self):
        def request(method, path, payload=None):
            return {'items': [], 'next': None}

        out, err, code = self._run_with_status(['schedule', 'list', '--project', 'DataTalksClub/website'], request)
        self.assertEqual((out.strip(), err, code), ('no schedules in project DataTalksClub/website', '', 0))
        out, _, code = self._run_with_status(['schedule', 'list', '--project', 'DataTalksClub/website', '--json'], request)
        self.assertEqual(json.loads(out), {'project': 'DataTalksClub/website', 'items': [], 'next': None})

    def test_list_explicit_limit_returns_one_page_with_cursor(self):
        calls = []

        def request(method, path, payload=None):
            calls.append(path)
            return {'items': [{'id': 'schedule:a', 'kind': 'root', 'cron': '* * * * *'}], 'next': 'schedule:a'}

        out, err = self._run(['schedule', 'list', '--project', 'alexeygrigorev/agent-hub', '--limit', '1'], request)
        self.assertEqual(calls, ['/api/schedules' + self.P + '&limit=1'])
        self.assertIn("more: --after 'schedule:a'", out)
        out, err, code = self._run_with_status(
            ['schedule', 'list', '--project', 'alexeygrigorev/agent-hub', '--limit', '51'], request)
        self.assertEqual(code, 1)
        self.assertIn('--limit must be between 1 and 50', err)

    def test_create_launch_schedule_payload(self):
        calls = []

        def request(method, path, payload=None):
            calls.append((method, path, payload))
            return {'schedule': {'id': self.SID, 'state': 'active', 'next_due': 1}}

        out, err = self._run(['schedule', 'create', '--project', 'alexeygrigorev/agent-hub', '--key', 'daily-writer',
                              '--intake-id', 'intake-1', '--cron', '30 9 * * *',
                              '--workspace', '/home/alexey/git/agent-hub'], request)
        self.assertEqual(err, '')
        self.assertEqual(calls[0], ('POST', '/api/schedules' + self.P, {
            'key': 'daily-writer', 'intake_id': 'intake-1', 'kind': 'root', 'cron': '30 9 * * *',
            'payload': {'start': {'workspace': '/home/alexey/git/agent-hub'}}}))
        self.assertEqual(json.loads(out)['schedule']['id'], self.SID)

        self._run(['schedule', 'create', '--project', 'alexeygrigorev/agent-hub', '--name', 'nightly',
                   '--intake-id', 'intake-1', '--kind', 'writer', '--cron', '0 3 * * *', '--tz', 'Europe/Berlin',
                   '--overlap', 'queue', '--engine', 'codex', '--tier', 'daily', '--purpose', 'review',
                   '--workspace', 'hub-nightly'], request)
        self.assertEqual(calls[1][2], {
            'key': 'nightly', 'intake_id': 'intake-1', 'kind': 'writer', 'cron': '0 3 * * *',
            'timezone': 'Europe/Berlin', 'overlap': 'queue',
            'payload': {'start': {'engine': 'codex', 'tier': 'daily', 'workspace': 'hub-nightly', 'purpose': 'review'}}})

    def test_create_start_body_matches_the_server_start_contract(self):
        """The scheduled start has no worker defaults: pin the CLI against the server source it must satisfy."""
        import re
        from pathlib import Path
        from agent_hub_host import schedules
        root = Path(__file__).resolve().parents[2]
        project = (root / 'hub2/src/project-do.ts').read_text(encoding='utf-8')
        purpose = (root / 'hub2/src/session-purpose.ts').read_text(encoding='utf-8')
        work = (root / 'hub2/src/project-work.ts').read_text(encoding='utf-8')
        self.assertIn("/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(workspace)", project)
        self.assertIn("if (typeof workspace !== 'string'", project)
        self.assertEqual(schedules.WORKSPACE_LABEL.pattern, '[A-Za-z0-9][A-Za-z0-9._-]{0,127}')
        declared = re.search(r"export type SessionPurpose = ([^;]+);", purpose).group(1)
        self.assertEqual(tuple(re.findall(r"'([a-z]+)'", declared)), schedules.PURPOSES)
        for field in ('engine', 'tier', 'workspace', 'purpose'):
            self.assertRegex(project, r'body\.' + field + r'\b')
        kinds = re.search(r"\[((?:'[a-z]+',?)+)\]\.includes\(String\(b\.kind\)\)", work).group(1)
        self.assertEqual(tuple(re.findall(r"'([a-z]+)'", kinds)), schedules.KINDS)
        for field in ('b.key', 'b.intake_id', 'b.payload', 'b.cron', 'b.timezone', 'b.interval_ms', 'b.overlap'):
            self.assertIn(field, work)
        self.assertIn('record.payload.recipient', project)
        self.assertIn('record.payload.body', project)

    def test_create_replay_of_a_cancelled_key_is_an_error_not_a_creation(self):
        def request(method, path, payload=None):
            return {'schedule': {'id': self.SID, 'state': 'cancelled'}, 'duplicate': True}

        out, err, code = self._run_with_status(
            ['schedule', 'create', '--project', 'p/q', '--key', 'old', '--intake-id', 'i', '--cron', '* * * * *',
             '--workspace', 'ws'], request)
        self.assertEqual((out, code), ('', 1))
        self.assertIn('nothing was created', err)
        self.assertIn('new --key', err)

        def active(method, path, payload=None):
            return {'schedule': {'id': self.SID, 'state': 'active'}, 'duplicate': True}

        out, err, code = self._run_with_status(
            ['schedule', 'create', '--project', 'p/q', '--key', 'old', '--intake-id', 'i', '--cron', '* * * * *',
             '--workspace', 'ws'], active)
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)['duplicate'])

    def test_create_prompt_schedule_reads_message_and_interval(self):
        calls = []

        def request(method, path, payload=None):
            calls.append((method, path, payload))
            return {'schedule': {'id': self.SID}}

        with tempfile.TemporaryDirectory() as tmp:
            prompt_path = os.path.join(tmp, 'prompt.txt')
            with open(prompt_path, 'w', encoding='utf-8') as handle:
                handle.write('Check the queue')
            self._run(['schedule', 'create', '--project', 'alexeygrigorev/agent-hub', '--key', 'ping',
                       '--intake-id', 'intake-1', '--kind', 'prompt', '--every', '15m',
                       '--prompt-file', prompt_path, '--recipient', 'session:abc'], request)
        self.assertEqual(calls[0][2], {
            'key': 'ping', 'intake_id': 'intake-1', 'kind': 'prompt', 'interval_ms': 900000,
            'payload': {'body': 'Check the queue', 'recipient': 'session:abc'}})

    def test_create_rejects_mismatched_options_before_any_request(self):
        base = ['schedule', 'create', '--project', 'p/q', '--key', 'k', '--intake-id', 'i']
        for argv, needle, code in [
            (base + ['--kind', 'prompt', '--cron', '* * * * *'], '--kind prompt needs --prompt', 1),
            (base + ['--kind', 'prompt', '--cron', '* * * * *', '--prompt', 'x'], '--kind prompt needs --recipient', 1),
            (base + ['--kind', 'wake', '--every', '1h', '--prompt', 'x', '--engine', 'codex'],
             '--engine/--tier/--workspace/--purpose apply to --kind root|writer', 1),
            (base + ['--cron', '* * * * *', '--prompt', 'x'], 'put the prompt on the intake', 1),
            (base + ['--cron', '* * * * *', '--recipient', 'session:abc'], '--recipient applies to', 1),
            (base + ['--cron', '* * * * *'], '--kind root needs --workspace', 1),
            (base + ['--kind', 'writer', '--cron', '* * * * *', '--engine', 'codex'], '--kind writer needs --workspace', 1),
            (base + ['--cron', '* * * * *', '--workspace', 'owner/name'], 'not owner/name', 1),
            (base + ['--cron', '* * * * *', '--workspace', 'ws', '--purpose', 'ask'], 'invalid choice', 2),
            (base + ['--cron', '* * * * *', '--workspace', 'ws', '--task-kind', 'review'], 'unrecognized arguments', 2),
            (base + ['--every', '30s', '--workspace', 'ws'], '--every must be between 1m and 365d', 1),
            (base + ['--every', '', '--workspace', 'ws'], 'Duration must be', 1),
            (base + ['--cron', '* * * * *', '--every', '1h'], 'not allowed with', 2),
            (base, 'one of the arguments --cron --every is required', 2),
            (base + ['--kind', 'prompt', '--every', '1h', '--recipient', 'human:me', '--prompt', 'x' * 7001], 'Prompt', 1),
        ]:
            with self.subTest(argv=argv[7:]):
                out, err, exit_code = self._run_with_status(
                    argv, lambda *_a, **_k: self.fail('validation must fail before any HTTP request'))
                self.assertEqual(out, '')
                self.assertEqual(exit_code, code)
                self.assertIn(needle, err)
                self.assertNotIn('Traceback', err)

    def test_lifecycle_commands_hit_their_endpoints(self):
        calls = []

        def request(method, path, payload=None):
            calls.append((method, path, payload))
            if path.startswith(self.SID_PATH + '/occurrences'):
                return {'items': [{'id': 'o1', 'due_at': 1796800000000, 'state': 'completed',
                                   'result_json': '{"intake_id":"scheduled:1","session_id":"sess-1"}'}], 'next': None}
            return {'schedule': {'id': self.SID}}

        for argv, expected in [
            (['schedule', 'pause', self.SID], ('POST', self.SID_PATH + '/pause' + self.P, {})),
            (['schedule', 'resume', self.SID], ('POST', self.SID_PATH + '/resume' + self.P, {})),
            (['schedule', 'delete', self.SID, '--yes'], ('POST', self.SID_PATH + '/cancel' + self.P, {})),
        ]:
            self._run(argv + ['--project', 'alexeygrigorev/agent-hub', '--json'], request)
            self.assertEqual(calls[-1], expected, argv)

        out, err = self._run(['schedule', 'show', self.SID, '--project', 'alexeygrigorev/agent-hub'], request)
        self.assertEqual(calls[-3], ('GET', self.SID_PATH + self.P, None))
        self.assertEqual(calls[-1], ('GET', self.SID_PATH + '/occurrences' + self.P + '&limit=50', None))
        shown = json.loads(out)
        self.assertEqual(shown['schedule']['id'], self.SID)
        self.assertEqual(shown['occurrences'][0]['id'], 'o1')

        out, err = self._run(['schedule', 'runs', self.SID, '--project', 'alexeygrigorev/agent-hub',
                              '--limit', '10', '--after', '1796700000000'], request)
        self.assertEqual(calls[-1], ('GET', self.SID_PATH + '/occurrences' + self.P + '&limit=10&after=1796700000000', None))
        self.assertIn('2026-12-09 07:06:40Z  completed  scheduled:1  sess-1', out)
        out, err, code = self._run_with_status(
            ['schedule', 'runs', self.SID, '--project', 'p/q', '--after', self.SID], request)
        self.assertEqual(code, 2)

    def test_show_seeks_the_most_recent_occurrences_and_runs_follows_pages(self):
        from agent_hub_host import schedules
        calls = []
        now_ms = 1796800000000
        # One occurrence a minute for 3000 minutes: far more than the page cap can walk from the start.
        history = [{'id': f'o{n}', 'due_at': now_ms - (3000 - n) * 60000, 'state': 'completed', 'result_json': None}
                   for n in range(3000)]

        def request(method, path, payload=None):
            calls.append(path)
            if '/occurrences' not in path:
                return {'schedule': {'id': self.SID}}
            query = dict(pair.split('=') for pair in path.split('?', 1)[1].split('&'))
            after, limit = int(query.get('after', 0)), int(query['limit'])
            rows = [row for row in history if row['due_at'] > after]
            return {'items': rows[:limit], 'next': rows[limit - 1]['due_at'] if len(rows) > limit else None}

        with patch.object(schedules.time, 'time', return_value=now_ms / 1000):
            out, err = self._run(['schedule', 'show', self.SID, '--project', 'p/q'], request)
        shown = json.loads(out)
        self.assertEqual([o['id'] for o in shown['occurrences']], [f'o{n}' for n in range(2980, 3000)])
        self.assertNotIn('occurrences_truncated_after', shown)
        self.assertEqual(calls[1], self.SID_PATH + f'/occurrences?project=p%2Fq&limit=50&after={now_ms - 3600000}')
        self.assertEqual(len(calls), 3)  # schedule + the last hour in two pages

        calls.clear()
        sparse = history[:5]
        history[:] = sparse
        with patch.object(schedules.time, 'time', return_value=now_ms / 1000):
            out, err = self._run(['schedule', 'show', self.SID, '--project', 'p/q'], request)
        self.assertEqual([o['id'] for o in json.loads(out)['occurrences']], [f'o{n}' for n in range(5)])
        self.assertEqual(len(calls), 3)  # schedule + the last hour + the whole (one-page) history
        self.assertNotIn('after=', calls[-1])

        # Dense, then idle: every 5 minutes for 30 days, paused two days ago (8640 rows, none recent).
        calls.clear()
        end = now_ms - 2 * 86400000
        history[:] = [{'id': f'd{n}', 'due_at': end - (8640 - n) * 300000, 'state': 'completed', 'result_json': None}
                      for n in range(8640)]
        with patch.object(schedules.time, 'time', return_value=now_ms / 1000):
            out, err = self._run(['schedule', 'show', self.SID, '--project', 'p/q'], request)
        shown = json.loads(out)
        self.assertEqual([o['id'] for o in shown['occurrences']], [f'd{n}' for n in range(8620, 8640)])
        self.assertNotIn('occurrences_truncated_after', shown)
        self.assertLess(len(calls), 40)

        # Dense right up to the last hour boundary: every minute, paused 61 minutes ago.
        calls.clear()
        end = now_ms - 61 * 60000
        history[:] = [{'id': f'm{n}', 'due_at': end - (5000 - n) * 60000, 'state': 'completed', 'result_json': None}
                      for n in range(5000)]
        with patch.object(schedules.time, 'time', return_value=now_ms / 1000):
            out, err = self._run(['schedule', 'show', self.SID, '--project', 'p/q'], request)
        self.assertEqual([o['id'] for o in json.loads(out)['occurrences']], [f'm{n}' for n in range(4980, 5000)])
        self.assertLess(len(calls), 40)

        out, err = self._run(['schedule', 'runs', self.SID, '--project', 'p/q', '--json'], request)
        listed = json.loads(out)
        self.assertEqual(len(listed['items']), schedules.MAX_PAGES * 50)  # runs stops at the page cap...
        self.assertEqual(listed['next'], listed['items'][-1]['due_at'])  # ...and hands back the cursor

    def test_list_stops_at_the_page_cap_and_reports_the_cursor(self):
        from agent_hub_host import schedules
        calls = []

        def request(method, path, payload=None):
            calls.append(path)
            return {'items': [{'id': f'schedule:{len(calls)}'}], 'next': f'schedule:{len(calls)}'}

        out, err = self._run(['schedule', 'list', '--project', 'p/q', '--after', 'schedule:0', '--json'], request)
        self.assertEqual(len(calls), schedules.MAX_PAGES)
        self.assertTrue(calls[0].endswith('&limit=50&after=schedule%3A0'))
        self.assertEqual(json.loads(out)['next'], f'schedule:{schedules.MAX_PAGES}')

    def test_delete_requires_yes_and_tick_is_refused_without_a_request(self):
        calls = []
        out, err, code = self._run_with_status(
            ['schedule', 'delete', self.SID, '--project', 'p/q'], lambda *a, **k: calls.append(a))
        self.assertEqual(code, 1)
        self.assertIn('--yes', err)
        out, err, code = self._run_with_status(
            ['schedule', 'tick', self.SID, '--project', 'p/q'], lambda *a, **k: calls.append(a))
        self.assertEqual(code, 1)
        self.assertIn('not_supported_on_hub2; Hub2 has no manual tick', err)
        self.assertEqual(calls, [])

    def test_http_errors_render_bounded_cli_diagnostics_without_tracebacks(self):
        from agent_hub_host import session_control

        for status, code in ((403, 'worker_scope_forbidden'), (404, 'not_found'), (409, 'schedule_conflict')):
            with self.subTest(status=status):
                secret_body = 'private response body with credential=hidden'

                def request(*_args, **_kwargs):
                    raise session_control.SessionHTTPError(status, code=code, message=secret_body)

                out, err, exit_code = self._run_with_status(['schedule', 'show', self.SID, '--project', 'p/q'], request)
                self.assertEqual(out, '')
                self.assertEqual(exit_code, 1)
                self.assertEqual(err.strip(), f'schedule operation failed: HTTP {status} ({code})')
                self.assertNotIn(secret_body, err)
                self.assertNotIn('Traceback', err)

    def test_known_server_codes_carry_an_actionable_hint(self):
        from agent_hub_host import session_control

        for status, code, needle in ((400, 'project_required', '--project <owner/name>'),
                                     (404, 'project_not_found_or_forbidden', 'hub repos show'),
                                     (400, 'invalid_schedule', '--intake-id'),
                                     (409, 'schedule_key_conflict', 'a key is never freed'),
                                     (403, 'schedule_effect_forbidden', 'may not start sessions'),
                                     (403, 'forbidden', 'listing needs an operator credential'),
                                     (404, 'schedule_not_found', 'hub schedule list --project')):
            with self.subTest(code=code):
                def request(*_args, **_kwargs):
                    raise session_control.SessionHTTPError(status, code=code, message='x')

                out, err, exit_code = self._run_with_status(['schedule', 'list', '--project', 'p/q'], request)
                self.assertEqual(exit_code, 1)
                self.assertIn(f'HTTP {status} ({code}); ', err)
                self.assertIn(needle, err)

    def test_transport_error_does_not_echo_exception_details(self):
        from agent_hub_host import session_control

        def request(*_args, **_kwargs):
            raise session_control.SessionTransportError('transport failed; credential=hidden')

        out, err, exit_code = self._run_with_status(['schedule', 'show', self.SID, '--project', 'p/q'], request)
        self.assertEqual(out, '')
        self.assertEqual(exit_code, 1)
        self.assertEqual(err.strip(), 'schedule operation failed: Hub transport error')
        self.assertNotIn('credential', err)
        self.assertNotIn('Traceback', err)

    def test_input_error_uses_cli_error_path_without_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing_path = os.path.join(tmp, 'missing-prompt.txt')
            out, err, exit_code = self._run_with_status(
                ['schedule', 'create', '--key', 'writer', '--project', 'agent-hub', '--intake-id', 'i',
                 '--kind', 'prompt', '--cron', '0 9 * * *', '--prompt-file', missing_path],
                lambda *_args, **_kwargs: self.fail('input validation must fail before making an HTTP request'))

        self.assertEqual(out, '')
        self.assertEqual(exit_code, 1)
        self.assertEqual(err.strip(), 'schedule operation failed: Prompt: file not found')
        self.assertNotIn('Traceback', err)


class RetiredHub1Surfaces(unittest.TestCase):
    """`hub schedules` and `hub loop` are Hub1-only; on Hub2 they must say so and name the replacement (ab5aa121)."""

    def _cli(self, argv, env=None):
        from agent_hub_host import cli, api
        stdout, stderr = io.StringIO(), io.StringIO()
        exit_code = 0
        environ = {'HUB_ALLOW_LEGACY_ROUTES': '', 'HUB_SESSION_ID': ''}
        environ.update(env or {})
        with patch.object(sys, 'argv', ['hub'] + argv), patch.dict(os.environ, environ), \
                patch.object(api, 'safe_http_json', side_effect=AssertionError('no HTTP request may be made')), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                cli.main()
            except SystemExit as exc:
                exit_code = exc.code if isinstance(exc.code, int) else 1
        return stdout.getvalue(), stderr.getvalue(), exit_code

    def test_schedules_list_names_the_replacement_command(self):
        out, err, code = self._cli(['schedules', 'list'])
        self.assertEqual((out, code), ('', 1))
        self.assertIn('not_supported_on_hub2', err)
        self.assertIn('`hub schedule list --project <owner/name>`', err)
        self.assertNotIn('this route exists only on the retired Hub1 server', err)
        self.assertNotIn('Traceback', err)

    def test_loop_and_sessions_ping_explain_hub2_has_no_pings(self):
        native = '3a1068d2-c85c-454f-a083-8bcd9770558b'
        for argv in (['loop', 'show'], ['loop', 'show', native], ['loop', 'clear'],
                     ['loop', 'set', '--every', '15m', '--prompt', 'tick'],
                     ['sessions', 'ping', 'show', native]):
            with self.subTest(argv=argv):
                out, err, code = self._cli(argv, {'HUB_SESSION_ID': native})
                self.assertEqual((out, code), ('', 1))
                self.assertIn('not_supported_on_hub2', err)
                self.assertIn('`hub sessions wake <session>', err)
                self.assertIn('hub schedule create', err)
                self.assertNotIn('404', err)
                self.assertNotIn('Traceback', err)

    def test_help_marks_retired_commands(self):
        out, err, code = self._cli(['--help'])
        self.assertEqual(code, 0)
        flat = ' '.join(out.split())
        self.assertIn('Retired with Hub1 (not served by Hub2): use `hub schedule`', flat)
        self.assertIn('Retired with Hub1 (Hub2 serves no recurring pings)', flat)

    def test_other_session_routes_stay_allowed(self):
        from agent_hub_host import session_control
        with patch.dict(os.environ, {'HUB_ALLOW_LEGACY_ROUTES': ''}):
            for path in ('/api/sessions/abc/wake', '/api/sessions/abc/wakes', '/api/sessions/ping',
                         '/api/sessions/abc', '/api/schedules?project=p%2Fq'):
                session_control.ensure_hub2_supported('GET', path)
            for method, path in (('GET', '/api/sessions/abc/pings'), ('POST', '/api/sessions/abc/ping'),
                                 ('POST', '/api/sessions/abc/ping-clear')):
                with self.assertRaises(session_control.SessionInputError):
                    session_control.ensure_hub2_supported(method, path)
        with patch.dict(os.environ, {'HUB_ALLOW_LEGACY_ROUTES': '1'}):
            session_control.ensure_hub2_supported('GET', '/api/sessions/abc/pings')


if __name__ == '__main__':
    unittest.main()
