"""hub webhooks CLI: secret hygiene and payload building (intake 19ec91c2).

The server shows a route secret exactly once. The CLI must surface it only
through the explicitly requested private channel and never print, log or
store it anywhere else; create without --secret-file/--stdout-secret must
discard it with a warning.
"""
import io
import itertools
import json
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch


class WebhookCliSecretHygiene(unittest.TestCase):
    def _run(self, argv, request):
        from agent_hub_host import cli, session_control
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch.object(sys, 'argv', ['hub'] + argv), \
                patch.object(session_control, 'request', side_effect=request), \
                patch('agent_hub_host.webhooks._base_url', return_value='https://hub.example'), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                cli.main()
            except SystemExit:
                pass
        return stdout.getvalue(), stderr.getvalue()

    def test_create_secret_file_is_private_and_secret_never_printed(self):
        from agent_hub_host import cli, session_control
        calls = []

        def request(method, path, payload=None):
            calls.append((method, path, payload))
            return {'id': 'route-1', 'name': 'oncall-dev', 'url_path': '/webhooks/route-1',
                    'secret': 'whsec_abc123', 'secret_note': 'shown once'}

        with tempfile.TemporaryDirectory() as tmp:
            secret_path = os.path.join(tmp, 'secrets', 'oncall-dev.secret')
            out, err = self._run(['webhooks', 'create', '--name', 'oncall-dev', '--session', 'oncall-engineer',
                                  '--template', 'Alert: {{payload.subject}}', '--secret-file', secret_path], request)
            mode = stat.S_IMODE(os.stat(secret_path).st_mode)
            self.assertEqual(mode & 0o777, 0o600)
            with open(secret_path, encoding='utf-8') as handle:
                self.assertEqual(handle.read(), 'whsec_abc123')
            self.assertNotIn('whsec_abc123', out)
            self.assertNotIn('whsec_abc123', err)
            self.assertIn(secret_path, out)
            self.assertEqual(calls[0], ('POST', '/api/webhooks', {
                'name': 'oncall-dev', 'target_label': 'oncall-engineer',
                'template': 'Alert: {{payload.subject}}'}))

    def test_hub2_job_create_reads_fixed_launch_file_and_keeps_secret_private(self):
        calls = []
        def request(method, path, payload=None):
            calls.append((method, path, payload))
            return {'id': 'job-route', 'secret': 'whsec_private_job'}
        with tempfile.TemporaryDirectory() as tmp:
            launch_file = os.path.join(tmp, 'launch.json')
            secret_file = os.path.join(tmp, 'secret')
            launch = {'project': 'AI-Shipping-Labs/website', 'workspace': '/work/drafts', 'machine': 'hetzner-aplexer'}
            with open(launch_file, 'w', encoding='utf-8') as stream:
                json.dump(launch, stream)
            out, err = self._run(['webhooks', 'create', '--name', 'drafts', '--launch-file', launch_file,
                                  '--secret-file', secret_file], request)
            self.assertEqual(calls[0][2]['launch'], launch)
            self.assertEqual(calls[0][2]['target_label'], 'job')
            self.assertNotIn('whsec_private_job', out + err)

    def test_hub2_webhook_management_reaches_authenticated_api_without_legacy_override(self):
        from agent_hub_host import session_control
        with patch.dict(os.environ, {'HUB_ALLOW_LEGACY_ROUTES': '', 'HUB_TOKEN': 'fixture-token'}), \
                patch.object(session_control.config, 'load_config', return_value={'base_url': 'https://hub.example'}), \
                patch.object(session_control.api, 'safe_http_json', return_value={'webhooks': []}) as send:
            self.assertEqual(session_control.request('GET', '/api/webhooks'), {'webhooks': []})
        self.assertEqual(send.call_args.args[0].full_url, 'https://hub.example/api/webhooks')

    def test_create_stdout_secret_prints_secret_exactly_once(self):
        def request(method, path, payload=None):
            return {'id': 'route-3', 'url_path': '/webhooks/route-3', 'secret': 'whsec_stdout1'}

        out, err = self._run(['webhooks', 'create', '--name', 'y-route', '--session', 's',
                              '--stdout-secret'], request)
        self.assertIn('whsec_stdout1', out)
        self.assertNotIn('<written to stdout>', out)
        self.assertNotIn('whsec_stdout1', err)

    def test_create_without_secret_channel_discards_secret(self):
        def request(method, path, payload=None):
            return {'id': 'route-2', 'url_path': '/webhooks/route-2', 'secret': 'whsec_xyz'}

        out, err = self._run(['webhooks', 'create', '--name', 'x-route', '--session', 's'], request)
        self.assertNotIn('whsec_xyz', out)
        self.assertNotIn('whsec_xyz', err)
        self.assertIn('--secret-file', err)

    def test_delete_requires_yes_and_test_waits_for_terminal_status(self):
        calls = []

        def request(method, path, payload=None):
            calls.append((method, path, payload))
            if method == 'DELETE':
                return {'deleted': True}
            if method == 'POST':
                return {'delivery_id': 'd1', 'status': 'pending'}
            return {'deliveries': [{'id': 'd1', 'status': 'delivered'}]}

        out, err = self._run(['webhooks', 'delete', 'my-route'], request)
        self.assertIn('--yes', err)
        self._run(['webhooks', 'test', 'my-route', '--payload', 'hello', '--wait', '--timeout', '5',
                   '--interval', '1', '--json'], request)
        test_call = calls[0]
        self.assertEqual(test_call[0], 'POST')
        self.assertEqual(test_call[1], '/api/webhooks/my-route/test')
        self.assertEqual(test_call[2], {'payload': 'hello'})
        out_json = json.loads(self._run(['webhooks', 'test', 'my-route', '--payload', 'x', '--wait',
                                         '--timeout', '5', '--interval', '1', '--json'], request)[0])
        self.assertEqual(out_json['delivery']['status'], 'delivered')

    def test_list_renders_table_without_secrets(self):
        def request(method, path, payload=None):
            return {'webhooks': [{'name': 'a', 'id': 'i1', 'target_label': 's', 'auth_mode': 'token',
                                  'rate_limit_per_min': 30, 'max_body_bytes': 65536, 'enabled': True,
                                  'url_path': '/webhooks/i1'}]}

        out, err = self._run(['webhooks', 'list'], request)
        self.assertIn('a', out)
        self.assertIn('/webhooks/i1', out)

    def test_update_template_file_sends_patch_and_supports_over_4096_chars(self):
        import tempfile
        calls = []
        content = 'Prepare workshop {{payload.event_id}}\n' + ('x' * 5800)

        def request(method, path, payload=None):
            calls.append((method, path, payload))
            return {'id': '98577128', 'name': 'aisl-workshop-preparation',
                    'url_path': '/webhooks/98577128', 'template': payload['template']}

        with tempfile.NamedTemporaryFile('w', encoding='utf-8', delete=False) as tmp:
            tmp.write(content)
            tmp_path = tmp.name
        try:
            out, err = self._run(['webhooks', 'update', '98577128', '--template-file', tmp_path, '--json'], request)
        finally:
            os.unlink(tmp_path)
        self.assertEqual(err, '')
        self.assertEqual(calls, [('PATCH', '/api/webhooks/98577128', {'template': content})])
        data = json.loads(out)
        self.assertEqual(data['id'], '98577128')
        self.assertEqual(data['url_path'], '/webhooks/98577128')
        self.assertEqual(data['url'], 'https://hub.example/webhooks/98577128')
        self.assertNotIn('secret', data)

    def test_update_requires_at_least_one_field(self):
        out, err = self._run(['webhooks', 'update', '98577128'], lambda *a, **k: {})
        self.assertIn('at least one field', err)


if __name__ == '__main__':
    unittest.main()
