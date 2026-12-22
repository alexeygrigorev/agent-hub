"""Intake 36f9e4b5: a registered (externally launched) session is observed, never launched, stopped or reaped."""
import json
import time
import unittest

import test_host

NATIVE = '9d6f4e5a-1b2c-4d3e-8f90-a1b2c3d4e5f6'


class RegisteredSessionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_host.HostTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.bridge, self.native, self.db = self.fixture.bridge, self.fixture.native, self.fixture.journal.db
        self.workspace = str(self.fixture.root)
        self.native.process = {'id': NATIVE, 'tag': 'sol-analytics-dtc', 'workspace': self.workspace, 'engine': 'codex',
                               'created_at_ms': int(time.time() * 1000) - 5000, 'phase': 'running', 'worker_alive': True,
                               'last_activity_ms': int(time.time() * 1000) - 2000, 'command': ['codex']}
        self.entry = {'session_id': 'reg-session', 'operation_id': 'reg-op:0', 'epoch': 3, 'native_id': NATIVE,
                      'workspace': self.workspace, 'tag': 'sol-analytics-dtc',
                      'runtime_deadline': int(time.time() * 1000) - 1}  # already past: Hub must still not kill it

    def mutating(self):
        return [call for call, _ in self.native.calls if call[1] in {'start', 'send', 'kill', 'stop', 'capture'}]

    def test_adoption_only_observes_the_native_and_is_idempotent(self):
        self.bridge.adopt_registered([self.entry])
        self.bridge.adopt_registered([self.entry])
        rows = self.db.execute('SELECT * FROM launches').fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['state'], rows[0]['registered'], rows[0]['tag'], rows[0]['native_id']),
                         ('running', 1, 'sol-analytics-dtc', NATIVE))
        self.assertEqual(self.mutating(), [])

    def test_wrong_identity_is_not_adopted(self):
        self.bridge.adopt_registered([{**self.entry, 'tag': 'someone-else'}])
        self.assertEqual(self.db.execute('SELECT count(*) FROM launches').fetchone()[0], 0)

    def test_reconcile_past_deadline_never_stops_a_registered_session(self):
        self.bridge.adopt_registered([self.entry])
        self.bridge.reconcile()
        self.assertEqual(self.db.execute('SELECT state FROM launches').fetchone()[0], 'running')
        self.assertEqual(self.mutating(), [])
        self.assertEqual([r for r in self.db.execute('SELECT path FROM outbox').fetchall() if '/finish' in r[0]], [])

    def test_progress_comes_from_pty_activity_and_native_is_reported_live(self):
        self.bridge.adopt_registered([self.entry])
        live = self.bridge.live_sessions()
        self.assertEqual([(e['session_id'], e['phase']) for e in live], [('reg-session', 'running')])
        self.assertTrue(0 <= live[0]['progress_age_ms'] < 60000)

    def test_verified_exit_reports_finish_with_the_native_own_tag(self):
        self.bridge.adopt_registered([self.entry])
        exited_at = int(time.time() * 1000)
        self.native.process.update(phase='exited', worker_alive=False, containment_empty=True,
                                   exit={'code': 0, 'exited_at_ms': exited_at})
        self.bridge.reconcile()
        finish = [r for r in self.db.execute('SELECT path,payload FROM outbox').fetchall() if '/finish' in r[0]]
        self.assertEqual(len(finish), 1)
        payload = json.loads(finish[0]['payload'])
        self.assertEqual(finish[0]['path'], '/api/sessions/reg-session/finish')
        self.assertEqual((payload['operation_id'], payload['epoch'], payload['exit_code'], payload['native_id']),
                         ('reg-op:0', 3, 0, NATIVE))
        self.assertEqual(payload['evidence']['native_identity']['tag'], 'sol-analytics-dtc')
        self.assertEqual(payload['evidence']['native_deadline']['deadline_ms'], self.entry['runtime_deadline'])
        self.assertEqual(payload['evidence']['launcher_state'], 'registered-finished')
        self.assertNotIn('git_salvage', payload['evidence'])
        self.assertEqual(self.db.execute('SELECT state FROM launches').fetchone()[0], 'exited')


if __name__ == '__main__':
    unittest.main()
