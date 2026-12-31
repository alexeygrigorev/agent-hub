import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[2] / "ops/stuck-session-sweep.py"
SPEC = importlib.util.spec_from_file_location("stuck_session_sweep", SOURCE)
sweep = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = sweep
SPEC.loader.exec_module(sweep)

NOW = 1_798_718_400_000
ROW = {"id": "30f31215-25b5-485c-a6e1-add50b4bfeee", "tag": "worker", "phase": "running",
       "engine": "codex", "last_activity_ms": NOW, "reported_state": "working"}
HOST = sweep.Host("hetzner")


class StuckSessionSweepTest(unittest.TestCase):
    def test_account_menu_takes_precedence_over_recent_activity(self):
        screen = (
            "Which account should I choose?\n"
            "❯ 1. Work\n"
            "  2. Personal\n"
            "enter to confirm · esc to cancel"
        )
        result = sweep.classify(ROW, screen, NOW, {})
        self.assertEqual(result.status, "waiting")
        self.assertEqual(result.prompt, "\n".join(screen.splitlines()[:3]))

    def test_historical_approval_prose_and_url_are_not_prompts(self):
        for screen in ["The application still requires approval.",
                       "See the https://example.test/approve?id=1 report."]:
            self.assertEqual(sweep.classify(ROW, screen, NOW, {}).status, "working")

    def test_wrapped_browser_approval_includes_the_ask(self):
        screen = "Consent is pending. Approve\n  browser access (https://example.test/approve?id=1)"
        self.assertEqual(sweep.classify(ROW, screen, NOW, {}).prompt, screen)

    def test_password_evidence_redacts_values(self):
        result = sweep.classify(ROW, "Password: example-value", NOW, {})
        self.assertEqual(result.status, "waiting")
        self.assertEqual(result.prompt, "Password: [redacted]")

    def test_question_in_active_output_does_not_override_progress(self):
        screen = "What did the deployment return?\n• Working (esc to interrupt)"
        self.assertEqual(sweep.classify(ROW, screen, NOW, {}).status, "working")

    def test_question_wrap_preserves_visible_lines(self):
        screen = "Which build should I use for the final\n  desktop verification?"
        result = sweep.classify(ROW, screen, NOW, {})
        self.assertEqual(result.prompt, screen)

    def test_completed_turn_and_unfinished_turn_are_distinct(self):
        row = dict(ROW, reported_state="idle", last_activity_ms=NOW - sweep.STALL_MS - 1)
        footer = "\nWorked for 3m • 10:01\n› Ask Codex to do anything"
        self.assertEqual(sweep.classify(row, "All tests passed." + footer, NOW, {}).status,
                         "finished/idle")
        self.assertEqual(sweep.classify(row, "Deployment still open." + footer, NOW, {}).status,
                         "stalled")

    def test_next_cycle_alerts_after_nudge_even_with_activity_from_input(self):
        stale = dict(ROW, last_activity_ms=NOW - sweep.STALL_MS - 1)
        screen = "Building image"
        first = sweep.classify(stale, screen, NOW, {})
        record = {}
        with patch.object(sweep, "nudge", return_value="submitted") as nudge, \
                patch.object(sweep, "mail", return_value=True) as mail:
            sweep.incident(HOST, stale, first, screen, record, NOW, False)
            nudge.assert_called_once()
            mail.assert_not_called()
            next_time = NOW + sweep.INTERVAL_MS
            after = sweep.classify(ROW, screen, next_time, record)
            sweep.incident(HOST, ROW, after, screen, record, next_time, False)
            sweep.incident(HOST, ROW, after, screen, record, next_time, False)
            self.assertEqual(record["stage"], "stalled-alerted")
            mail.assert_called_once()
            self.assertIn("> Building image", mail.call_args.args[1])

    def test_batched_stall_alerts_advance_only_on_success(self):
        records = [{"stage": "nudged"} for _ in range(5)]
        alerts = [(f"session {i}", f"screen {i}\n", record, str(i))
                  for i, record in enumerate(records)]
        with patch.object(sweep, "mail", side_effect=[True, False]) as mail, \
                patch.object(sweep, "save") as save:
            self.assertFalse(sweep.deliver_stalled(alerts, False, None, {}))
            self.assertEqual(mail.call_count, 2)
            self.assertIn("screen 3", mail.call_args_list[0].args[1])
            save.assert_called_once()
        self.assertEqual([r["stage"] for r in records], ["stalled-alerted"] * 4 + ["nudged"])

    def test_wait_alert_retries_failed_delivery_then_deduplicates(self):
        screen = "Which account should I choose?"
        result = sweep.classify(ROW, screen, NOW, {})
        record = {}
        with patch.object(sweep, "mail", side_effect=[False, True]) as mail, \
                patch.object(sweep, "nudge") as nudge:
            with self.assertRaises(RuntimeError):
                sweep.incident(HOST, ROW, result, screen, record, NOW, False)
            self.assertEqual(record, {})
            for _ in range(2):
                sweep.incident(HOST, ROW, result, screen, record, NOW, False)
            self.assertEqual(mail.call_count, 2)
            self.assertIn("> Which account should I choose?", mail.call_args.args[1])
            nudge.assert_not_called()

    def test_inbox_only_for_shell(self):
        row = dict(ROW, engine="shell", workspace="/somewhere")
        with patch.object(sweep, "capture", return_value="service booted"), \
                patch.object(sweep, "command") as command, patch.object(sweep, "output") as output:
            self.assertEqual(sweep.nudge(HOST, row, "service booted", "status demand"), "inbox")
            command.assert_not_called()
            self.assertIn("message", output.call_args.args)

    def test_changed_screen_prevents_nudge(self):
        with patch.object(sweep, "capture", return_value="Passkey required"), \
                patch.object(sweep, "command") as command, patch.object(sweep, "output") as output:
            self.assertEqual(sweep.nudge(HOST, ROW, "old screen", "status demand"),
                             "screen changed before nudge")
            command.assert_not_called()
            output.assert_not_called()

    def test_registered_running_without_native_worker(self):
        row = dict(ROW, worker_alive=False)
        self.assertEqual(sweep.classify(row, "", NOW, {}).status, "unavailable")


if __name__ == "__main__":
    unittest.main()
