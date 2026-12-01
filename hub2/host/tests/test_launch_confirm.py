"""Intake 4b6f6d3f AC1: a slow post-start `aplexer status` must not abort a started native."""
import subprocess
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_hub_host import agent


class LaunchConfirmTest(unittest.TestCase):
    def bridge(self, outcomes):
        calls = []

        def lookup(native_id, expected=None, *, timeout=30):
            calls.append(timeout)
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return types.SimpleNamespace(lookup=lookup, LAUNCH_CONFIRM_TIMEOUTS=agent.Bridge.LAUNCH_CONFIRM_TIMEOUTS), calls

    def test_status_timeout_is_retried_with_longer_bounds(self):
        native = {'id': 'n1', 'tag': 't', 'workspace': 'w'}
        bridge, calls = self.bridge([subprocess.TimeoutExpired('aplexer', 30), native])
        self.assertIs(agent.Bridge.confirm_launched(bridge, 'n1', {'tag': 't', 'workspace': 'w'}), native)
        self.assertEqual(calls, [30, 60])

    def test_persistent_timeout_is_typed_not_host_operation_failed(self):
        bridge, calls = self.bridge([subprocess.TimeoutExpired('aplexer', t) for t in (30, 60, 90)])
        with self.assertRaises(RuntimeError) as raised:
            agent.Bridge.confirm_launched(bridge, 'n1', {'tag': 't', 'workspace': 'w'})
        self.assertEqual(raised.exception.args, ('launch_outcome_uncertain',))
        self.assertEqual(agent.closed_host_failure(raised.exception)[0], 'launch_outcome_uncertain')
        self.assertEqual(calls, [30, 60, 90])

    def test_other_errors_are_not_swallowed(self):
        bridge, calls = self.bridge([RuntimeError('native_identity_mismatch')])
        with self.assertRaises(RuntimeError) as raised:
            agent.Bridge.confirm_launched(bridge, 'n1', {})
        self.assertEqual(raised.exception.args, ('native_identity_mismatch',))
        self.assertEqual(calls, [30])


if __name__ == '__main__':
    unittest.main()
