import base64
import datetime
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from agent_hub_host import provider_home
from agent_hub_host.providers import provision

ZAI_BUNDLE_FILE = '.config/goz/config.json'
ZAI_BUNDLE = json.dumps({'config': {'schemaVersion': 1}, 'zai_token': 'synthetic-zai-token-no-spaces',
                         'zai_base_url': 'https://api.z.ai/api/anthropic'})


class ProvisionTests(unittest.TestCase):
    claude_access_bundle = json.dumps({'claudeAiOauth': {
        'accessToken': 'synthetic-claude-access-token', 'refreshToken': 'synthetic-claude-refresh-token',
        'expiresAt': int(time.time() * 1000) + 12 * 60 * 60 * 1000,
    }})

    def test_claude_sdk_must_be_the_fable_capable_release(self):
        self.assertEqual(provider_home.SDK_VERSIONS['claude'], '2.1.354')
        with mock.patch.object(provider_home.shutil, 'which', return_value='/usr/bin/claude'), \
             mock.patch.object(provider_home.subprocess, 'run', return_value=mock.Mock(
                 returncode=0, stdout='2.1.354\n')):
            self.assertEqual(provider_home.sdk_version('claude'), '2.1.354')
        with mock.patch.object(provider_home.shutil, 'which', return_value='/usr/bin/claude'), \
             mock.patch.object(provider_home.subprocess, 'run', return_value=mock.Mock(
                 returncode=0, stdout='2.1.289\n')):
            with self.assertRaisesRegex(ValueError, 'provider_sdk_refresh_policy_unverified'):
                provider_home.sdk_version('claude')

    def test_codex_sdk_accepts_supported_releases_at_or_above_floor(self):
        def probe(stdout):
            with mock.patch.object(provider_home.shutil, 'which', return_value='/usr/bin/codex'), \
                 mock.patch.object(provider_home.subprocess, 'run', return_value=mock.Mock(
                     returncode=0, stdout=stdout, stderr='')):
                return provider_home.sdk_version('codex')
        self.assertEqual(probe('codex-cli 0.166.0\n'), '0.166.0')
        # DESKTOP-FP4OP26 regression: Hub engine updates installed 0.171.0.
        self.assertEqual(probe('codex-cli 0.171.0\n'), '0.171.0')
        self.assertEqual(probe('codex-cli 1.0.2\n'), '1.0.2')
        for refused in ('codex-cli 0.165.9\n', 'codex-cli 0.172.0-alpha.1\n', 'codex-cli\n',
                        'codex-cli 0.171.0\nnode 22.1.0\n'):
            with self.subTest(stdout=refused):
                with self.assertRaisesRegex(ValueError, 'provider_sdk_refresh_policy_unverified'):
                    probe(refused)
        with mock.patch.object(provider_home.shutil, 'which', return_value='/usr/bin/codex'), \
             mock.patch.object(provider_home.subprocess, 'run', return_value=mock.Mock(
                 returncode=1, stdout='codex-cli 0.171.0\n', stderr='')):
            with self.assertRaisesRegex(ValueError, 'provider_sdk_refresh_policy_unverified'):
                provider_home.sdk_version('codex')

    def _codex_bundle(self):
        now = time.time()
        claims = {'exp': int(now) + 12 * 3600}
        segment = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')
        refreshed = datetime.datetime.fromtimestamp(now - 60, datetime.timezone.utc).isoformat().replace('+00:00', 'Z')
        return json.dumps({'tokens': {'access_token': 'eyJhbGciOiJub25lIn0.' + segment + '.c2ln',
                                      'refresh_token': 'synthetic-codex-refresh-token'},
                           'last_refresh': refreshed})

    def _provision_codex(self, root, version_stdout):
        bundle = self._codex_bundle()
        calls = []

        class Client:
            def request(self, method, path, body=None):
                calls.append((method, path, body))
                if method == 'GET' and '/credentials?' in path:
                    return {'generation': 4, 'files': {provider_home.PATHS['codex']: bundle}}
                if method == 'GET':
                    return {'account': {'provider': 'codex'}}
                return {'acknowledged': True}

        launch = {'engine': 'codex', 'model': 'gpt-6.2-sol', 'timeout_seconds': 3600,
                  'worker_context': {'machine_id': 'DESKTOP-FP4OP26'}}
        offer = {'account_id': 'codex-central', 'session_id': 'session-1', 'operation_id': 'operation-1', 'epoch': 1}
        with mock.patch.object(provider_home.shutil, 'which', return_value='/usr/bin/codex'), \
             mock.patch.object(provider_home.subprocess, 'run', return_value=mock.Mock(
                 returncode=0, stdout=version_stdout, stderr='')):
            manifest = provision(Client(), offer, launch, root, {'codex': {'provider': 'codex'}})
            verified = provider_home.verify(manifest)
        return manifest, verified, calls

    @unittest.skipIf(os.name == 'nt', 'POSIX private-file fixture')
    def test_codex_0_171_0_materializes_central_generation(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest, verified, calls = self._provision_codex(Path(directory), 'codex-cli 0.171.0\n')
            self.assertEqual(verified['sdk_version'], '0.171.0')
            self.assertEqual(verified['generation'], 4)
            self.assertTrue(verified['access_only'])
            home = Path(manifest).parent / 'home'
            native = json.loads((home / provider_home.PATHS['codex']).read_text())
            self.assertEqual(native['tokens']['refresh_token'], '')
            self.assertEqual(calls[-1], ('POST', '/api/accounts/codex-central/api/account/credentials',
                                         {'generation': 4}))

    @unittest.skipIf(os.name == 'nt', 'POSIX private-file fixture')
    def test_materialization_refusal_names_underlying_slug(self):
        from agent_hub_host.agent import closed_host_failure
        with tempfile.TemporaryDirectory() as directory, self.assertLogs('agent_hub_host.providers', 'WARNING') as logs:
            with self.assertRaises(RuntimeError) as raised:
                self._provision_codex(Path(directory), 'codex-cli 0.165.0\n')
        self.assertEqual(raised.exception.args[0],
                         'provider_materialization_refused reason=provider_sdk_refresh_policy_unverified')
        self.assertIn('reason=provider_sdk_refresh_policy_unverified', logs.output[0])
        reason, detail = closed_host_failure(raised.exception)
        self.assertEqual(reason, 'provider_materialization_refused')
        self.assertIn('reason=provider_sdk_refresh_policy_unverified', detail)

    def test_managed_claude_installs_exact_native_version_without_lifecycle_scripts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'engines'
            calls = []
            system = {'linux': 'linux', 'darwin': 'darwin', 'win32': 'win32'}[provider_home.sys.platform]
            cpu = {'x86_64': 'x64', 'amd64': 'x64', 'aarch64': 'arm64', 'arm64': 'arm64'}[
                provider_home.platform.machine().lower()]
            musl = '-musl' if system == 'linux' and provider_home.platform.libc_ver()[0] == 'musl' else ''

            def fake_npm(argv, **kwargs):
                calls.append(argv)
                staging = Path(argv[argv.index('--prefix') + 1])
                main = staging / 'node_modules' / '@anthropic-ai' / 'claude-code'
                native = staging / 'node_modules' / '@anthropic-ai' / f'claude-code-{system}-{cpu}{musl}'
                main.mkdir(parents=True)
                native.mkdir(parents=True)
                (main / 'package.json').write_text(json.dumps({'version': '2.1.322'}), encoding='utf8')
                (native / 'package.json').write_text(json.dumps({'version': '2.1.322'}), encoding='utf8')
                binary = native / ('claude.exe' if system == 'win32' else 'claude')
                binary.write_text('synthetic native executable', encoding='utf8')
                if system != 'win32':
                    binary.chmod(0o700)
                return mock.Mock(returncode=0)

            with mock.patch.object(provider_home, 'resolve_npm_command', return_value=['npm-fixture']), \
                 mock.patch.object(provider_home.subprocess, 'run', side_effect=fake_npm), \
                 mock.patch.object(provider_home, '_verify_claude_binary', return_value='2.1.322'):
                binary = provider_home.install_managed_claude('2.1.322', root=root)
                replay = provider_home.install_managed_claude('2.1.322', root=root)
                self.assertEqual(len(calls), 1)
                backup = Path(binary + '.old.1797807697375')
                Path(binary).rename(backup)
                backup.write_text('do not reuse', encoding='utf8')
                self.assertEqual(provider_home.install_managed_claude('2.1.322', root=root), binary)
                self.assertEqual(Path(binary).read_text(encoding='utf8'), 'synthetic native executable')
                self.assertEqual(backup.read_text(encoding='utf8'), 'do not reuse')
            self.assertEqual(binary, replay)
            self.assertTrue(Path(binary).is_file())
            self.assertEqual(len(calls), 2)
            self.assertIn('--ignore-scripts', calls[0])
            self.assertIn('--package-lock=false', calls[0])
            self.assertEqual(calls[0][-1], '@anthropic-ai/claude-code@2.1.322')
            with mock.patch.object(provider_home, 'claude_engine_root', return_value=root), \
                 mock.patch.object(provider_home, '_verify_claude_binary', return_value='2.1.322'):
                self.assertEqual(provider_home.verify_managed_claude_binary(binary), '2.1.322')

    def test_managed_claude_refuses_versions_before_fable_support(self):
        with mock.patch.object(provider_home, 'resolve_npm_command') as npm:
            with self.assertRaisesRegex(ValueError, 'provider_sdk_version_too_old'):
                provider_home.install_managed_claude('2.1.304')
        npm.assert_not_called()

    def test_windows_managed_claude_retries_a_timed_out_version_probe(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory).resolve() / 'claude.exe'
            binary.touch()
            timeout = provider_home.subprocess.TimeoutExpired([str(binary), '--version'], 10)
            version = mock.Mock(returncode=0, stdout='2.1.322 (Claude Code)', stderr='')
            with mock.patch.object(provider_home.os, 'name', 'nt'), \
                 mock.patch.object(provider_home, 'Path', return_value=binary), \
                 mock.patch.object(provider_home.subprocess, 'run', side_effect=[timeout, version]) as run:
                self.assertEqual(provider_home._verify_claude_binary(binary, '2.1.322'), '2.1.322')
            self.assertEqual(run.call_count, 2)

    def test_isolated_claude_home_starts_after_onboarding_without_trusting_any_workspace(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            bundle = {provider_home.PATHS['claude']: self.claude_access_bundle}
            binary = str(root / 'claude')
            with mock.patch.object(provider_home, 'verify_managed_claude_binary', return_value='2.1.322'):
                manifest = provider_home.materialize(root, 'claude', 'claude', 1, bundle, 'sonnet', engine_binary=binary)
                env = provider_home.native_environment(manifest)
                self.assertEqual(env['DISABLE_AUTOUPDATER'], '1')
                self.assertEqual(env['CLAUDE_CODE_DISABLE_AUTOUPDATER'], '1')
                config = Path(env['CLAUDE_CONFIG_DIR']) / '.claude.json'
                self.assertEqual(json.loads(config.read_text(encoding='utf8')),
                                 {'hasCompletedOnboarding': True, 'theme': 'dark'})
                config.write_text('{"theme":"light","hasCompletedOnboarding":true}', encoding='utf8')
                self.assertEqual(provider_home.materialize(root, 'claude', 'claude', 1, bundle, 'sonnet', engine_binary=binary),
                                 manifest)
                self.assertEqual(json.loads(config.read_text(encoding='utf8'))['theme'], 'light')

    def test_fable_smoke_uses_the_versioned_binary_and_exact_model(self):
        manifest = '/private/provider/manifest.json'
        data = {'provider': 'claude', 'engine_version': '2.1.322',
                'engine_binary_path': '/private/engines/claude-2.1.322/claude'}
        with mock.patch.object(provider_home, 'verify', return_value=data), \
             mock.patch.object(provider_home, 'native_environment', return_value={'CLAUDE_CONFIG_DIR': '/private/home/.claude'}), \
             mock.patch.object(provider_home, 'clean_provider_environment', return_value={'PATH': '/usr/bin'}), \
             mock.patch.object(provider_home.subprocess, 'run', return_value=mock.Mock(
                 returncode=0, stdout='ok\n', stderr='')) as run, \
             mock.patch.object(provider_home, '_record_claude_fable_smoke') as marker:
            self.assertTrue(provider_home.claude_fable_smoke(manifest))
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], data['engine_binary_path'])
        self.assertEqual(argv[argv.index('--model') + 1], 'claude-fable-5-2')
        self.assertEqual(argv[-1], 'say ok')
        self.assertEqual(run.call_args.kwargs['env']['CLAUDE_CONFIG_DIR'], '/private/home/.claude')
        marker.assert_called_once_with(data['engine_binary_path'], '2.1.322')

    def test_secret_materialization_precedes_generation_ack_and_controller_stays_private(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            calls = []

            class Client:
                token = 'synthetic-parent-token'
                base_url = 'http://127.0.0.1:1'
                def request(self, method, path, body=None):
                    calls.append((method, path, body))
                    if method == 'GET' and '/credentials?' in path:
                        return {'generation': 7, 'files': {ZAI_BUNDLE_FILE: ZAI_BUNDLE}}
                    if method == 'GET':
                        return {'account': {'provider': 'zai'}}
                    self_test.assertTrue((root / 'providers').exists())
                    return {'acknowledged': True}
            self_test = self
            real_materialize = provider_home.materialize
            def no_subprocess(*args, **kwargs):
                raise AssertionError('provision must not spawn helper processes')
            with mock.patch.object(provider_home, 'materialize', wraps=real_materialize) as spy:
                if os.name != 'nt':
                    patcher = mock.patch('subprocess.run', side_effect=no_subprocess)
                    patcher.start()
                    self.addCleanup(patcher.stop)
                launch = {'engine': 'codex', 'model': 'glm-5.3-flash', 'timeout_seconds': 3600,
                          'worker_context': {'machine_id': 'host-1'}}
                offer = {'account_id': 'zai-central', 'session_id': 'session-1', 'operation_id': 'operation-1', 'epoch': 2}
                manifest = provision(Client(), offer, launch, root, {'codex': {'provider': 'zai'}})
                # In-process materialization receives the bundle in memory only:
                # it must never reach an HTTP request body or a child process argv.
                for method, path, body in calls:
                    self_test.assertNotIn(ZAI_BUNDLE, json.dumps(body))
            self.assertEqual(calls[-1], ('POST', '/api/accounts/zai-central/api/account/credentials', {'generation': 7}))
            self.assertEqual(json.loads(Path(manifest).read_text())['generation'], 7)
            # The controller config is gone with the external launcher path: the
            # parent token must never be written into a workspace-adjacent file.
            self.assertEqual(list((root / 'controllers').glob('*')) if (root / 'controllers').exists() else [], [])
            self.assertNotIn('synthetic-parent-token', json.dumps(json.loads(Path(manifest).read_text())))

    def test_materialization_isolated_between_attempts_and_replay_stable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            class Client:
                token = 'synthetic-parent-token'
                base_url = 'http://127.0.0.1:1'
                def request(self, method, path, body=None):
                    if method == 'GET' and '/credentials?' in path:
                        return {'generation': 7, 'files': {ZAI_BUNDLE_FILE: ZAI_BUNDLE}}
                    if method == 'GET':
                        return {'account': {'provider': 'zai'}}
                    return {'acknowledged': True}
            launch = {'engine': 'codex', 'model': 'glm-5.3-flash', 'timeout_seconds': 3600,
                      'worker_context': {'machine_id': 'host-1'}}
            first = {'account_id': 'zai-central', 'session_id': 'session-1', 'operation_id': 'operation-1', 'epoch': 1}
            routes = {'codex': {'provider': 'zai'}}
            manifest1 = provision(Client(), first, dict(launch), root, routes)
            home1 = Path(manifest1).parent / 'home'
            harness = (home1 / '.zcodex' / 'config.toml').read_text()
            self.assertIn('wire_api="zcode"', harness)
            # A mutated materialized home is refused on replay verification.
            (home1 / '.zcodex' / 'config.toml').write_text(harness + '\n# SDK-owned mutation\n')
            with self.assertRaisesRegex(RuntimeError, 'provider_materialization_refused'):
                provision(Client(), first, dict(launch), root, routes)
            second = {**first, 'session_id': 'session-2', 'operation_id': 'operation-2'}
            manifest2 = provision(Client(), second, dict(launch), root, routes)
            replay = provision(Client(), second, dict(launch), root, routes)
            self.assertNotEqual(Path(manifest1).parent, Path(manifest2).parent)
            self.assertEqual(manifest2, replay)
            self.assertEqual((Path(manifest2).parent / 'home' / '.zcodex' / 'config.toml').read_text(), harness)
            higher = {**second, 'epoch': 2}
            manifest3 = provision(Client(), higher, dict(launch), root, routes)
            self.assertNotEqual(Path(manifest2).parent, Path(manifest3).parent)

    def test_wrong_provider_refuses_before_bundles_or_ack(self):
        calls = []

        class Client:
            def request(self, *args):
                calls.append(args)
                return {'account': {'provider': 'zai'}}
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(RuntimeError, 'provider_route_mismatch'):
                provision(Client(), {'account_id': 'codex-central'}, {'engine': 'codex'}, directory,
                          {'codex': {'provider': 'codex'}})
        self.assertEqual(len(calls), 1)

    def test_claude_uses_the_hub_bundle_native_version_fable_smoke_and_sync_ack(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = root / 'manifest.json'
            binary = str(root / 'managed' / 'claude-2.1.322' / 'claude')
            manifest.write_text(json.dumps({'engine_binary_path': binary}), encoding='utf8')
            engine = {'label': 'hub-claude', 'provider': 'claude', 'version': '2.1.322',
                      'revision': '12345678-1234-1234-1234-123456789abc',
                      'credential_generation': 8,
                      'files': {provider_home.PATHS['claude']: self.claude_access_bundle}}
            calls = []

            class Client:
                token = 'synthetic-parent-token'
                base_url = 'https://hub.invalid'
                def request(self, method, path, body=None):
                    calls.append((method, path, body))
                    if method == 'GET' and path == '/api/accounts/claude/api/account':
                        return {'account': {'provider': 'claude'}}
                    if method == 'GET' and path == '/api/engines/sync':
                        return {'engines': [engine], 'latest_version': '2.1.322'}
                    if method == 'GET' and path == '/api/engines/versions':
                        return {'reports': []}
                    if method == 'POST' and path == '/api/engines/version-report':
                        return {'status': 'recorded'}
                    if method == 'POST' and path == '/api/engines/sync-report':
                        return {'status': 'recorded'}
                    raise AssertionError((method, path))

            launch = {'engine': 'claude', 'model': 'fable', 'timeout_seconds': 600}
            offer = {'account_id': 'claude', 'session_id': 'session-1', 'operation_id': 'op-1', 'epoch': 1}
            routes = {'claude': {'provider': 'claude'}}
            with mock.patch.object(provider_home, 'install_managed_claude', return_value=binary) as install, \
                 mock.patch.object(provider_home, 'materialize', return_value=str(manifest)) as materialize, \
                 mock.patch.object(provider_home, 'verify', return_value={'engine_binary_path': binary}), \
                 mock.patch.object(provider_home, 'claude_fable_smoke_is_current', return_value=False), \
                 mock.patch.object(provider_home, 'claude_fable_smoke', return_value=True) as smoke:
                result = provision(Client(), offer, launch, root, routes)

            self.assertEqual(result, str(manifest))
            install.assert_called_once_with('2.1.322')
            materialize.assert_called_once()
            self.assertEqual(materialize.call_args.kwargs['engine_binary'], binary)
            smoke.assert_called_once_with(str(manifest))
            paths = [path for _, path, _ in calls]
            self.assertEqual(paths, ['/api/accounts/claude/api/account', '/api/engines/sync',
                                     '/api/engines/versions', '/api/engines/version-report',
                                     '/api/engines/sync-report'])
            report = calls[-2][2]['engines']['claude']
            self.assertEqual(report, {'installed': '2.1.322', 'latest': '2.1.322', 'result': 'green'})
            sync_report = calls[-1][2]
            self.assertEqual(sync_report['state'], 'synced')
            self.assertEqual(sync_report['items'][0]['credential_generation'], 8)
            self.assertNotIn('synthetic-claude', json.dumps(calls))

    def test_failed_claude_fable_smoke_reports_failure_and_blocks_launch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = root / 'manifest.json'
            manifest.write_text(json.dumps({'engine_binary_path': str(root / 'claude')}), encoding='utf8')
            engine = {'label': 'hub-claude', 'provider': 'claude', 'version': '2.1.322',
                      'revision': '12345678-1234-1234-1234-123456789abc',
                      'credential_generation': 8,
                      'files': {provider_home.PATHS['claude']: self.claude_access_bundle}}
            calls = []

            class Client:
                token = 'synthetic-parent-token'
                base_url = 'https://hub.invalid'
                def request(self, method, path, body=None):
                    calls.append((method, path, body))
                    if path == '/api/accounts/claude/api/account':
                        return {'account': {'provider': 'claude'}}
                    if path == '/api/engines/sync':
                        return {'engines': [engine], 'latest_version': '2.1.322'}
                    if path == '/api/engines/versions':
                        return {'reports': []}
                    if path == '/api/engines/version-report':
                        return {'status': 'recorded'}
                    raise AssertionError((method, path))

            with mock.patch.object(provider_home, 'install_managed_claude', return_value=str(root / 'claude')), \
                 mock.patch.object(provider_home, 'materialize', return_value=str(manifest)), \
                 mock.patch.object(provider_home, 'verify', return_value={'engine_binary_path': str(root / 'claude')}), \
                 mock.patch.object(provider_home, 'claude_fable_smoke_is_current', return_value=False), \
                 mock.patch.object(provider_home, 'claude_fable_smoke', side_effect=ValueError('synthetic failure')):
                with self.assertRaisesRegex(RuntimeError, 'provider_fable_smoke_failed'):
                    provision(Client(), {'account_id': 'claude', 'session_id': 's', 'operation_id': 'o', 'epoch': 1},
                              {'engine': 'claude', 'model': 'fable', 'timeout_seconds': 600}, root,
                              {'claude': {'provider': 'claude'}})
            self.assertEqual(calls[-1][1], '/api/engines/version-report')
            self.assertEqual(calls[-1][2]['engines']['claude']['result'], 'failed')
            self.assertNotIn('/api/engines/sync-report', [path for _, path, _ in calls])

    def test_claude_smoke_false_skips_fable_smoke_and_acks_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / 'manifest.json'
            manifest.write_text(json.dumps({'engine_binary_path': str(root / 'claude')}), encoding='utf8')
            engine = {'label': 'hub-claude', 'provider': 'claude', 'version': '2.1.322',
                      'revision': '22222222-2222-4222-8222-222222222222', 'credential_generation': 60,
                      'files': {provider_home.PATHS['claude']: '{"claudeAiOauth":{"accessToken":"tok"}}'}}
            calls = []

            class Client:
                token = 'synthetic-parent-token'
                base_url = 'https://hub.invalid'
                def request(self, method, path, body=None):
                    calls.append((method, path, body))
                    if path == '/api/accounts/claude/api/account':
                        return {'account': {'provider': 'claude'}}
                    if path == '/api/engines/sync':
                        return {'engines': [engine], 'latest_version': '2.1.322'}
                    if path == '/api/engines/sync-report':
                        return {'status': 'recorded'}
                    raise AssertionError((method, path))

            with mock.patch.object(provider_home, 'install_managed_claude', return_value=str(root / 'claude')), \
                 mock.patch.object(provider_home, 'materialize', return_value=str(manifest)), \
                 mock.patch.object(provider_home, 'claude_fable_smoke') as smoke:
                result = provision(Client(), {'account_id': 'claude', 'session_id': 's', 'operation_id': 'o', 'epoch': 1},
                                   {'engine': 'claude', 'model': 'sonnet', 'timeout_seconds': 600}, root,
                                   {'claude': {'provider': 'claude'}}, smoke=False)
            self.assertEqual(result, str(manifest))
            smoke.assert_not_called()
            self.assertEqual(calls[-1][1], '/api/engines/sync-report')
            self.assertEqual(calls[-1][2]['items'][0]['credential_generation'], 60)

    def test_operator_dataops_and_dapier_junction_for_providers_home(self):
        import os
        import sys
        import types

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            operator = root / 'operator'
            (operator / '.config' / 'dataops').mkdir(parents=True)
            (operator / '.config' / 'dataops' / 'credentials.json').write_text('{"profiles":{}}')
            (operator / '.config' / 'dapier').mkdir(parents=True)
            (operator / '.config' / 'dapier' / 'session.json').write_text('{"session":"synthetic"}')

            worker_home = root / 'providers' / ('a' * 64) / 'claude' / 'home'
            worker_home.mkdir(parents=True)

            env = {'USERPROFILE': str(operator), 'HOME': str(operator)}
            self.assertEqual(provider_home.dataops_environment(env),
                             {'DATAOPS_CONFIG_DIR': str(operator / '.config' / 'dataops')})
            self.assertEqual(provider_home.dataops_environment({'DATAOPS_CONFIG_DIR': '/explicit/dataops'}),
                             {'DATAOPS_CONFIG_DIR': '/explicit/dataops'})

            # POSIX symlink link
            provider_home.link_operator_dapier_session(worker_home, env=env)
            linked = worker_home / '.config' / 'dapier'
            self.assertTrue(linked.is_symlink())
            self.assertEqual(linked.resolve(), (operator / '.config' / 'dapier').resolve())

            # Windows junction link (no admin rights required)
            win_worker = root / 'providers' / ('b' * 64) / 'codex' / 'home'
            win_worker.mkdir(parents=True)
            calls = []
            fake_winapi = types.SimpleNamespace(CreateJunction=lambda src, dst: calls.append((src, dst)))
            with mock.patch.object(provider_home.sys, 'platform', 'win32'), \
                 mock.patch.dict(sys.modules, {'_winapi': fake_winapi}):
                provider_home.link_operator_dapier_session(win_worker, env=env)
            self.assertEqual(calls, [(str(operator / '.config' / 'dapier'), str(win_worker / '.config' / 'dapier'))])


if __name__ == '__main__':
    unittest.main()
