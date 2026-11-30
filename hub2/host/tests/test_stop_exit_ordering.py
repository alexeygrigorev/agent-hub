"""The exit caused by an in-flight STOP never overtakes the STOP ACK in the outbox."""
import unittest

import test_host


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
