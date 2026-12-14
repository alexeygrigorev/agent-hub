"""Intake f488c75c AC3/AC7: per-account OpenCode auth stores and real health probing."""
import json
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_hub_host import opencode_accounts


def _make_store(root, name, *, create_runtime_db=True):
    base = Path(root) / name
    (base / 'source' / 'opencode').mkdir(parents=True, exist_ok=True)
    (base / 'source-config').mkdir(parents=True, exist_ok=True)
    (base / 'runtime' / 'opencode').mkdir(parents=True, exist_ok=True)
    if create_runtime_db:
        (base / 'runtime' / 'opencode' / 'opencode.db').write_text('db', encoding='utf-8')
    return {
        'binary': str(Path(root) / 'opencode'),
        'source_data': str(base / 'source'),
        'source_config': str(base / 'source-config'),
        'target_data': str(base / 'runtime'),
    }


class OpencodeAccountsTest(unittest.TestCase):
    def test_model_list_2032_and_legacy_providers(self):
        model = {'id': 'muse-spark-1.3-contributor', 'providerID': 'opencode-go'}
        check = opencode_accounts._model_list_has_go_model
        self.assertTrue(check({'location': {'directory': 'desktop'}, 'data': [model]}))
        self.assertFalse(check({'data': [None, dict(model, providerID='opencode'), dict(model, id='free')]}))
        self.assertTrue(check({'providers': [{'id': 'opencode-go', 'models': [model]}]}))
        self.assertTrue(check({'providers': {'opencode-go': {'models': [model['id']]}}}))

    def test_appdata_revision_and_runtime_fallback(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(opencode_accounts.sys, 'platform', 'win32'), \
                patch.dict('os.environ', {'APPDATA': tmp, 'AGENT_HUB_MANAGED_DIR': ''}), patch.object(Path, 'home', return_value=Path(tmp)):
            managed = Path(tmp) / 'agent-hub' / 'managed-engines'
            cfg = _make_store(managed, 'opencode-device-shared-go')
            (Path(cfg['source_data']) / 'opencode' / 'opencode.db').touch()
            (managed / 'opencode-device-default.json').write_text(json.dumps(cfg), encoding='utf-8')
            binary = managed / 'shared-go-new/engine/node_modules/@opencode/cli-windows-x64-baseline/bin/opencode.exe'
            binary.parent.mkdir(parents=True)
            binary.touch()
            runner = Mock(side_effect=[Mock(returncode=0, stdout='{"data":[]}'), Mock(
                returncode=0, stdout='{"location":{}, "data":[{"id":"muse-spark-1.3-contributor","providerID":"opencode-go"}]}')])
            self.assertEqual(opencode_accounts.probe_go_engine_health(runner=runner), (True, None))
            self.assertEqual([call.args[0][0] for call in runner.call_args_list], [str(binary)] * 2)
            runtime, source = [call.kwargs['env'] for call in runner.call_args_list]
            self.assertEqual(runtime['XDG_DATA_HOME'], cfg['target_data'])
            self.assertEqual(source['XDG_CONFIG_HOME'], cfg['source_config'])
            self.assertEqual(source['OPENCODE_DB'], str(Path(cfg['source_data']) / 'opencode' / 'opencode.db'))
            self.assertEqual(opencode_accounts.load_go_account_auths(managed_dir=Path(tmp)), {})

    def test_spawn_error_tries_next_configured_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            accounts = {name: _make_store(tmp, name) for name in opencode_accounts.GO_ACCOUNTS}
            runner = Mock(side_effect=[FileNotFoundError(), Mock(returncode=0,
                stdout='{"providers":{"opencode-go":{"models":["muse-spark-1.3-contributor"]}}}')])
            self.assertEqual(opencode_accounts.probe_go_engine_health(
                {'opencode_auth_accounts': accounts}, runner, Path(tmp)/'subscriptions', tmp), (True, None))
            self.assertEqual(runner.call_count, 2)

    def test_per_account_resolution_never_falls_back_across_accounts(self):
        with tempfile.TemporaryDirectory() as tmp:
            shared = _make_store(tmp, 'shared-go')
            orin = _make_store(tmp, 'go-orin')
            managed = Path(tmp) / 'managed'
            managed.mkdir()
            (managed / 'opencode-device-default.json').write_text(json.dumps(shared), encoding='utf-8')
            subs = Path(tmp) / 'subscriptions.json'
            subs.write_text(json.dumps({'version': 1}), encoding='utf-8')

            # Only shared-go is configured -> go-orin must return None (never shared-go).
            self.assertEqual(
                opencode_accounts.resolve_go_account_auth(None, 'shared-go', subscriptions_path=subs, managed_dir=managed),
                shared,
            )
            self.assertIsNone(
                opencode_accounts.resolve_go_account_auth(None, 'go-orin', subscriptions_path=subs, managed_dir=managed)
            )

            # Adding go-orin in opencode_auth_accounts resolves both independently.
            host_cfg = {'opencode_auth_accounts': {'shared-go': shared, 'go-orin': orin}}
            self.assertEqual(
                opencode_accounts.resolve_go_account_auth(host_cfg, 'shared-go', subscriptions_path=subs, managed_dir=managed),
                shared,
            )
            self.assertEqual(
                opencode_accounts.resolve_go_account_auth(host_cfg, 'go-orin', subscriptions_path=subs, managed_dir=managed),
                orin,
            )

    def test_validate_accounts_map_rejects_shared_store_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            shared = _make_store(tmp, 'shared-go')
            with self.assertRaises(ValueError):
                opencode_accounts.validate_accounts_map({'shared-go': shared, 'go-orin': dict(shared)})

    def test_probe_go_account_health_requires_opencode_go_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_store(tmp, 'shared-go')
            # Free opencode only (desktop NTD9M8 failure signature) -> False, model_unavailable.
            def runner_free(argv, **kwargs):
                return type('R', (), {
                    'returncode': 0,
                    'stdout': json.dumps({'providers': {'opencode': {'models': {'free-model': {}}}}}),
                })()
            self.assertEqual(opencode_accounts.probe_go_account_health(cfg, runner=runner_free), (False, 'model_unavailable'))

            # Valid opencode-go provider with muse-spark-1.3-contributor -> True, None.
            seen_env = {}
            def runner_ok(argv, **kwargs):
                seen_env.update(kwargs.get('env') or {})
                return type('R', (), {
                    'returncode': 0,
                    'stdout': json.dumps({'providers': {'opencode-go': {'models': {'muse-spark-1.3-contributor': {}}}}}),
                })()
            ok, reason = opencode_accounts.probe_go_account_health(
                cfg, runner=runner_ok, base_env={'HTTP_PROXY': 'http://127.0.0.1:8899', 'PATH': '/usr/bin'}
            )
            self.assertEqual((ok, reason), (True, None))
            self.assertNotIn('HTTP_PROXY', seen_env)
            self.assertEqual(seen_env['XDG_DATA_HOME'], cfg['target_data'])


if __name__ == '__main__':
    unittest.main()
