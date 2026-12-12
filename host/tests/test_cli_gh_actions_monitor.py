"""Offline tests for scripts/gh_actions_monitor.py (Chunk 6, GAP-14 t4280u).

Fake `gh` replays canned workflow_runs payloads (no network, no quota burn);
mail renders to a sink via GH_ACTIONS_MONITOR_MAILER; real msmtp/sendmail is
never called. State lives under disposable dirs.

Run: scripts/capped-test-run.sh -- scripts/with-temp-home.sh -- \
  python3 -m pytest host/tests/test_cli_gh_actions_monitor.py -q -p no:cacheprovider
"""
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "gh_actions_monitor.py"


def run_payload(repo, workflow_id, name, conclusion, event="push",
                head_branch="main", run_id=101, head_sha="a" * 40):
    return {
        "id": run_id,
        "name": name,
        "workflow_id": workflow_id,
        "head_branch": head_branch,
        "head_sha": head_sha,
        "status": "completed",
        "conclusion": conclusion,
        "event": event,
        "pull_requests": [],
        "html_url": f"https://github.com/{repo}/actions/runs/{run_id}",
    }


FAKE_GH = r'''
import json, os, pathlib, sys
d = pathlib.Path(os.environ["FAKE_GH_DIR"])
mode = os.environ.get("FAKE_GH_MODE", "ok")
with open(d / "gh_argv.jsonl", "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\n")
if mode == "fail":
    sys.stderr.write("gh: network unreachable\n")
    sys.exit(1)
payload = json.loads((d / "payload.json").read_text())
print(json.dumps(payload))
'''

SINK_MAILER = "cat >> \"$MAIL_SINK\"; printf '\\n---MAIL---\\n' >> \"$MAIL_SINK\""


class MonitorTest(unittest.TestCase):
    def setUp(self):
        base = ROOT / ".local" / "tmp"
        base.mkdir(parents=True, exist_ok=True)
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="ghmon-test.", dir=base))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = self.tmp / "state"
        self.sink = self.tmp / "mail.sink"
        self.sink.write_text("")
        self.fake_dir = self.tmp / "faked"
        self.fake_dir.mkdir()
        (self.fake_dir / "gh_argv.jsonl").write_text("")
        gh = self.fake_dir / "gh"
        gh.write_text("#!/usr/bin/env bash\nexec %s %s \"$@\"\n"
                     % (sys.executable, self.fake_dir / "fake_gh.py"))
        gh.chmod(0o755)
        (self.fake_dir / "fake_gh.py").write_text(FAKE_GH)
        (self.fake_dir / "payload.json").write_text(
            json.dumps({"total_count": 0, "workflow_runs": []}))
        # msmtp/sendmail must never be reached: shadow PATH.
        bindir = self.tmp / "bin"
        bindir.mkdir()
        for name in ("msmtp", "sendmail"):
            trap = bindir / name
            trap.write_text('#!/usr/bin/env bash\necho REAL_MTA_CALLED >> "%s/mta.called"\n'
                            % self.tmp)
            trap.chmod(0o755)

    def run_monitor(self, *args, repos=("o/r",), payload_runs=(), gh_mode="ok",
                    extra_env=None):
        (self.fake_dir / "payload.json").write_text(
            json.dumps({"total_count": len(payload_runs),
                        "workflow_runs": list(payload_runs)}))
        env = dict(os.environ)
        env.update(
            PATH="%s:%s" % (self.fake_dir, self.tmp / "bin") + ":" + env["PATH"],
            GH_ACTIONS_MONITOR_GH=str(self.fake_dir / "gh"),
            GH_ACTIONS_MONITOR_STATE_DIR=str(self.state),
            GH_ACTIONS_MONITOR_REPOS=",".join(repos),
            GH_ACTIONS_MONITOR_MAILER='bash -c \'%s\' --' % SINK_MAILER.replace(
                "$MAIL_SINK", str(self.sink)),
            MAIL_SINK=str(self.sink),
            FAKE_GH_DIR=str(self.fake_dir),
            FAKE_GH_MODE=gh_mode,
        )
        # The mailer override is a shell argv: MAIL_SINK flows through env.
        env["GH_ACTIONS_MONITOR_MAILER"] = (
            "bash -c 'cat >> \"%s\"; printf \"\\n---MAIL---\\n\" >> \"%s\"' --"
            % (self.sink, self.sink))
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run([sys.executable, str(SCRIPT), *args],
                              env=env, capture_output=True, text=True, timeout=120)
        return proc

    def mails(self):
        text = self.sink.read_text()
        return [m for m in text.split("---MAIL---\n") if m.strip()]

    def test_green_stays_silent(self):
        run = run_payload("o/r", 7, "ci", "success")
        proc = self.run_monitor(payload_runs=[run])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.mails(), [])

    def test_green_to_red_mails_once_then_holds(self):
        first = self.run_monitor(
            payload_runs=[run_payload("o/r", 7, "ci", "failure", run_id=101)])
        self.assertEqual(first.returncode, 2, first.stderr)
        mails = self.mails()
        self.assertEqual(len(mails), 1)
        self.assertIn("[github-actions] FAIL o/r ci (main)", mails[0])
        self.assertIn("https://github.com/o/r/actions/runs/101", mails[0])
        self.assertIn("From: alerts@dtcdev.click", mails[0])
        self.assertIn("To: dev@dtcdev.click", mails[0])
        self.assertNotIn("[OUTAGE]", mails[0])
        # Consecutive red: held, no new mail, still exit 2.
        second = self.run_monitor(
            payload_runs=[run_payload("o/r", 7, "ci", "failure", run_id=102)])
        self.assertEqual(second.returncode, 2, second.stderr)
        self.assertEqual(len(self.mails()), 1)

    def test_red_to_green_mails_recovered_once(self):
        self.run_monitor(payload_runs=[run_payload("o/r", 7, "ci", "failure")])
        proc = self.run_monitor(
            payload_runs=[run_payload("o/r", 7, "ci", "success", run_id=102)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        mails = self.mails()
        self.assertEqual(len(mails), 2)
        self.assertIn("[RECOVERED] o/r ci (main)", mails[1])
        # Green again: silent.
        proc = self.run_monitor(
            payload_runs=[run_payload("o/r", 7, "ci", "success", run_id=103)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.mails()), 2)

    def test_schedule_and_release_events_covered(self):
        proc = self.run_monitor(payload_runs=[
            run_payload("o/r", 8, "nightly", "timed_out", event="schedule"),
            run_payload("o/r", 9, "deploy", "failure", event="release",
                        head_branch="v1.2.3", run_id=201),
        ])
        self.assertEqual(proc.returncode, 2, proc.stderr)
        subjects = [m.splitlines()[2] for m in self.mails()]
        self.assertTrue(any("nightly" in s for s in subjects), subjects)
        self.assertTrue(any("deploy" in s for s in subjects), subjects)
        argv_log = (self.fake_dir / "gh_argv.jsonl").read_text()
        self.assertIn("branch=main", argv_log)
        self.assertIn("event=release", argv_log)

    def test_pr_branch_runs_ignored(self):
        proc = self.run_monitor(payload_runs=[
            run_payload("o/r", 7, "ci", "failure", event="pull_request",
                        head_branch="feature-x", run_id=301),
            run_payload("o/r", 7, "ci", "failure", head_branch="feature-x",
                        run_id=302),
        ])
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(self.mails(), [])

    def test_cancelled_holds_previous_state(self):
        self.run_monitor(payload_runs=[run_payload("o/r", 7, "ci", "success")])
        proc = self.run_monitor(
            payload_runs=[run_payload("o/r", 7, "ci", "cancelled", run_id=102)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.mails(), [])
        # Cancelled while red keeps the incident open without new mail.
        self.run_monitor(payload_runs=[run_payload("o/r", 7, "ci", "failure",
                                                   run_id=103)])
        before = len(self.mails())
        proc = self.run_monitor(
            payload_runs=[run_payload("o/r", 7, "ci", "cancelled", run_id=104)])
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(len(self.mails()), before)

    def test_stale_poll_gap_and_recovery(self):
        # Seed a last successful poll 31m ago, then fail every fetch.
        self.state.mkdir(parents=True, exist_ok=True)
        old = time.time() - 31 * 60
        (self.state / "state.json").write_text(json.dumps(
            {"version": 1, "last_ok_poll": old, "repos": {}}))
        first = self.run_monitor(gh_mode="fail")
        self.assertEqual(first.returncode, 2, first.stderr)
        mails = self.mails()
        self.assertEqual(len(mails), 1)
        self.assertIn("[monitoring-gap]", mails[0])
        # Immediate retry: 1/hour dedupe holds, still exit 2.
        second = self.run_monitor(gh_mode="fail")
        self.assertEqual(second.returncode, 2, second.stderr)
        self.assertEqual(len(self.mails()), 1)
        # Polling resumes: one RECOVERED, exit 0.
        third = self.run_monitor(
            payload_runs=[run_payload("o/r", 7, "ci", "success")])
        self.assertEqual(third.returncode, 0, third.stderr)
        mails = self.mails()
        self.assertEqual(len(mails), 2)
        self.assertIn("monitor polling again", mails[1])

    def test_drill_never_mails_and_never_mutates_incidents(self):
        self.run_monitor(payload_runs=[run_payload("o/r", 7, "ci", "failure")])
        before_state = (self.state / "state.json").read_text()
        before_mails = len(self.mails())
        proc = self.run_monitor("--drill")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("[DRILL]", proc.stdout)
        self.assertEqual(len(self.mails()), before_mails)
        after = json.loads((self.state / "state.json").read_text())
        before = json.loads(before_state)
        self.assertEqual(after["repos"], before["repos"])
        self.assertIn("drill_at", after)

    def test_test_path_guard_suppresses_real_mta(self):
        guard_state = pathlib.Path(
            tempfile.mkdtemp(prefix="ghmon-guard.", dir="/tmp"))
        self.addCleanup(shutil.rmtree, guard_state, True)
        env = dict(os.environ)
        for key in ("GH_ACTIONS_MONITOR_MAILER",):
            env.pop(key, None)
        env.update(
            PATH="%s:%s" % (self.fake_dir, self.tmp / "bin") + ":" + env["PATH"],
            GH_ACTIONS_MONITOR_GH=str(self.fake_dir / "gh"),
            GH_ACTIONS_MONITOR_STATE_DIR=str(guard_state),
            GH_ACTIONS_MONITOR_REPOS="o/r",
            FAKE_GH_DIR=str(self.fake_dir),
            FAKE_GH_MODE="ok",
        )
        (self.fake_dir / "payload.json").write_text(json.dumps(
            {"total_count": 1,
             "workflow_runs": [run_payload("o/r", 7, "ci", "failure")]}))
        proc = subprocess.run([sys.executable, str(SCRIPT)], env=env,
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("test-path-guard", proc.stdout)
        self.assertFalse((self.tmp / "mta.called").exists())

    def test_covering_all_twelve_prod_repos_by_default(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("ghmon", str(SCRIPT))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(len(module.REPOS), 12)
        for repo in module.REPOS:
            self.assertIn("/", repo)
            self.assertNotIn(" ", repo)


if __name__ == "__main__":
    unittest.main()
