"""Offline tests for scripts/gh_actions_monitor.py (Chunk 6, GAP-14 t4280u).

Fake `gh` replays canned workflow_runs payloads (no network, no quota burn);
mail renders to a sink via GH_ACTIONS_MONITOR_MAILER; real msmtp/sendmail is
never called. State lives under disposable dirs.

Run: scripts/capped-test-run.sh -- scripts/with-temp-home.sh -- \
  python3 -m pytest host/tests/test_cli_gh_actions_monitor.py -q -p no:cacheprovider
"""
import datetime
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
                head_branch="main", run_id=101, head_sha="a" * 40,
                created_at=None, updated_at=None, run_started_at=None):
    payload = {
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
    if created_at is not None:
        payload["created_at"] = created_at
    if updated_at is not None:
        payload["updated_at"] = updated_at
    if run_started_at is not None:
        payload["run_started_at"] = run_started_at
    return payload


def workflow_payload(workflow_id, name, state="active", path=None):
    return {
        "id": workflow_id,
        "name": name,
        "path": path or f".github/workflows/{name}.yml",
        "state": state,
    }


FAKE_GH = r'''
import datetime
import json, os, pathlib, sys, urllib.parse
d = pathlib.Path(os.environ["FAKE_GH_DIR"])
mode = os.environ.get("FAKE_GH_MODE", "ok")
with open(d / "gh_argv.jsonl", "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\n")
if mode == "fail":
    sys.stderr.write("gh: network unreachable\n")
    sys.exit(1)
path = sys.argv[2] if len(sys.argv) > 2 else ""
if "/actions/workflows" in path:
    if mode == "workflows_fail":
        sys.stderr.write("gh: workflows endpoint error\n")
        sys.exit(1)
    if mode == "workflows_bad_shape":
        print(json.dumps({"unexpected": True}))
        sys.exit(0)
    parsed = urllib.parse.urlsplit(path)
    qs = urllib.parse.parse_qs(parsed.query)
    page = qs.get("page", ["1"])[0]
    page_file = d / f"workflows_page_{page}.json"
    if page != "1" and page_file.exists():
        print(page_file.read_text())
    else:
        print((d / "workflows.json").read_text())
    sys.exit(0)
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
        (self.fake_dir / "workflows.json").write_text(
            json.dumps({"total_count": 0, "workflows": []}))
        # msmtp/sendmail must never be reached: shadow PATH.
        bindir = self.tmp / "bin"
        bindir.mkdir()
        for name in ("msmtp", "sendmail"):
            trap = bindir / name
            trap.write_text('#!/usr/bin/env bash\necho REAL_MTA_CALLED >> "%s/mta.called"\n'
                            % self.tmp)
            trap.chmod(0o755)

    def run_monitor(self, *args, repos=("o/r",), payload_runs=(),
                    payload_workflows=None, gh_mode="ok", extra_env=None):
        (self.fake_dir / "payload.json").write_text(
            json.dumps({"total_count": len(payload_runs),
                        "workflow_runs": list(payload_runs)}))
        if payload_workflows is None:
            seen_workflows = {}
            for run in payload_runs:
                wid = run.get("workflow_id")
                if wid is not None and wid not in seen_workflows:
                    seen_workflows[wid] = workflow_payload(
                        wid, str(run.get("name") or wid), state="active"
                    )
            workflows_list = list(seen_workflows.values())
        else:
            workflows_list = list(payload_workflows)
        (self.fake_dir / "workflows.json").write_text(
            json.dumps({"total_count": len(workflows_list),
                        "workflows": workflows_list}))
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
        (self.fake_dir / "workflows.json").write_text(json.dumps(
            {"total_count": 1,
             "workflows": [workflow_payload(7, "ci", state="active")]}))
        proc = subprocess.run([sys.executable, str(SCRIPT)], env=env,
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("test-path-guard", proc.stdout)
        self.assertFalse((self.tmp / "mta.called").exists())

    def test_deleted_workflow_omitted_from_workflows_list_is_ignored(self):
        # Reproduces DataTalksClub/course-management-platform incident:
        # deleted workflow 83285591 ("Manual Production Deployment") still has
        # historical failed run 42350443035 in actions/runs, while active
        # workflow 392362676 ("Deploy CMP Coolify (Contabo)") is green.
        repo = "DataTalksClub/course-management-platform"
        proc = self.run_monitor(
            repos=(repo,),
            payload_runs=[
                run_payload(repo, 392362676, "Deploy CMP Coolify (Contabo)",
                            "success", run_id=42900000001),
                run_payload(repo, 83285591, "Manual Production Deployment",
                            "failure", event="workflow_dispatch",
                            run_id=42350443035),
            ],
            payload_workflows=[
                workflow_payload(392362676, "Deploy CMP Coolify (Contabo)",
                                 state="active",
                                 path=".github/workflows/deploy-coolify.yml"),
            ],
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(self.mails(), [])
        saved = json.loads((self.state / "state.json").read_text())
        self.assertNotIn("83285591", saved["repos"].get(repo, {}))

    def test_disabled_and_deleted_workflow_states_are_excluded(self):
        proc = self.run_monitor(
            payload_runs=[
                run_payload("o/r", 10, "deleted-wf", "failure", run_id=501),
                run_payload("o/r", 11, "disabled-manual", "failure", run_id=502),
                run_payload("o/r", 12, "disabled-idle", "timed_out", run_id=503),
                run_payload("o/r", 13, "disabled-fork", "failure", run_id=504),
                run_payload("o/r", 14, "active-ci", "success", run_id=505),
            ],
            payload_workflows=[
                workflow_payload(10, "deleted-wf", state="deleted"),
                workflow_payload(11, "disabled-manual", state="disabled_manually"),
                workflow_payload(12, "disabled-idle", state="disabled_inactivity"),
                workflow_payload(13, "disabled-fork", state="disabled_fork"),
                workflow_payload(14, "active-ci", state="active"),
            ],
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(self.mails(), [])

    def test_previously_red_deleted_workflow_clears_state_without_false_mail(self):
        repo = "DataTalksClub/course-management-platform"
        self.state.mkdir(parents=True, exist_ok=True)
        stale_reminder = time.time() - 48 * 3600  # >24h ago: would remind if evaluated
        (self.state / "state.json").write_text(json.dumps({
            "version": 1,
            "last_ok_poll": time.time() - 300,
            "repos": {
                repo: {
                    "83285591": {
                        "status": "red",
                        "conclusion": "failure",
                        "run_id": 42350443035,
                        "red_since": "2026-12-20T18:07:11Z",
                        "incident_id": f"{repo}/83285591/42350443035",
                        "last_reminder": stale_reminder,
                    }
                }
            },
        }))
        proc = self.run_monitor(
            repos=(repo,),
            payload_runs=[
                run_payload(repo, 392362676, "Deploy CMP Coolify (Contabo)",
                            "success", run_id=42900000001),
                run_payload(repo, 83285591, "Manual Production Deployment",
                            "failure", event="workflow_dispatch",
                            run_id=42350443035),
            ],
            payload_workflows=[
                workflow_payload(392362676, "Deploy CMP Coolify (Contabo)",
                                 state="active"),
            ],
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        # Neither a 24h FAIL reminder nor a false RECOVERED mail may be sent.
        self.assertEqual(self.mails(), [])
        saved = json.loads((self.state / "state.json").read_text())
        self.assertNotIn("83285591", saved["repos"][repo])

    def test_workflows_pagination_evaluates_active_workflow_on_second_page(self):
        page1 = [workflow_payload(1000 + i, f"wf-{i}", state="active")
                 for i in range(100)]
        page2 = [workflow_payload(2001, "page2-deploy", state="active")]
        (self.fake_dir / "workflows_page_2.json").write_text(
            json.dumps({"total_count": 101, "workflows": page2}))
        # Seed page 1 directly with total_count=101 so monitor fetches page=2.
        (self.fake_dir / "payload.json").write_text(json.dumps({
            "total_count": 1,
            "workflow_runs": [run_payload("o/r", 2001, "page2-deploy", "failure",
                                          run_id=901)],
        }))
        (self.fake_dir / "workflows.json").write_text(
            json.dumps({"total_count": 101, "workflows": page1}))
        env = dict(os.environ)
        env.update(
            PATH="%s:%s" % (self.fake_dir, self.tmp / "bin") + ":" + env["PATH"],
            GH_ACTIONS_MONITOR_GH=str(self.fake_dir / "gh"),
            GH_ACTIONS_MONITOR_STATE_DIR=str(self.state),
            GH_ACTIONS_MONITOR_REPOS="o/r",
            GH_ACTIONS_MONITOR_MAILER=(
                "bash -c 'cat >> \"%s\"; printf \"\\n---MAIL---\\n\" >> \"%s\"' --"
                % (self.sink, self.sink)),
            FAKE_GH_DIR=str(self.fake_dir),
            FAKE_GH_MODE="ok",
        )
        proc = subprocess.run([sys.executable, str(SCRIPT)], env=env,
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        mails = self.mails()
        self.assertEqual(len(mails), 1)
        self.assertIn("[github-actions] FAIL o/r page2-deploy (main)", mails[0])

    def test_workflows_api_error_fails_closed_without_wiping_red_state(self):
        self.run_monitor(payload_runs=[run_payload("o/r", 7, "ci", "failure")])
        self.assertEqual(len(self.mails()), 1)
        for bad_mode in ("workflows_fail", "workflows_bad_shape"):
            proc = self.run_monitor(
                payload_runs=[run_payload("o/r", 7, "ci", "failure")],
                gh_mode=bad_mode,
            )
            self.assertEqual(proc.returncode, 2, proc.stderr)
            saved = json.loads((self.state / "state.json").read_text())
            self.assertEqual(saved["repos"]["o/r"]["7"]["status"], "red")
        self.assertEqual(len(self.mails()), 1)

    def test_stale_historical_failed_run_is_ignored(self):
        # Reproduces DataTalksClub/course-management-platform incident on
        # 2026-12-22T08:24Z: active workflow 299363219 ("E2E Smoke (Dev)") has
        # a 7-week-old failed run 41845974293 (created 2026-11-04T14:16:51Z).
        repo = "DataTalksClub/course-management-platform"
        stale_ts = (
            datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(days=48)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        proc = self.run_monitor(
            repos=(repo,),
            payload_runs=[
                run_payload(repo, 299363219, "E2E Smoke (Dev)", "failure",
                            event="schedule", run_id=41845974293,
                            created_at=stale_ts, updated_at=stale_ts,
                            run_started_at=stale_ts),
            ],
            payload_workflows=[
                workflow_payload(299363219, "E2E Smoke (Dev)", state="active"),
            ],
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(self.mails(), [])
        saved = json.loads((self.state / "state.json").read_text())
        self.assertNotIn("299363219", saved["repos"].get(repo, {}))

    def test_stale_previously_red_workflow_prunes_state_without_false_mail(self):
        repo = "DataTalksClub/course-management-platform"
        self.state.mkdir(parents=True, exist_ok=True)
        stale_reminder = time.time() - 48 * 3600
        (self.state / "state.json").write_text(json.dumps({
            "version": 1,
            "last_ok_poll": time.time() - 300,
            "repos": {
                repo: {
                    "299363219": {
                        "status": "red",
                        "conclusion": "failure",
                        "run_id": 41845974293,
                        "red_since": "2026-12-22T08:23:34Z",
                        "incident_id": f"{repo}/299363219/41845974293",
                        "last_reminder": stale_reminder,
                    }
                }
            },
        }))
        stale_ts = (
            datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(days=42)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        proc = self.run_monitor(
            repos=(repo,),
            payload_runs=[
                run_payload(repo, 299363219, "E2E Smoke (Dev)", "cancelled",
                            event="workflow_dispatch", run_id=42920866331,
                            created_at=stale_ts, updated_at=stale_ts),
            ],
            payload_workflows=[
                workflow_payload(299363219, "E2E Smoke (Dev)", state="active"),
            ],
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(self.mails(), [])
        saved = json.loads((self.state / "state.json").read_text())
        self.assertNotIn("299363219", saved["repos"][repo])

    def test_out_of_order_runs_pick_newest_timestamp(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        older = (now - datetime.timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%SZ")
        newer = (now - datetime.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        proc = self.run_monitor(
            payload_runs=[
                run_payload("o/r", 7, "ci", "failure", run_id=101,
                            created_at=older, run_started_at=older),
                run_payload("o/r", 7, "ci", "success", run_id=102,
                            created_at=newer, run_started_at=newer),
            ],
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(self.mails(), [])

    def test_fresh_failed_run_within_window_still_alerts(self):
        recent = (
            datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(hours=2)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        proc = self.run_monitor(
            payload_runs=[
                run_payload("o/r", 7, "ci", "failure", run_id=201,
                            created_at=recent, run_started_at=recent),
            ],
        )
        self.assertEqual(proc.returncode, 2, proc.stderr + proc.stdout)
        mails = self.mails()
        self.assertEqual(len(mails), 1)
        self.assertIn("[github-actions] FAIL o/r ci (main)", mails[0])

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
