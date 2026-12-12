import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from agent_hub_host import oncall_alerts, private_fs


class OncallAlertsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.journal = self.root / "journal"
        self.journal.mkdir(mode=0o700)
        self.token = "poll-token-" + "x" * 40
        private_fs.atomic_write(
            self.journal / oncall_alerts.CONFIG_NAME,
            json.dumps({"poll_token": self.token}).encode(),
            oncall_alerts.CONFIG_LIMIT,
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_poll_saves_to_both_helpers_before_ack(self):
        delivery_id = "12345678-1234-1234-1234-123456789abc"
        calls = []

        def request(method, path, payload, token):
            calls.append((method, path, payload, token))
            if method == "GET":
                return {"offers": [{
                    "delivery_id": delivery_id,
                    "lease_token": "lease-token-" + "y" * 40,
                    "payload": {
                        "from": "alerts@example.invalid",
                        "to": "dev@dtcdev.click",
                        "subject": "[TEST] alert",
                        "text": "A test alert",
                    },
                }]}
            return {"saved": True}

        helpers = []

        def helper_runner(role, helper, body):
            helpers.append((role, helper, body))
            return True

        result = oncall_alerts.poll_once(
            str(self.journal), request=request, helper_runner=helper_runner,
        )
        self.assertEqual(result, {"disabled": False, "offers": 1, "saved": 1, "errors": 0})
        self.assertEqual([(role, helper) for role, helper, _ in helpers], [
            ("oncall", "oncall-send"), ("orchestrator", "orch-send"),
        ])
        self.assertTrue(all(f"[hub-oncall-alert:{delivery_id}]" in body for _, _, body in helpers))
        self.assertEqual([method for method, *_ in calls], ["GET", "POST", "POST"])
        self.assertTrue(calls[1][1].endswith("/ack"))
        self.assertEqual(calls[1][3], self.token)
        self.assertEqual(calls[2][1], "/api/oncall-alerts/health")
        self.assertEqual(calls[2][3], self.token)

    def test_helper_exit_two_means_saved_inbox_even_when_session_is_down(self):
        home = self.root / "home"
        helper_dir = home / "bin"
        helper_dir.mkdir(parents=True)
        inbox = home / "tmp/agent-reports/oncall/inbox"
        body = "Dapier alert\n[hub-oncall-alert:12345678-1234-1234-1234-123456789abc]\nmessage\n"
        helper = helper_dir / "oncall-send"
        helper.write_text(
            "#!/usr/bin/env python3\n"
            "from pathlib import Path\n"
            "import os, sys\n"
            "assert os.environ['OPS_INBOX_QUEUE_ONLY'] == '1'\n"
            "body = sys.stdin.read()\n"
            "inbox = Path.home() / 'tmp/agent-reports/oncall/inbox'\n"
            "inbox.mkdir(parents=True, exist_ok=True)\n"
            "path = inbox / 'saved.md'\n"
            "path.write_text(body)\n"
            "print(f'INBOX=saved {path}')\n"
            "print('DELIVERY=not-delivered (no running oncall-engineer session)')\n"
            "raise SystemExit(2)\n",
            encoding="utf-8",
        )
        helper.chmod(0o700)
        with patch.object(Path, "home", return_value=home), patch.dict(os.environ, {"HOME": str(home)}):
            self.assertTrue(oncall_alerts._run_helper("oncall", "oncall-send", body))
            saved = inbox / "saved.md"
            self.assertTrue(saved.is_file())
            self.assertIn("[hub-oncall-alert:12345678-1234-1234-1234-123456789abc]", saved.read_text())

            def should_not_run(*_args, **_kwargs):
                self.fail("saved delivery should be deduplicated on retry")

            with patch.object(oncall_alerts.subprocess, "run", side_effect=should_not_run):
                self.assertTrue(oncall_alerts._run_helper("oncall", "oncall-send", body))

    def test_excluded_delivery_is_acknowledged_without_rendering_or_saving(self):
        message_id = "<excluded@canary.invalid>"
        delivery_id = "12345678-1234-1234-1234-123456789abc"
        lease_token = "lease-token-" + "y" * 40
        with patch.object(oncall_alerts, "_render_alert") as render:
            request = Mock(side_effect=[{"offers": [{
                "delivery_id": delivery_id,
                "lease_token": lease_token,
                "payload": {"message_id": f" {message_id} "},
            }]}, {"saved": True}, {"ok": True}])
            helper = Mock()
            result = oncall_alerts.poll_once(
                str(self.journal), request=request, helper_runner=helper,
                exclude_delivery_keys=frozenset({hashlib.sha256(message_id.encode()).hexdigest()}),
            )
        self.assertEqual(result, {"disabled": False, "offers": 1, "saved": 0, "errors": 0})
        render.assert_not_called()
        helper.assert_not_called()
        self.assertEqual(request.call_args_list[1].args, (
            "POST", f"/api/oncall-alerts/{delivery_id}/ack", {"lease_token": lease_token}, self.token,
        ))
        self.assertEqual(request.call_args_list[2].args[:2], ("POST", "/api/oncall-alerts/health"))

    def test_full_backlog_fits_service_timeout_at_helper_and_http_budgets(self):
        offers = [
            {"delivery_id": f"12345678-1234-1234-1234-{i:012x}", "lease_token": "x" * 32,
             "payload": {"subject": f"Distinct alert {i}"}}
            for i in range(10)
        ]
        elapsed = 0
        acked = []

        def request(method, path, payload, token):
            nonlocal elapsed
            elapsed += oncall_alerts.REQUEST_TIMEOUT_S
            if method == "GET":
                return {"offers": offers}
            if path.endswith("/ack"):
                acked.append(path.split("/")[-2])
            return {"saved": True}

        def helper_runner(role, helper, body):
            nonlocal elapsed
            elapsed += oncall_alerts.HELPER_TIMEOUT_S
            return True

        with patch.object(oncall_alerts.time, "monotonic", side_effect=lambda: elapsed):
            result = oncall_alerts.poll_once(str(self.journal), request=request, helper_runner=helper_runner,
                                             host_health_collector=dict)
        self.assertEqual(result, {"disabled": False, "offers": 10, "saved": 10, "errors": 0})
        self.assertEqual(acked, [offer["delivery_id"] for offer in offers])
        unit = Path(__file__).resolve().parents[2] / "deploy/agent-hub-oncall-poller.service"
        timeout = int(next(line for line in unit.read_text().splitlines()
                           if line.startswith("TimeoutStartSec=")).split("=")[1].removesuffix("s"))
        self.assertLess(elapsed, timeout)

    def test_expensive_work_is_retried_after_delivering_distinct_alerts(self):
        work = self._principal_offer()
        alert = {"delivery_id": "56785678-1234-1234-1234-123456789abc", "lease_token": "x" * 32,
                 "payload": {"subject": "Infrastructure alert"}}
        request = Mock(side_effect=[{"offers": [work, alert]}, {"saved": True}, {"retry": True}, {"ok": True}])
        starter = Mock()
        with patch.object(oncall_alerts.time, "monotonic", side_effect=[0, 10, 40]):
            result = oncall_alerts.poll_once(str(self.journal), request=request, helper_runner=Mock(return_value=True),
                                             dev_work_starter=starter, host_health_collector=dict)
        self.assertEqual((result["saved"], result["errors"]), (1, 1))
        starter.assert_not_called()
        self.assertTrue(request.call_args_list[1].args[1].endswith(f"{alert['delivery_id']}/ack"))
        self.assertTrue(request.call_args_list[2].args[1].endswith(f"{work['delivery_id']}/nack"))

    def _principal_offer(self, drill=False):
        return {
            "delivery_id": "12345678-1234-1234-1234-123456789abc",
            "lease_token": "lease-token-" + "y" * 40,
            "payload": {
                "from": "Alexey <alexey@datatalks.club>", "to": "dev@dtcdev.click",
                "subject": "[drill] canary" if drill else "Please look at X",
                "message_id": "<principal-1@example.invalid>", "text": "Body of the request",
                "dev_work": {"handler": "hetzner_session", "reason": "principal_mail", "drill": drill},
            },
        }

    def test_principal_mail_starts_one_work_session_before_inbox_save_and_ack(self):
        offer = self._principal_offer()
        order = []
        request = Mock(side_effect=lambda method, path, payload, token: (
            order.append(path) or ({"offers": [offer]} if method == "GET" else {"saved": True})))
        starter = Mock(side_effect=lambda *a, **k: order.append("start") or {
            "handler": "hub_session", "session_id": "s"})
        helper = Mock(side_effect=lambda *a: order.append("helper") or True)
        result = oncall_alerts.poll_once(str(self.journal), request=request, helper_runner=helper,
                                         dev_work_starter=starter)
        self.assertEqual(result["saved"], 1)
        self.assertEqual(result["errors"], 0)
        starter.assert_called_once()
        self.assertEqual(order, ["/api/oncall-alerts/offers", "start", "helper", "helper",
                                 f"/api/oncall-alerts/{offer['delivery_id']}/ack",
                                 "/api/oncall-alerts/health"])

    def test_principal_mail_without_a_started_session_is_nacked_for_retry(self):
        offer = self._principal_offer()
        request = Mock(side_effect=lambda method, path, payload, token: (
            {"offers": [offer]} if method == "GET" else {"retry": True}))
        helper = Mock(return_value=True)
        result = oncall_alerts.poll_once(str(self.journal), request=request, helper_runner=helper,
                                         dev_work_starter=Mock(return_value=None))
        self.assertEqual(result, {"disabled": False, "offers": 1, "saved": 0, "errors": 1})
        helper.assert_not_called()
        self.assertEqual(request.call_args_list[1].args, (
            "POST", f"/api/oncall-alerts/{offer['delivery_id']}/nack",
            {"lease_token": offer["lease_token"]}, self.token,
        ))
        self.assertEqual(request.call_args_list[2].args[:2], ("POST", "/api/oncall-alerts/health"))

    def test_routine_mail_never_starts_a_work_session(self):
        offer = self._principal_offer()
        del offer["payload"]["dev_work"]
        request = Mock(side_effect=lambda method, path, payload, token: (
            {"offers": [offer]} if method == "GET" else {"saved": True}))
        starter = Mock()
        oncall_alerts.poll_once(str(self.journal), request=request, helper_runner=Mock(return_value=True),
                                dev_work_starter=starter)
        starter.assert_not_called()

    def _completed(self, argv, code=0, stdout=""):
        import subprocess
        return subprocess.CompletedProcess(argv, code, stdout, "")

    def test_start_dev_work_uses_hub_once_and_queues_a_developer_notice(self):
        offer = self._principal_offer(drill=True)
        session = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        calls = []

        def runner(argv, timeout):
            calls.append(argv)
            if argv[:3] == ["hub", "sessions", "start"]:
                brief = Path(argv[argv.index("--brief-file") + 1]).read_text()
                self.assertIn("DRILL", brief)
                self.assertIn("Do NOT perform any task actions", brief)
                self.assertIn("Body of the request", brief)
                return self._completed(argv, 0, json.dumps({"session_id": session}))
            return self._completed(argv)

        work = offer["payload"]["dev_work"]
        record = oncall_alerts.start_dev_work(str(self.journal), offer["payload"], work,
                                              offer["delivery_id"], runner=runner)
        self.assertEqual(record["handler"], "hub_session")
        self.assertEqual(record["session_id"], session)
        self.assertTrue(record["drill"])
        self.assertIn("--machine", calls[0])
        self.assertEqual(calls[0][calls[0].index("--machine") + 1], "hetzner-aplexer")
        notice = calls[1]
        self.assertEqual(notice[:5], ["hub", "msg", "send", "--to", "agent:dev"])
        self.assertIn(session, notice[-1])
        self.assertIn("[DRILL]", notice[-1])
        # A replayed lease recalls the journaled handler instead of starting another doer.
        again = oncall_alerts.start_dev_work(str(self.journal), offer["payload"], work,
                                             offer["delivery_id"], runner=Mock(side_effect=AssertionError))
        self.assertEqual(again["session_id"], session)

    def test_start_dev_work_falls_back_to_aplexer_only_when_hub_did_not_accept(self):
        offer = self._principal_offer()
        calls = []

        def runner(argv, timeout):
            calls.append(argv[:3])
            if argv[:3] == ["hub", "sessions", "start"]:
                return self._completed(argv, 1, "")
            return self._completed(argv, 0, "{}")

        with patch.object(oncall_alerts.Path, "home", return_value=self.root):
            record = oncall_alerts.start_dev_work(str(self.journal), offer["payload"],
                                                  offer["payload"]["dev_work"], offer["delivery_id"], runner=runner)
        self.assertEqual(record["handler"], "aplexer")
        self.assertEqual(calls, [["hub", "sessions", "start"], ["aplexer", "start", "--json"],
                                 ["hub", "msg", "send"]])

    def test_start_dev_work_returns_none_when_no_path_started(self):
        offer = self._principal_offer()
        runner = Mock(side_effect=lambda argv, timeout: self._completed(argv, 1, ""))
        with patch.object(oncall_alerts.Path, "home", return_value=self.root):
            self.assertIsNone(oncall_alerts.start_dev_work(
                str(self.journal), offer["payload"], offer["payload"]["dev_work"], offer["delivery_id"],
                runner=runner))
        self.assertFalse(list((self.journal / oncall_alerts.DEV_WORK_DIR).glob("*.json")))

    def test_failed_inbox_save_nacks_but_still_attempts_orchestrator_helper(self):
        calls = []

        def request(method, path, payload, token):
            calls.append((method, path))
            if method == "GET":
                return {"offers": [{
                    "delivery_id": "12345678-1234-1234-1234-123456789abc",
                    "lease_token": "lease-token-" + "z" * 40,
                    "payload": {"subject": "failed helper test", "text": "body"},
                }]}
            return {"retry": True}

        attempted = []

        def helper_runner(role, helper, _body):
            attempted.append((role, helper))
            return role == "orchestrator"

        result = oncall_alerts.poll_once(
            str(self.journal), request=request, helper_runner=helper_runner,
        )
        self.assertEqual(result["saved"], 0)
        self.assertEqual(result["errors"], 1)
        self.assertEqual(attempted, [("oncall", "oncall-send"), ("orchestrator", "orch-send")])
        self.assertEqual(calls[1][1], "/api/oncall-alerts/12345678-1234-1234-1234-123456789abc/nack")
        self.assertEqual(calls[2][1], "/api/oncall-alerts/health")

    def test_collect_host_health_empty_inbox_ignores_processed_and_dotfiles(self):
        home = self.root / "home-empty"
        inbox = home / "tmp/agent-reports/oncall/inbox"
        processed = inbox / "processed"
        processed.mkdir(parents=True)
        (processed / "old.md").write_text("old mail content", encoding="utf-8")
        (inbox / ".hidden.tmp").write_text("temp", encoding="utf-8")
        (inbox / ".hidden.md").write_text("temp md", encoding="utf-8")
        (inbox / "subdir.md").mkdir()
        health = oncall_alerts.collect_host_health(home=home, now=1_700_000_000.0)
        self.assertEqual(health, {
            "inbox_unprocessed_count": 0,
            "oldest_unprocessed_age_sec": 0,
            "watchdog_consecutive_failures": 0,
        })

    def test_collect_host_health_aged_items_and_failure_counter(self):
        home = self.root / "home-aged"
        inbox = home / "tmp/agent-reports/oncall/inbox"
        state = home / "tmp/agent-reports/oncall/state"
        inbox.mkdir(parents=True)
        state.mkdir(parents=True)
        older = inbox / "20261208-alert-1.md"
        newer = inbox / "20261208-alert-2.md"
        older.write_text("SECRET MAIL BODY 1", encoding="utf-8")
        newer.write_text("SECRET MAIL BODY 2", encoding="utf-8")
        now = 1_700_005_000.0
        os.utime(older, (now - 2400, now - 2400))
        os.utime(newer, (now - 60, now - 60))
        (state / "restart_failures").write_text("4\n", encoding="utf-8")

        health = oncall_alerts.collect_host_health(home=home, now=now)
        self.assertEqual(health, {
            "inbox_unprocessed_count": 2,
            "oldest_unprocessed_age_sec": 2400,
            "watchdog_consecutive_failures": 4,
        })

        (state / "restart_failures").write_text("not-a-number", encoding="utf-8")
        health_bad = oncall_alerts.collect_host_health(home=home, now=now)
        self.assertEqual(health_bad["watchdog_consecutive_failures"], 0)

    def test_poll_once_reports_host_health_counts_only_even_when_offers_empty(self):
        calls = []

        def request(method, path, payload, token):
            calls.append((method, path, payload, token))
            if method == "GET":
                return {"offers": []}
            return {"ok": True}

        result = oncall_alerts.poll_once(
            str(self.journal),
            request=request,
            host_health_collector=lambda: {
                "inbox_unprocessed_count": 3,
                "oldest_unprocessed_age_sec": 1950,
                "watchdog_consecutive_failures": 2,
            },
        )
        self.assertEqual(result, {"disabled": False, "offers": 0, "saved": 0, "errors": 0})
        self.assertEqual(calls, [
            ("GET", "/api/oncall-alerts/offers", None, self.token),
            ("POST", "/api/oncall-alerts/health", {
                "inbox_unprocessed_count": 3,
                "oldest_unprocessed_age_sec": 1950,
                "watchdog_consecutive_failures": 2,
            }, self.token),
        ])


if __name__ == "__main__":
    unittest.main()
