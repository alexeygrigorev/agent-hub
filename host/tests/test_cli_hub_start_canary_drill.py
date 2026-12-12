"""Offline [DRILL] isolation tests for scripts/hub_start_canary.py --drill.

Chunk 6 (N8/t4280u): a drill forces one synthetic result through the alert
path without running any stages. It must emit exactly one ``[DRILL]`` log
line, never invoke the mailer (not even to dev@), never mutate incident
fields (failures/successes/incident_open), and record only a ``drill_at``
marker so a following real episode is not deduped away. The observer decision
is the closed-vocabulary ("observation", "drill") frame with drill+no_mail
flags, validated with the REAL maintained producer validator
scripts/hub_alert_client.checked.

Run: scripts/capped-test-run.sh -- scripts/with-temp-home.sh -- \
  python3 -m pytest host/tests/test_cli_hub_start_canary_drill.py -q -p no:cacheprovider
"""
import contextlib
import io
import json
import os
import pathlib
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scripts import hub_start_canary as canary  # noqa: E402
from scripts import hub_alert_client as alert_client  # noqa: E402


class SimulatedObserver:
    """Clearly simulated managed observer double (never a real broker)."""

    def __init__(self):
        self.events = []
        self.dirty = False

    def emit(self, phase, **fields):
        self.events.append({"phase": phase, **fields})
        return True

    def fail(self):
        self.dirty = True

    def frame(self, event, seq):
        return dict(v=1, invocation_id="0" * 32, parent_id=None, role="canary",
                    phase=event["phase"], seq=seq,
                    decision=event.get("decision"), condition=event.get("condition"),
                    flags=event.get("flags", {}),
                    recipient_class=event["recipient_class"], observer_ok=True)


class DrillTest(unittest.TestCase):
    def setUp(self):
        base = ROOT / ".local" / "tmp"
        base.mkdir(parents=True, exist_ok=True)
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="canary-drill-test.", dir=base))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.mailer = self.tmp / "mailer.sh"
        # Loud trap: any mailer invocation fails the test.
        self.mailer.write_text('#!/usr/bin/env bash\necho MAILER_CALLED >> "%s/called"\nexit 1\n'
                               % self.tmp)
        self.mailer.chmod(0o755)
        env_patch = mock.patch.dict(os.environ, {
            "HUB_CANARY_MAILER": str(self.mailer),
            "HUB_CANARY_STATE_DIR": str(self.tmp / "state"),
            "HUB_CANARY_DRILL": "",
        })
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def state(self, mode="shell"):
        path = pathlib.Path(os.environ["HUB_CANARY_STATE_DIR"]) / f"state-{mode}.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def seed_state(self, **fields):
        state_dir = pathlib.Path(os.environ["HUB_CANARY_STATE_DIR"])
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        base = {"failures": 0, "successes": 0, "incident_open": False,
                "incident_id": "-"}
        base.update(fields)
        (state_dir / "state-shell.json").write_text(json.dumps(base))

    def run_drill(self, argv):
        obs = SimulatedObserver()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = canary.main(list(argv), _managed_observer=obs)
        return code, out.getvalue(), obs

    def assert_valid_drill_contract(self, obs):
        self.assertEqual([e["phase"] for e in obs.events],
                         ["begin", "decision", "terminal"])
        (decision,) = [e for e in obs.events if e["phase"] == "decision"]
        self.assertEqual((decision["decision"], decision["condition"]),
                         ("observation", "drill"))
        self.assertEqual(decision["flags"], {"drill": True, "no_mail": True})
        self.assertEqual(decision["recipient_class"], "none")
        for seq, event in enumerate(obs.events):
            frame = obs.frame(event, seq)
            if event["phase"] != "decision":
                frame["decision"] = None
                frame["condition"] = None
            alert_client.checked(frame)
        self.assertFalse(obs.dirty)

    def test_drill_fail_logs_once_never_mails_never_mutates(self):
        code, out, obs = self.run_drill(["--drill", "fail"])
        self.assertEqual(code, 0)
        drill_lines = [line for line in out.splitlines() if line.startswith("[DRILL]")]
        self.assertEqual(len(drill_lines), 1)
        self.assertIn("mail=none", drill_lines[0])
        self.assertIn("drill_forced_fail", drill_lines[0])
        self.assertFalse((self.tmp / "called").exists())
        state = self.state()
        self.assertIn("drill_at", state)
        self.assertEqual(state.get("failures", 0), 0)
        self.assertFalse(state.get("incident_open", False))
        self.assert_valid_drill_contract(obs)

    def test_drill_env_alias_matches_flag(self):
        with mock.patch.dict(os.environ, {"HUB_CANARY_DRILL": "1"}):
            code, out, obs = self.run_drill([])
        self.assertEqual(code, 0)
        self.assertEqual(len([line for line in out.splitlines()
                              if line.startswith("[DRILL]")]), 1)
        self.assertFalse((self.tmp / "called").exists())
        self.assertIn("drill_at", self.state())
        self.assert_valid_drill_contract(obs)

    def test_drill_pass_never_recovers_open_incident(self):
        self.seed_state(failures=2, incident_open=True, incident_id="inc-1")
        code, out, obs = self.run_drill(["--drill", "pass"])
        self.assertEqual(code, 0)
        self.assertIn("drill_forced_pass", out)
        self.assertFalse((self.tmp / "called").exists())
        state = self.state()
        self.assertTrue(state["incident_open"])
        self.assertEqual(state["incident_id"], "inc-1")
        self.assertEqual(state["failures"], 2)
        self.assert_valid_drill_contract(obs)

    def test_drill_after_incident_does_not_dedupe_real_episode(self):
        # failures sit one below threshold; the drill must not bump them, so
        # the next real failure still opens (and mails) normally.
        self.seed_state(failures=canary.FAIL_THRESHOLD - 1)
        self.run_drill(["--drill", "fail"])
        self.assertEqual(self.state()["failures"], canary.FAIL_THRESHOLD - 1)
        sink = self.tmp / "mail.sink"
        sink_mailer = self.tmp / "sink-mailer.sh"
        sink_mailer.write_text('#!/usr/bin/env bash\ncat >> "%s"\n' % sink)
        sink_mailer.chmod(0o755)
        obs = SimulatedObserver()
        with mock.patch.dict(os.environ, {"HUB_CANARY_MAILER": str(sink_mailer)}):
            with contextlib.redirect_stdout(io.StringIO()):
                with mock.patch.object(canary.Canary, "execute", return_value={
                        "ok": False, "mode": "shell", "stage": "start_cli",
                        "reason": "boom", "timestamp": "2026-12-12T00:00:00Z",
                        "run_id": "run-000001", "cleanup": "clean"}):
                    code = canary.main(["--mode", "shell"], _managed_observer=obs)
        self.assertEqual(code, 1)
        decisions = [e["decision"] for e in obs.events if e["phase"] == "decision"]
        self.assertEqual(decisions, ["alert"])
        self.assertTrue(self.state()["incident_open"])
        self.assertIn("[CRITICAL]", sink.read_text())

    def test_drill_rejects_other_run_options(self):
        for argv in (["--drill", "fail", "--deploy-gate"],
                     ["--drill", "pass", "--print-helper-sha256"]):
            with self.assertRaises(SystemExit) as raised:
                canary.main(list(argv), _managed_observer=SimulatedObserver())
            self.assertEqual(raised.exception.code, 2)

    def test_drill_modes_keep_separate_markers(self):
        self.run_drill(["--drill", "fail", "--mode", "full"])
        shell_state = self.state(mode="shell")
        full_state = self.state(mode="full")
        self.assertNotIn("drill_at", shell_state)
        self.assertIn("drill_at", full_state)


if __name__ == "__main__":
    unittest.main()
