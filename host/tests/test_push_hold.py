"""Hub per-project push hold honoured by the pre-push gate (intake 925137a1)."""
import json
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_hub_host import prepush  # noqa: E402

URL = 'git@github.com:DataTalksClub/website.git'


def runner(payload=None, fail=False):
    def run(cmd, **kwargs):
        assert cmd == ['hub', 'repos', 'holds']
        if fail:
            raise subprocess.CalledProcessError(1, cmd)
        return SimpleNamespace(stdout=json.dumps(payload))
    return run


class PushHoldTests(unittest.TestCase):
    def test_held_project_refuses(self):
        held = {'items': [{'project': 'DataTalksClub/website', 'aliases': [], 'reason': 'queue'}]}
        reason = prepush.push_hold_refusal('.', URL, runner(held))
        self.assertIn('DataTalksClub/website', reason)
        self.assertIn('queue', reason)

    def test_other_project_and_empty_allowed(self):
        other = {'items': [{'project': 'someone/else', 'aliases': []}]}
        self.assertIsNone(prepush.push_hold_refusal('.', URL, runner(other)))
        self.assertIsNone(prepush.push_hold_refusal('.', URL, runner({'items': []})))

    def test_unreadable_list_does_not_block(self):
        self.assertIsNone(prepush.push_hold_refusal('.', URL, runner(fail=True)))


if __name__ == '__main__':
    unittest.main()


class RepoHoldCliTests(unittest.TestCase):
    def test_hold_and_release_patch_metadata(self):
        from unittest.mock import patch
        from agent_hub_host import repos
        calls = []

        def fake(method, path, payload=None, *a, **k):
            calls.append((method, path, payload))
            return {'repo': {'metadata': {'keep': 1, 'push_hold': {'held': True}}}}
        with patch.object(repos.intake, 'request', fake):
            repos.execute(SimpleNamespace(repos_cmd='hold', name='DataTalksClub/website', reason='queue'))
            repos.execute(SimpleNamespace(repos_cmd='release', name='DataTalksClub/website'))
            repos.execute(SimpleNamespace(repos_cmd='holds'))
        held = calls[1][2]['metadata']
        self.assertEqual((calls[1][0], held['keep'], held['push_hold']['reason'], held['push_hold']['held']), ('PATCH', 1, 'queue', True))
        self.assertEqual(calls[3][2], {'metadata': {'keep': 1}})
        self.assertEqual(calls[4][1], '/api/push-holds')
