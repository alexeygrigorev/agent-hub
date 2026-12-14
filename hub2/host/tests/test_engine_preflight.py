"""Intake 62ccfa1e: a native that refused to start on its engine auth check is named."""
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_hub_host import agent
from agent_hub_host import task_output

CHECK = ('{"event": "opencode_auth_target_reimport", "step": "model_list", "failure": "model_unavailable"}\n'
         '{"event": "opencode_auth_check_unavailable", "reason": "engine_auth_check_unavailable", '
         '"step": "model_list", "failure": "model_unavailable"}\n')


class EnginePreflightOutputTest(unittest.TestCase):
    def test_bootstrap_event_lines_map_to_closed_reasons(self):
        self.assertEqual(agent.engine_preflight_failure(CHECK), 'engine_auth_check_unavailable')
        self.assertEqual(agent.engine_preflight_failure(
            '{"event": "opencode_auth_expired", "reason": "engine_auth_expired"}\n'), 'engine_auth_expired')
        for reason in ('engine_auth_check_unavailable', 'engine_auth_expired'):
            self.assertIn(reason, agent.HOST_FAILURE_DETAILS)

    def test_claude_auth_expired_banners_map_to_engine_auth_expired(self):
        for line in (
            'Failed to authenticate: OAuth session expired and could not be refreshed\n',
            'Not logged in · Please run /login\n',
            'Login expired · Please run /login\n',
        ):
            self.assertEqual(agent.engine_preflight_failure(line), 'engine_auth_expired', line)

    def test_antigravity_individual_quota_maps_to_quota_exhausted(self):
        # Intake f4575aca: Antigravity reports per-model exhaustion as
        # "Individual quota reached"; Hub must gate the engine, not retry it.
        for line in (
            'Error: Individual quota reached. Please try again later.\n',
            'individual quota reached for gemini-4-carbon-medium\n',
        ):
            self.assertEqual(agent.engine_preflight_failure(line), 'quota_exhausted', line)
        self.assertIn('quota_exhausted', agent.HOST_FAILURE_DETAILS)

    def test_other_output_is_not_a_preflight_failure(self):
        for output in ('', None, 'Traceback: AuthCheckUnavailable\n', '{"event": "fleet_device_auth"}\n',
                       'agent said {"event": "opencode_auth_expired"}\n', '{"event": broken\n',
                       json.dumps({'type': 'text', 'text': '{"event": "opencode_auth_expired"}'}) + '\n'):
            self.assertIsNone(agent.engine_preflight_failure(output), output)


class EnginePreflightRefusalTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.row = {'workspace': self.dir.name, 'session_id': 'sess-1', 'operation_id': 'op-1', 'epoch': 2,
                    'native_id': '11111111-2222-3333-4444-555555555555', 'tag': 'task-hub2-sess-1'}
        self.frames = []
        self.bridge = types.SimpleNamespace(_managed_socket=types.SimpleNamespace(send=self.frames.append))

    def refusal(self, output):
        with mock.patch.object(task_output, 'capture_task_output', return_value=output) as capture:
            reason = agent.Bridge._engine_preflight_refusal(self.bridge, self.row)
        return reason, capture

    def test_auth_check_refusal_is_typed_and_reported_loudly(self):
        reason, capture = self.refusal(CHECK)
        self.assertEqual(reason, 'engine_auth_check_unavailable')
        self.assertEqual(capture.call_args.args[0], 'hub2-sess-1')
        self.assertTrue(capture.call_args.kwargs['retained_only'])
        frame = json.loads(self.frames[0])
        self.assertEqual({k: frame[k] for k in ('type', 'stage', 'reason', 'session_id', 'operation_id', 'epoch')},
                         {'type': 'host.error', 'stage': 'host_runtime', 'reason': 'engine_auth_check_unavailable',
                          'session_id': 'sess-1', 'operation_id': 'op-1', 'epoch': 2})
        # Intake 4b6f6d3f AC3: the closed step/failure facts name why it refused.
        self.assertEqual(frame['detail'], agent.HOST_FAILURE_DETAILS['engine_auth_check_unavailable']
                         + ' (step=model_list failure=model_unavailable)')
        self.assertEqual(self.bridge._engine_preflight_details['sess-1'], frame['detail'])

    def test_bootstrap_refusal_gates_go_until_a_real_health_check_passes(self):
        # Intake f488c75c AC3: go stays gated past 30 minutes until a real check passes.
        self.assertEqual(agent.Bridge.preflight_held_engines(self.bridge), set())
        self.refusal(CHECK)
        self.assertEqual(agent.Bridge.preflight_held_engines(self.bridge), {'go'})
        since = self.bridge._engine_preflight_holds['go']
        self.assertEqual(agent.Bridge.preflight_held_engines(self.bridge, since + agent.ENGINE_PREFLIGHT_HOLD_S * 4), {'go'})
        # Failing probe keeps it gated.
        self.bridge.preflight_held_engines = lambda now=None: agent.Bridge.preflight_held_engines(self.bridge, now)
        self.bridge.probe_engine_health = lambda engine: (False, 'model_unavailable')
        cleared = agent.Bridge.check_held_engines_once(self.bridge, now=since + agent.ENGINE_PREFLIGHT_PROBE_INTERVAL_S, wall_now_ms=1_800_000_000_000)
        self.assertEqual(cleared, [])
        self.assertEqual(agent.Bridge.preflight_held_engines(self.bridge), {'go'})
        # Passing probe clears the gate and records engine_health_checks for Hub.
        # +1 s: `since` is a real monotonic float, and with a small value (a fresh CI
        # runner) (since + 2i) - (since + i) can round below i and skip the probe.
        self.bridge.probe_engine_health = lambda engine: (True, None)
        cleared = agent.Bridge.check_held_engines_once(self.bridge, now=since + agent.ENGINE_PREFLIGHT_PROBE_INTERVAL_S * 2 + 1, wall_now_ms=1_800_000_600_000)
        self.assertEqual(cleared, ['go'])
        self.assertEqual(agent.Bridge.preflight_held_engines(self.bridge), set())
        self.assertEqual(self.bridge._engine_health_passed['go'], {'ok': True, 'checked_at': 1_800_000_600_000})

    def test_claude_banner_does_not_hold_the_go_engine(self):
        self.refusal('Not logged in · Please run /login\n')
        self.assertEqual(agent.Bridge.preflight_held_engines(self.bridge), set())

    def test_preflight_facts_are_closed(self):
        self.assertEqual(agent.engine_preflight_facts(
            '{"event": "opencode_auth_check_unavailable", "step": "auth_export", "failure": "spawn_error", "exit_code": 3}\n'),
            ['step=auth_export', 'failure=spawn_error', 'exit_code=3'])
        self.assertEqual(agent.engine_preflight_facts(
            '{"event": "opencode_auth_check_unavailable", "step": "C:\\\\secret path", "failure": 7}\n'), [])
        self.assertIsNone(agent.engine_preflight_facts('plain text\n'))

    def test_a_worker_that_proved_it_was_live_is_never_a_preflight_refusal(self):
        (Path(self.dir.name) / '.local').mkdir()
        (Path(self.dir.name) / '.local' / 'first-action-hub2-sess-1.json').write_text('{}')
        reason, capture = self.refusal(CHECK)
        self.assertIsNone(reason)
        capture.assert_not_called()
        self.assertEqual(self.frames, [])

    def test_unavailable_output_is_not_evidence(self):
        with mock.patch.object(task_output, 'capture_task_output', side_effect=RuntimeError('task_output_unavailable')):
            self.assertIsNone(agent.Bridge._engine_preflight_refusal(self.bridge, self.row))
        self.assertEqual(self.frames, [])

    def test_non_claude_auth_expired_does_not_poison_claude_auth_cache(self):
        self.bridge._claude_auth_cache = ('ok', 123.0)
        reason, _ = self.refusal('{"event": "opencode_auth_expired", "reason": "engine_auth_expired"}\n')
        self.assertEqual(reason, 'engine_auth_expired')
        self.assertIsNone(self.bridge._claude_auth_cache)


if __name__ == '__main__':
    unittest.main()
