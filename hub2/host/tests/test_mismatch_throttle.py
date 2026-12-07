"""Intake 7051a7c4 AC3: a persistent native_identity_mismatch must not spin forever.

Sessions 0be0c42d and 41f44e5e logged an ERROR every few seconds without ever
reconciling (deleted-worktree workspace suffix). live_sessions now counts
consecutive mismatches per session, reports the observation for the first 5,
then stops re-reporting and drops to a throttled warning so the loop is
bounded; a success clears it.
"""
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_hub_host.agent import Bridge, Journal


class FakeClient:
    base_url = "http://127.0.0.1:1"

    def request(self, *args, **kwargs):
        return {}


class MismatchThrottleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.ws = self.root / "ws"
        self.ws.mkdir(mode=0o700)
        self.journal = Journal(self.root / "private" / "journal.sqlite")
        self.bridge = Bridge(FakeClient(), self.journal, [self.root], ["codex"],
                             executable=sys.executable, runner=mock.Mock(),
                             launcher_config={"routes": {"codex": {"provider": "codex"}}},
                             machine_id="machine-1")
        with self.journal.db:
            self.journal.db.execute(
                "INSERT INTO launches(operation_id,session_id,epoch,digest,workspace,tag,native_id,state,interactive,native_dispatch_started) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("op-1", "session-1", 1, "d" * 64, str(self.ws),
                 "task-hub2-session-1", "11111111-2222-4333-8444-555555555555",
                 "running", 0, 1))

    def test_consecutive_mismatches_are_bounded_and_success_clears(self):
        records: list[logging.LogRecord] = []
        handler = logging.Handler()
        handler.emit = lambda record: records.append(record)  # type: ignore[method-assign]
        logger = logging.getLogger("agent_hub_host.agent")
        logger.addHandler(handler)
        try:
            with mock.patch.object(self.bridge, "resolve_launch_native",
                                   side_effect=RuntimeError("native_identity_mismatch")), \
                 mock.patch.object(self.bridge, "_report_native_observation") as report:
                for _ in range(8):
                    self.assertEqual(self.bridge.live_sessions(), [])
            errors = [r for r in records if r.levelno >= logging.ERROR]
            warnings = [r for r in records if r.levelno == logging.WARNING]
            # First 5 mismatches log the full ERROR; beyond that the loop is
            # throttled to a single WARNING per 5 minutes (one here).
            self.assertEqual(len(errors), 5)
            self.assertEqual(len(warnings), 1)
            self.assertIn("throttling", warnings[0].getMessage())
            self.assertEqual(self.bridge._mismatch_counts.get("session-1"), 8)
            # The observation is reported only for the first 5 sweeps; past
            # the bound nothing re-sends it, so the loop cannot spin loudly
            # forever waiting on a deleted worktree.
            self.assertEqual(report.call_count, 5)
            # A reconciled (successful) observation clears the count.
            with mock.patch.object(self.bridge, "resolve_launch_native",
                                   return_value=("11111111-2222-4333-8444-555555555555",
                                                 {"phase": "exited", "containment_empty": True,
                                                  "exit": {"code": 0, "exited_at_ms": 1}})):
                entries = self.bridge.live_sessions()
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["phase"], "exited")
            self.assertNotIn("session-1", getattr(self.bridge, "_mismatch_counts", {}))
        finally:
            logger.removeHandler(handler)


if __name__ == "__main__":
    unittest.main()
