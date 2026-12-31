import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import recovery_checks as checks


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temporary.cleanup)
        self.send = Mock(return_value=True)
        self.state = checks.State(Path(temporary.name) / "state.json", self.send)
        self.backend = Mock()
        self.item = {"id": "test", "state": "running", "intake_id": "work", "created_at": 1000}
        self.record = self.state.data.setdefault("test", {})

    def advance(self, now):
        return checks.sweep_one(self.state, self.backend, self.item, self.record, now, 15)

    def test_wait_then_nudge_stop_and_prove_progress(self):
        self.item["progress_state"] = "waiting_until"
        self.advance(20)
        self.backend.nudge.assert_not_called()
        self.item.pop("progress_state")
        self.advance(20)
        self.advance(34)
        self.backend.nudge.assert_called_once()
        self.backend.stop.assert_not_called()
        self.backend.start.return_value = "replacement"
        self.advance(35)
        self.backend.stop.assert_called_once()
        self.backend.start.assert_called_once()
        self.backend.show.return_value = {"id": "replacement", "state": "running", "created_at": 35000}
        self.assertFalse(self.advance(36))
        self.backend.show.return_value["last_progress_at"] = 37000
        self.assertTrue(self.advance(38))
        self.assertEqual([call.args[1] for call in self.send.call_args_list], ["OPEN", "RECOVERED"])

    def test_pty_echo_does_not_cancel_post_nudge_watch(self):
        self.advance(20)
        self.item["last_activity_at"] = 34000
        self.backend.start.return_value = "replacement"
        self.advance(35)
        self.backend.stop.assert_called_once()

    def test_unconfirmed_stop_fences_then_requires_hub_reconciliation(self):
        self.backend.stop.return_value = False
        self.backend.force.return_value = True
        self.advance(20)
        self.advance(35)
        self.backend.force.assert_called_once_with(self.item)
        self.backend.start.assert_not_called()
        self.item["state"] = "stopped"
        self.backend.start.return_value = "replacement"
        self.advance(36)
        self.backend.start.assert_called_once()
        self.send.assert_called_once()

    def test_force_refuses_a_mislabeled_native_workload(self):
        self.item["native_id"] = "native"
        with patch.object(checks, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = '{"id":"native","phase":"running","labels":{"hub.session":"different"}}'
            self.assertFalse(checks.Hub().force(self.item))
            run.assert_called_once_with("a", "status", "native", "--json")

    def test_expiry_warns_opens_and_recovers_once_across_runs(self):
        now = 100
        expiry = now + 8 * checks.DAY
        status = {"logged_in": True, "refresh_expires_at": expiry * 1000}
        for at, verdict in [(now, status), (now + 1, status), (expiry, {"state": "expired"}),
                            (expiry + 1, {"state": "expired"}),
                            (expiry + 2, {"logged_in": True, "refresh_expires_at": (expiry + 30 * checks.DAY) * 1000})]:
            checks.credential_checks(self.state, at, verdict)
            self.state.save()
            self.state = checks.State(self.state.path, self.send)
        self.assertEqual([call.args[1] for call in self.send.call_args_list], ["EXPIRING", "OPEN", "RECOVERED"])

    def test_config_uses_exact_membership_and_last_assignment(self):
        result = checks.dev_vars("HUB_ADDITIONAL_ADMINS=old\nHUB_ADDITIONAL_ADMINS='ORIN@datatalks.club'\n", checks.KEY)
        self.assertEqual(checks.members(result), checks.EXPECTED_ADDITIONAL_ADMINS)
        self.assertNotEqual(checks.members(result + ",other@datatalks.club"), checks.EXPECTED_ADDITIONAL_ADMINS)

    def test_response_includes_exit_code_and_sanitized_stderr(self):
        completed = Mock(returncode=1, stderr="Session HTTP request failed\nwith status 409\x07", stdout="")
        with self.assertRaisesRegex(ValueError, r"command failed \(exit 1\): Session HTTP request failed with status 409"):
            checks.response(completed)

    def test_sweep_retries_transient_census_failure_without_opening_incident(self):
        self.backend.sessions.side_effect = [
            ValueError("command failed (exit 1): 409 native_inventory_changed"),
            {"sessions": []},
        ]
        sleeps = []
        with patch.object(checks, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "[]"
            checks.sweep(self.state, self.backend, 100, sleep=sleeps.append)
        self.assertEqual(sleeps, [2])
        self.send.assert_not_called()

    def test_sweep_one_owned_session_is_skipped_and_recovers(self):
        # Standing-role sessions (interactive pane, or bound to the
        # OPS_INTAKE intake) are owned by session-ctl role recovery. The
        # generic sweep must never nudge/stop/restart them headless
        # (2026-12-31 kill of oncall ca94990c).
        for owned in ({"interactive": True},
                      {"intake_id": "99204fc9-818d-4c2c-8613-4d02d0caa674"}):
            self.item.update(owned)
            self.record.update(nudged=10, replacement="headless-replacement", started=20)
            self.state.alerts["session-test"] = ["OPEN"]
            self.assertTrue(self.advance(100000))
            self.backend.nudge.assert_not_called()
            self.backend.stop.assert_not_called()
            self.backend.start.assert_not_called()
            self.assertIn("RECOVERED", [call.args[1] for call in self.send.call_args_list])
            self.send.reset_mock()
            self.state.alerts["session-test"] = ["OPEN"]
            self.item.pop("interactive", None)
            self.item["intake_id"] = "work"

    def test_sweep_skips_standing_and_interactive_sessions(self):
        standing = {"id": "standing", "state": "running", "native_id": "native-standing",
                    "intake_id": "99204fc9-818d-4c2c-8613-4d02d0caa674", "created_at": 1000}
        pane = {"id": "pane", "state": "running", "native_id": "native-pane",
                "intake_id": "work", "interactive": True, "created_at": 1000}
        self.backend.sessions.return_value = [standing, pane]
        with patch.object(checks, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = ('[{"id": "native-standing", "tag": "task-hub2-standing"},'
                                       ' {"id": "native-pane", "tag": "task-hub2-pane"}]')
            checks.sweep(self.state, self.backend, 100000, sleep=lambda *_: None)
        self.backend.nudge.assert_not_called()
        self.backend.stop.assert_not_called()
        self.backend.start.assert_not_called()
        self.assertEqual(self.state.data.get("sessions"), {})

    def test_sweep_skips_ops_intake_env_session(self):
        item = {"id": "env-owned", "state": "running", "native_id": "native-env",
                "intake_id": "custom-standing", "created_at": 1000}
        self.backend.sessions.return_value = [item]
        with patch.dict(os.environ, {"OPS_INTAKE": "custom-standing"}):
            with patch.object(checks, "run") as run:
                run.return_value.returncode = 0
                run.return_value.stdout = '[{"id": "native-env", "tag": "task-hub2-env"}]'
                checks.sweep(self.state, self.backend, 100000, sleep=lambda *_: None)
        self.backend.nudge.assert_not_called()
        self.backend.start.assert_not_called()

    def test_sweep_purges_stale_standing_record_without_restarting(self):
        self.state.data["sessions"] = {
            "standing": {"nudged": 1, "replacement": "dea3456c", "started": 2}}
        item = {"id": "standing", "state": "stopped", "native_id": "native-standing",
                "intake_id": "99204fc9-818d-4c2c-8613-4d02d0caa674", "created_at": 1000}
        self.backend.sessions.return_value = [item]
        with patch.object(checks, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "[]"
            checks.sweep(self.state, self.backend, 100000, sleep=lambda *_: None)
        self.assertNotIn("standing", self.state.data["sessions"])
        self.backend.start.assert_not_called()
        self.backend.stop.assert_not_called()

    def test_sweep_opens_watchdog_census_with_detail_after_retries(self):
        self.backend.sessions.side_effect = ValueError("command failed (exit 1): 409 native_inventory_changed")
        sleeps = []
        checks.sweep(self.state, self.backend, 100, sleep=sleeps.append)
        self.assertEqual(sleeps, [2, 4])
        self.assertEqual(self.send.call_count, 1)
        key, phase, detail = self.send.call_args.args
        self.assertEqual((key, phase), ("watchdog-census", "OPEN"))
        self.assertIn("409 native_inventory_changed", detail)


if __name__ == "__main__":
    unittest.main()
