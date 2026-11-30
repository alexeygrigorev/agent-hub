"""Tests for scripts/check-model-generations.py across engines."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts' / 'check-model-generations.py'
SPEC = importlib.util.spec_from_file_location('check_model_generations', SCRIPT)
assert SPEC and SPEC.loader
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


class ModelGenerationTests(unittest.TestCase):
    def test_committed_configs_pass_and_discovery_prefers_newest(self):
        latest = MOD.select_latest_generation([
            'gpt-6.1-sol', 'gpt-6.2-sol', 'gpt-6-sol',
            'gpt-6-astra', 'gpt-6.2-astra',
            'gpt-5.6-luna', 'gpt-6-luna',
        ])
        self.assertEqual(latest['gpt:sol'], 'gpt-6.2-sol')
        self.assertEqual(latest['gpt:astra'], 'gpt-6.2-astra')
        self.assertEqual(latest['gpt:luna'], 'gpt-6-luna')

        errors = MOD.check_model_generations(
            ROOT / 'config' / 'model-policy.json',
            ROOT / 'config' / 'model-routing.json',
            discovered={'codex': ['gpt-6.2-sol', 'gpt-6.1-sol', 'gpt-6.2-astra', 'gpt-6-astra', 'gpt-6-luna']},
        )
        self.assertEqual(errors, [])

    def test_older_generation_pin_fails_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            policy = json.loads((ROOT / 'config' / 'model-policy.json').read_text(encoding='utf-8'))
            routing = json.loads((ROOT / 'config' / 'model-routing.json').read_text(encoding='utf-8'))

            # Pin sol back to 6.1 while 6.2 is discovered -> must fail.
            for row in policy['candidates']:
                if row['id'] == 'codex-sol-medium':
                    row['model'] = 'gpt-6.1-sol'
            for row in routing['models']:
                if row['id'] == 'sol':
                    row['model'] = 'gpt-6.1-sol'

            p_file = tmp_path / 'model-policy.json'
            r_file = tmp_path / 'model-routing.json'
            p_file.write_text(json.dumps(policy), encoding='utf-8')
            r_file.write_text(json.dumps(routing), encoding='utf-8')

            errors = MOD.check_model_generations(
                p_file, r_file,
                discovered={'codex': ['gpt-6.2-sol', 'gpt-6.1-sol', 'gpt-6.2-astra', 'gpt-6-luna']},
            )
            self.assertTrue(any('gpt-6.1-sol' in err and 'gpt-6.2-sol' in err for err in errors), errors)


if __name__ == '__main__':
    unittest.main()
