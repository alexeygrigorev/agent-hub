"""Self-hosted PGX GLM-5.3-Flash launch path (intake 82840a54).

The pgx engine rides the host opencode binary over the tailnet-only vLLM
endpoint: the only approved model is pgx/glm-5.3-flash, subscription GLM never
leaves the zai route, and the endpoint answers or the engine holds.
"""
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_hub_host import agent, native_launch as nl


class PgxAdapterArgvTest(unittest.TestCase):
    def test_pgx_config_pins_the_packaged_retry_to_the_native_endpoint(self):
        config = json.loads(nl.PGX_OPENCODE_CONFIG)
        plugin, = config['plugins']
        package = Path(nl.__file__).with_name('pgx-compaction').resolve()
        self.assertEqual(plugin['package'], package.as_uri())
        self.assertTrue((package / 'index.mjs').is_file())
        self.assertEqual(plugin['options']['completionURL'], nl.PGX_ENDPOINT_BASE_URL + '/chat/completions')
        self.assertEqual(config['provider']['pgx']['models']['glm-5.3-flash']['limit'],
                         {'context': 32768, 'output': 4096})

    @unittest.skipUnless(shutil.which('node'), 'Node is required for the OpenCode plugin contract test')
    def test_pgx_compaction_plugin(self):
        run = subprocess.run(['node', '--test', str(Path(__file__).with_name('pgx-compaction.test.mjs'))],
                             capture_output=True, text=True, timeout=20)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_pgx_route_pins_exact_self_hosted_model(self):
        argv = nl.adapter_argv('pgx', 'goal-text', nl.PGX_MODEL)
        self.assertEqual(argv, ['opencode', 'run', '--standalone', '--auto', '--format', 'json',
                                '--model', nl.PGX_MODEL, 'goal-text'])

    def test_pgx_defaults_missing_model_to_self_hosted_flash(self):
        self.assertEqual(nl.adapter_argv('pgx', 'goal-text', None)[-2], nl.PGX_MODEL)

    def test_pgx_rejects_other_models_including_subscription_glm(self):
        for model in ('other/model', 'glm-5.3-flash', 'opencode-go/muse-spark-1.3-contributor', 'glm-5.4'):
            with self.assertRaises(ValueError, msg=model):
                nl.adapter_argv('pgx', 'goal-text', model)

    def test_glm_split_subscription_glm_never_rides_go_and_pgx_model_never_rides_go(self):
        with self.assertRaises(ValueError):
            nl.adapter_argv('go', 'goal', 'glm-5.3-flash')
        with self.assertRaises(ValueError):
            nl.adapter_argv('go', 'goal', nl.PGX_MODEL)

    def test_pgx_uses_opencode_binary(self):
        self.assertEqual(nl.PROVIDER_BINARIES['pgx'], 'opencode')
        self.assertEqual(nl.LOCAL_ROUTES['pgx'], {'provider': 'pgx', 'profile': 'hub-pgx-flash'})
        self.assertEqual(nl.PROVIDER_CAPABILITIES['pgx'], {'headless', 'interactive'})


class PgxProfileCommandTest(unittest.TestCase):
    def test_profile_command_threads_model_and_json_through_hub_pgx_flash(self):
        parent = Path(__file__).resolve().parents[3] / '.local/tmp'
        parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=parent, prefix='pgx-profile-') as root:
            adapter = nl.NativeLauncher({'private_provider_homes': False}, aplexer='synthetic-a')
            spec = {'workspace': root, 'operation_id': 'op-pgx', 'epoch': 1,
                    'timeout_seconds': 1800, 'model': nl.PGX_MODEL}
            argv = adapter.profile_command('hub2-local-pgx', spec, nl.LOCAL_ROUTES['pgx'], 'synthetic prompt')
            self.assertEqual(argv[:3], ['synthetic-a', 'task', 'run'])
            self.assertEqual(argv[argv.index('--profile') + 1], 'hub-pgx-flash')
            self.assertIn('--engine-arg=--model', argv)
            self.assertIn('--engine-arg=' + nl.PGX_MODEL, argv)
            self.assertIn('--engine-arg=--standalone', argv)
            self.assertIn('--engine-arg=--format', argv)
            self.assertIn('--engine-arg=json', argv)

    def test_profile_command_rejects_wrong_model(self):
        parent = Path(__file__).resolve().parents[3] / '.local/tmp'
        parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=parent, prefix='pgx-profile-bad-') as root:
            adapter = nl.NativeLauncher({'private_provider_homes': False}, aplexer='synthetic-a')
            spec = {'workspace': root, 'operation_id': 'op-pgx-bad', 'epoch': 1,
                    'timeout_seconds': 1800, 'model': 'glm-5.3-flash'}
            with self.assertRaises(ValueError):
                adapter.profile_command('hub2-local-pgx-bad', spec, nl.LOCAL_ROUTES['pgx'], 'synthetic prompt')


class PgxInteractiveTest(unittest.TestCase):
    def test_interactive_converts_run_to_mini_like_go(self):
        base = nl.adapter_argv('pgx', 'synthetic prompt', nl.PGX_MODEL)
        child = nl.interactive_argv('pgx', base, 'synthetic prompt', model=nl.PGX_MODEL)
        self.assertIn('mini', child)
        self.assertNotIn('run', child)
        self.assertEqual(child[-2], '--prompt')
        self.assertEqual(child[-1], 'synthetic prompt')
        self.assertIn(nl.PGX_MODEL, child)


class PgxProbeTest(unittest.TestCase):
    def test_heartbeat_probes_without_a_hold_withdraws_on_failure_and_recovers(self):
        client = mock.Mock()
        client.heartbeat.return_value = {'ok': True}
        bridge = agent.Bridge(client, None, [], ['pgx'], executable='python3')
        bridge.launcher.capabilities = lambda: {'pgx': {'headless'}}
        self.assertIn('pgx', bridge.preflight_held_engines())

        def advertised():
            bridge.heartbeat([], include_native_sessions=False)
            return 'pgx' in client.heartbeat.call_args.args[1]

        with mock.patch.object(agent.threading, 'Thread') as thread, \
                mock.patch.object(agent.time, 'monotonic', return_value=0) as clock, \
                mock.patch.object(agent, 'probe_pgx_endpoint_health',
                                  side_effect=[(True, None), (False, 'endpoint_unreachable'),
                                               OSError('down'), (True, None)]) as probe:
            thread.side_effect = lambda *, target, **kw: mock.Mock(start=target)
            self.assertTrue(advertised())
            self.assertFalse(bridge.preflight_held_engines())
            self.assertTrue(advertised())
            self.assertEqual(probe.call_count, 1)
            for expected in [False, False, True]:
                clock.return_value += agent.PGX_PROBE_INTERVAL_S
                self.assertEqual(advertised(), expected)
            self.assertEqual(probe.call_count, 4)

    def _response(self, payload):
        stream = io.BytesIO(json.dumps(payload).encode())
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.__exit__.return_value = False
        response.read.return_value = stream.read()
        return response

    def test_healthy_endpoint_lists_flash(self):
        with mock.patch('urllib.request.urlopen', return_value=self._response({'data': [{'id': 'glm-5.3-flash'}]})):
            self.assertEqual(nl.probe_pgx_endpoint_health(), (True, None))

    def test_endpoint_without_flash_is_not_healthy(self):
        with mock.patch('urllib.request.urlopen', return_value=self._response({'data': [{'id': 'other'}]})):
            ok, reason = nl.probe_pgx_endpoint_health()
            self.assertFalse(ok)
            self.assertEqual(reason, 'model_unavailable')

    def test_unreachable_endpoint_is_not_healthy(self):
        with mock.patch('urllib.request.urlopen', side_effect=OSError('down')):
            ok, reason = nl.probe_pgx_endpoint_health()
            self.assertFalse(ok)
            self.assertEqual(reason, 'endpoint_unreachable')


if __name__ == '__main__':
    unittest.main()
