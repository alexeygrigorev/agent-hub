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
        assert cmd == ['hub', 'repos', 'holds', '--json']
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
