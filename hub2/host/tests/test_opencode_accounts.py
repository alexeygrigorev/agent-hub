"""Intake f488c75c AC3/AC7: per-account OpenCode auth stores and real health probing."""
import json
import sys
import tempfile
import unittest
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
