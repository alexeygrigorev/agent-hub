"""The exit caused by an in-flight STOP never overtakes the STOP ACK in the outbox."""
import subprocess
import time
import unittest
from unittest.mock import patch

import test_host
from agent_hub_host.launch_reaper import observation_thread, reap_expired_launches
from agent_hub_host.native_inventory import collect_native_inventory


class StopExitOrderingTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_host.HostTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.fixture.bridge.offer(self.fixture.offer())
        self.db = self.fixture.journal.db

    def outbox(self, suffix):
        return self.db.execute("SELECT rowid FROM outbox WHERE path LIKE ?", ('%' + suffix,)).fetchall()

    def test_exit_report_waits_for_the_stop_ack_instead_of_overtaking_it(self):
        bridge, native = self.fixture.bridge, self.fixture.native
        run = bridge._run_command
        seen = {}

        def stop_whose_signal_already_ended_the_workload(command):
            # The exit watcher sweeps while the stop is still verifying its kill.
            native(['aplexer', 'kill', native.process['id']])
            bridge.reconcile()
            seen['finish_during_stop'] = self.outbox('/finish')
            seen['in_flight'] = bridge._stop_in_flight('session-1')
            return run(command)

        bridge._run_command = stop_whose_signal_already_ended_the_workload
        result = bridge.command({'id': 'stop-1', 'session_id': 'session-1', 'epoch': 1, 'kind': 'stop'})
        self.assertTrue(result['stopped'])
        self.assertEqual(seen, {'finish_during_stop': [], 'in_flight': True})
        self.assertFalse(bridge._stop_in_flight('session-1'))
        bridge.reconcile()
        ack, finish = self.outbox('/ack?safety=operator_stop'), self.outbox('/finish')
        self.assertEqual((len(ack), len(finish)), (1, 1))
        self.assertLess(ack[0][0], finish[0][0], 'STOP ACK must be flushed before the exit receipt')

    def test_failed_stop_clears_the_in_flight_mark(self):
        bridge = self.fixture.bridge

        def boom(command):
            raise ValueError('command_fence_conflict')

        bridge._run_command = boom
        with self.assertRaises(ValueError):
            bridge.command({'id': 'stop-2', 'session_id': 'session-1', 'epoch': 1, 'kind': 'stop'})
        self.assertFalse(bridge._stop_in_flight('session-1'))
        bridge.reconcile()  # nothing exited, nothing blocked

    def test_stop_of_absent_native_releases_ram_without_fabricating_exit(self):
        bridge = self.fixture.bridge
        row = self.db.execute('SELECT * FROM launches').fetchone()
        bridge.resolve_launch_native = lambda row, **_: (row['native_id'], None)
        bridge.launcher.inventory = lambda: collect_native_inventory(
            lambda: subprocess.CompletedProcess(['a'], 0, '[]', ''))
        with patch('agent_hub_host.native_containment.missing', return_value='windows_job_absent'):
            result = bridge.command({'id': 'stop-absent', 'session_id': row['session_id'],
                                     'epoch': row['epoch'], 'kind': 'stop',
                                     'deadline_ms': int(time.time()*1000)+60000})
        self.assertTrue(result['stopped'])
        self.assertEqual(result['evidence'], 'native_absent')
        self.assertEqual(result['containment'], 'windows_job_absent')
        self.assertEqual(result['native_id'], row['native_id'])
        self.assertEqual(self.db.execute('SELECT state FROM launches').fetchone()[0], 'native_absent')
        self.assertIsNone(self.db.execute('SELECT 1 FROM resource_reservations').fetchone())
        self.assertFalse(self.outbox('/finish'))

    def test_reconcile_releases_running_reservation_before_deadline_for_missing_native(self):
        bridge = self.fixture.bridge
        self.fixture.native.process = None
        bridge.launcher.inventory = lambda: collect_native_inventory(
            lambda: subprocess.CompletedProcess(['a'], 0, '[]', ''))
        self.assertIsNotNone(self.db.execute('SELECT 1 FROM resource_reservations').fetchone())
        with patch('agent_hub_host.native_containment.missing', return_value='linux_cgroup_absent'):
            bridge.reconcile()
            worker = observation_thread(bridge)
            if worker is not None:
                worker.join(10)
                self.assertFalse(worker.is_alive())
        self.assertEqual(self.db.execute('SELECT state FROM launches').fetchone()[0], 'native_absent')
        self.assertIsNone(self.db.execute('SELECT 1 FROM resource_reservations').fetchone())
        self.assertFalse(self.outbox('/finish'))

    def test_missing_registry_does_not_confirm_stop_or_release_a_live_workload(self):
        bridge = self.fixture.bridge
        row = self.db.execute('SELECT * FROM launches').fetchone()
        bridge.lookup = lambda *_args, **_kwargs: None
        bridge.native = lambda *_args, **_kwargs: subprocess.CompletedProcess(['a'], 1, '', '')
        bridge.launcher.inventory = lambda: collect_native_inventory(
            lambda: subprocess.CompletedProcess(['a'], 0, '[]', ''))
        # A detached workload remains in its named job after the registry
        # record disappears. The independent kernel probe refuses absence.
        with patch('agent_hub_host.native_containment.missing', return_value=None) as containment:
            bridge.reconcile()
            worker = observation_thread(bridge)
            if worker is not None:
                worker.join(10)
                self.assertFalse(worker.is_alive())
            self.assertIsNotNone(self.db.execute('SELECT 1 FROM resource_reservations').fetchone())
            result = bridge.command({'id': 'stop-unproven-absence', 'session_id': row['session_id'],
                                     'epoch': row['epoch'], 'kind': 'stop'})
        self.assertGreaterEqual(containment.call_count, 2)
        self.assertEqual(result['error'], 'stop_unconfirmed')
        self.assertEqual(self.db.execute('SELECT state FROM launches').fetchone()[0], 'running')
        self.assertIsNotNone(self.db.execute('SELECT 1 FROM resource_reservations').fetchone())
        self.assertFalse(self.outbox('/finish'))

    def test_stop_after_deadline_reclamation_rechecks_the_exact_binding(self):
        bridge = self.fixture.bridge
        row = self.db.execute('SELECT * FROM launches').fetchone()
        bridge.resolve_launch_native = lambda row, **_: (row['native_id'], None)
        bridge.launcher.inventory = lambda: collect_native_inventory(
            lambda: subprocess.CompletedProcess(['a'], 0, '[]', ''))
        with self.db:
            self.db.execute('UPDATE launches SET runtime_deadline=?', (int(time.time()*1000)-1000,))
        with patch('agent_hub_host.native_containment.missing', return_value='windows_job_absent') as containment:
            reap_expired_launches(bridge)
            worker = observation_thread(bridge)
            if worker is not None:
                worker.join(10)
                self.assertFalse(worker.is_alive())
            self.assertEqual(self.db.execute('SELECT state FROM launches').fetchone()[0], 'native_absent')
            self.assertIsNone(self.db.execute('SELECT 1 FROM resource_reservations').fetchone())
            containment.reset_mock()
            result = bridge.command({'id': 'stop-after-deadline', 'session_id': row['session_id'],
                                     'epoch': row['epoch'], 'kind': 'stop'})
            containment.assert_called_once_with(row['native_id'])
        self.assertEqual(result['evidence'], 'native_absent')
        self.assertEqual(len(self.outbox('/finish')), 1)  # Only the unconfirmed expiry report.

    def test_stop_rechecks_custody_when_reconciliation_reclaims_ram_during_lookup(self):
        bridge = self.fixture.bridge
        row = self.db.execute('SELECT * FROM launches').fetchone()
        bridge.lookup = lambda *_args, **_kwargs: None
        bridge.launcher.inventory = lambda: collect_native_inventory(
            lambda: subprocess.CompletedProcess(['a'], 0, '[]', ''))

        def resolve(snapshot, **_):
            self.assertEqual(snapshot['state'], 'running')
            bridge.reconcile()
            worker = observation_thread(bridge)
            if worker is not None:
                worker.join(10)
                self.assertFalse(worker.is_alive())
            self.assertEqual(self.db.execute('SELECT state FROM launches').fetchone()[0], 'native_absent')
            self.assertIsNone(self.db.execute('SELECT 1 FROM resource_reservations').fetchone())
            return snapshot['native_id'], None

        bridge.resolve_launch_native = resolve
        with patch('agent_hub_host.native_containment.missing', return_value='linux_cgroup_absent') as containment:
            result = bridge.command({'id': 'stop-during-reclaim', 'session_id': row['session_id'],
                                     'epoch': row['epoch'], 'kind': 'stop'})
        self.assertEqual(result['evidence'], 'native_absent')
        self.assertEqual(containment.call_count, 2)
        self.assertFalse(self.outbox('/finish'))
