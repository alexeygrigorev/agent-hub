import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent_hub_host.agent import Journal
from agent_hub_host import exiting_reaper as reaper


class ExitingReaperTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.journal = Journal(Path(self.temp.name) / 'journal.sqlite')
        self.addCleanup(lambda: self.journal.db.close())
        with self.journal.db as db:
            db.execute("INSERT INTO launches(operation_id,session_id,epoch,digest,workspace,tag,state,native_id) "
                       "VALUES('operation','session',1,'digest',?,'task-hub2-session','running','native')", (self.temp.name,))
        self.row = self.journal.db.execute('SELECT * FROM launches').fetchone()
        self.native = {'id': 'native', 'tag': self.row['tag'], 'workspace': self.temp.name,
                       'created_at_ms': 1000, 'phase': 'exiting'}
        self.bridge = SimpleNamespace(journal=self.journal, native=Mock(), attempt_label=lambda *args: 'attempt')

    def reap(self, now, native=None):
        with patch.object(reaper.time, 'time', return_value=now / 1000):
            return reaper.reap(self.bridge, self.row, self.native if native is None else native)

    def test_persistent_grace_then_native_containment_stop_without_finish(self):
        self.assertFalse(self.reap(2000))
        self.assertFalse(self.reap(61999))
        # Restart the journal: elapsed exiting age is not renewed by restarts.
        self.journal.db.close()
        self.journal = Journal(Path(self.temp.name) / 'journal.sqlite')
        self.bridge.journal = self.journal
        self.assertTrue(self.reap(62000))
        self.bridge.native.assert_called_once_with('kill', 'native', '--grace-ms', '1000', timeout=5)
        self.assertEqual(self.journal.db.execute('SELECT state FROM launches').fetchone()[0], 'running')
        self.assertEqual(self.journal.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)

    def test_running_and_new_incarnation_reset_grace(self):
        self.reap(2000)
        self.reap(62000, {**self.native, 'phase': 'running'})
        self.assertFalse(self.reap(63000))
        self.assertFalse(self.reap(124000, {**self.native, 'created_at_ms': 3000}))
        self.bridge.native.assert_not_called()

    def test_drifted_or_deleted_workspace_requires_exact_origin_and_attempt(self):
        origin = {**self.native, 'workspace': '/elsewhere', 'cwd': self.temp.name,
                  'labels': {'hub.managed': 'true', 'hub.session': 'session', 'hub.attempt': 'attempt'}}
        self.assertFalse(self.reap(2000, origin))
        self.assertTrue(self.reap(62000, origin))
        for change in ({'cwd': '/another-owner'}, {'labels': {'hub.managed': 'true'}},
                       {'labels': {**origin['labels'], 'hub.attempt': 'old-attempt'}},
                       {'id': 'other-native'}, {'tag': 'other-tag'}, {'created_at_ms': True}):
            self.bridge.native.reset_mock()
            self.assertFalse(self.reap(63000, {**origin, **change}))
            self.bridge.native.assert_not_called()
        deleted = {**origin, 'workspace': self.temp.name + ' (deleted)'}
        self.assertTrue(self.reap(64000, deleted))

    def test_journal_fence_change_prevents_stop(self):
        self.reap(2000)
        with self.journal.db as db:
            db.execute('UPDATE launches SET epoch=2')
        self.assertFalse(self.reap(62000))
        self.bridge.native.assert_not_called()

    def test_failed_stop_retains_custody_and_retries(self):
        self.reap(2000)
        self.bridge.native.side_effect = subprocess.TimeoutExpired('kill', 5)
        self.assertFalse(self.reap(62000))
        self.assertEqual(self.journal.db.execute('SELECT state FROM launches').fetchone()[0], 'running')
        self.bridge.native.side_effect = None
        self.assertTrue(self.reap(63000))

    def test_unavailable_or_malformed_status_never_authorizes_stop(self):
        for result in (subprocess.CompletedProcess([], 1, '', ''),
                       subprocess.CompletedProcess([], 0, 'not json', ''),
                       subprocess.CompletedProcess([], 0, '[]', '')):
            self.bridge.native.reset_mock()
            self.bridge.native.return_value = result
            self.assertFalse(reaper.reap(self.bridge, self.row))
            self.assertEqual(self.bridge.native.call_count, 1)

    def test_null_phase_falls_back_to_exiting_state(self):
        null_phase = {**self.native, 'phase': None, 'state': 'exiting'}
        self.assertFalse(self.reap(2000, null_phase))
        self.assertTrue(self.reap(62000, null_phase))
        self.bridge.native.assert_called_once_with('kill', 'native', '--grace-ms', '1000', timeout=5)


if __name__ == '__main__':
    unittest.main()
