import json
import subprocess
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agent_hub_host.merge_evidence import _checks, _current_runs, collect, collect_direct
from agent_hub_host.git_noninteractive import noninteractive_env


class MergeEvidenceTests(unittest.TestCase):
    def test_git_environment_never_prompts(self):
        env = noninteractive_env({"GIT_CONFIG_COUNT": "2"})
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(env["GCM_INTERACTIVE"], "never")
        self.assertEqual(env["GIT_ASKPASS"], "true")
        self.assertEqual(env["SSH_ASKPASS_REQUIRE"], "never")
        self.assertEqual(env["GIT_CONFIG_COUNT"], "2")

    def test_collects_merged_pr_exact_head_checks_and_merge_ancestry(self):
        head = "a" * 40
        merge = "b" * 40
        main = "c" * 40
        calls = []
        combined_state = "pending"
        statuses = []

        def runner(argv, **kwargs):
            calls.append(argv)
            if argv == ["git", "rev-parse", "--show-toplevel"]:
                return subprocess.CompletedProcess(argv, 0, "/repo\n", "")
            if argv == ["git", "remote", "get-url", "origin"]:
                return subprocess.CompletedProcess(argv, 0, "git@github.com:org/repo.git\n", "")
            if argv[:3] == ["gh", "pr", "view"]:
                result = {"url": "https://github.com/org/repo/pull/23", "state": "MERGED", "baseRefName": "main",
                          "headRefOid": head, "mergedAt": "2026-11-13T10:00:00Z", "mergeCommit": {"oid": merge}}
                return subprocess.CompletedProcess(argv, 0, json.dumps(result), "")
            if argv == ["git", "symbolic-ref", "refs/remotes/origin/HEAD"]:
                return subprocess.CompletedProcess(argv, 0, "refs/remotes/origin/main\n", "")
            if argv[:4] == ["gh", "api", "--paginate", "--slurp"]:
                runs = [{"check_runs": [{"status": "completed", "conclusion": "success", "name": "CI"},
                                         {"status": "completed", "conclusion": "skipped", "name": "deploy"},
                                         {"status": "completed", "conclusion": "success", "name": "Review"}]}]
                return subprocess.CompletedProcess(argv, 0, json.dumps(runs), "")
            if argv[:2] == ["gh", "api"] and argv[-1].endswith("/status"):
                return subprocess.CompletedProcess(argv, 0, json.dumps({"state": combined_state, "statuses": statuses}), "")
            if argv == ["git", "fetch", "--quiet", "origin", "main"]:
                return subprocess.CompletedProcess(argv, 0, "", "")
            if argv == ["git", "rev-parse", "--verify", "refs/remotes/origin/main^{commit}"]:
                return subprocess.CompletedProcess(argv, 0, main + "\n", "")
            if argv == ["git", "merge-base", "--is-ancestor", merge, "refs/remotes/origin/main"]:
                return subprocess.CompletedProcess(argv, 0, "", "")
            raise AssertionError(argv)

        evidence = collect("/repo", "23", runner,
                           lambda: datetime(2026, 11, 13, 10, 1, tzinfo=timezone.utc))
        self.assertEqual(evidence["kind"], "merge_gate")
        self.assertEqual(evidence["repository"], "org/repo")
        self.assertEqual(evidence["pr_url"], "https://github.com/org/repo/pull/23")
        self.assertEqual(evidence["base_ref"], "main")
        self.assertEqual(evidence["head_sha"], head)
        self.assertEqual(evidence["checks_head_sha"], head)
        self.assertEqual(evidence["checks_state"], "success")
        self.assertEqual(evidence["checks_total"], 3)
        self.assertEqual(evidence["checks_successful"], 3)
        self.assertEqual(evidence["checks_failed"], 0)
        self.assertEqual(evidence["merge_commit_sha"], merge)
        self.assertEqual(evidence["main_head_sha"], main)
        self.assertEqual(evidence["default_branch"], "main")
        self.assertEqual(evidence["default_head_sha"], main)
        self.assertTrue(evidence["merge_commit_in_main"])
        self.assertNotIn("observation_error", evidence)
        self.assertEqual(evidence["checked_at"], "2026-11-13T10:01:00Z")
        self.assertTrue(any("/commits/" + head + "/check-runs" in " ".join(call) for call in calls))
        statuses = [{"state": "pending", "context": "external/ci"}]
        pending = collect("/repo", "23", runner,
                          lambda: datetime(2026, 11, 13, 10, 1, tzinfo=timezone.utc))
        self.assertEqual(pending["checks_state"], "pending", "non-empty pending commit status must keep checks pending")

    def test_unavailable_pr_or_checks_are_recorded_as_failed_observations(self):
        def runner(argv, **kwargs):
            if argv == ["git", "rev-parse", "--show-toplevel"]:
                return subprocess.CompletedProcess(argv, 0, "/repo\n", "")
            if argv == ["git", "remote", "get-url", "origin"]:
                return subprocess.CompletedProcess(argv, 0, "https://github.com/org/repo.git\n", "")
            if argv[:3] == ["gh", "pr", "view"]:
                return subprocess.CompletedProcess(argv, 1, "", "private diagnostic")
            if argv == ["git", "symbolic-ref", "refs/remotes/origin/HEAD"]:
                return subprocess.CompletedProcess(argv, 0, "refs/remotes/origin/main\n", "")
            if argv == ["git", "fetch", "--quiet", "origin", "main"]:
                return subprocess.CompletedProcess(argv, 0, "", "")
            if argv == ["git", "rev-parse", "--verify", "refs/remotes/origin/main^{commit}"]:
                return subprocess.CompletedProcess(argv, 0, "c" * 40, "")
            raise AssertionError(argv)

        evidence = collect("/repo", runner=runner)
        self.assertEqual(evidence["repository"], "org/repo")
        self.assertEqual(evidence["default_branch"], "main")
        self.assertIn("pull request could not be read", evidence["observation_error"])
        self.assertNotIn("private diagnostic", json.dumps(evidence))
        self.assertFalse(evidence["merge_commit_in_main"])

    def test_collect_direct_resolves_short_sha_and_records_green_exact_sha(self):
        head, main = "a" * 40, "c" * 40

        def runner(argv, **kwargs):
            if argv == ["git", "rev-parse", "--show-toplevel"]:
                return subprocess.CompletedProcess(argv, 0, "/repo\n", "")
            if argv == ["git", "remote", "get-url", "origin"]:
                return subprocess.CompletedProcess(argv, 0, "git@github.com:org/repo.git\n", "")
            if argv == ["git", "rev-parse", "--verify", head[:8] + "^{commit}"]:
                return subprocess.CompletedProcess(argv, 0, head + "\n", "")
            if argv == ["git", "symbolic-ref", "refs/remotes/origin/HEAD"]:
                return subprocess.CompletedProcess(argv, 0, "refs/remotes/origin/main\n", "")
            if argv == ["git", "show", "-s", "--format=%cI", head]:
                return subprocess.CompletedProcess(argv, 0, "2026-12-13T10:00:00+00:00\n", "")
            if argv[:4] == ["gh", "api", "--paginate", "--slurp"]:
                runs = [{"check_runs": [{"status": "completed", "conclusion": "success", "name": "CI"}]}]
                return subprocess.CompletedProcess(argv, 0, json.dumps(runs), "")
            if argv[:2] == ["gh", "api"] and argv[-1].endswith("/status"):
                return subprocess.CompletedProcess(argv, 0, json.dumps({"state": "success", "statuses": []}), "")
            if argv == ["git", "fetch", "--quiet", "origin", "main"]:
                return subprocess.CompletedProcess(argv, 0, "", "")
            if argv == ["git", "rev-parse", "--verify", "refs/remotes/origin/main^{commit}"]:
                return subprocess.CompletedProcess(argv, 0, main + "\n", "")
            if argv == ["git", "merge-base", "--is-ancestor", head, "refs/remotes/origin/main"]:
                return subprocess.CompletedProcess(argv, 0, "", "")
            raise AssertionError(argv)

        evidence = collect_direct("/repo", head[:8], runner,
                                  lambda: datetime(2026, 11, 13, 10, 1, tzinfo=timezone.utc))
        self.assertEqual(evidence["merge_path"], "direct_main")
        self.assertEqual(evidence["head_sha"], head)
        self.assertEqual(evidence["checks_state"], "success")
        self.assertEqual(evidence["checks_total"], 1)
        self.assertTrue(evidence["merge_commit_in_main"])
        self.assertNotIn("observation_error", evidence)

    def test_collect_direct_rejects_garbage_sha(self):
        def runner(argv, **kwargs):
            if argv == ["git", "rev-parse", "--show-toplevel"]:
                return subprocess.CompletedProcess(argv, 0, "/repo\n", "")
            if argv == ["git", "remote", "get-url", "origin"]:
                return subprocess.CompletedProcess(argv, 0, "git@github.com:org/repo.git\n", "")
            if argv == ["git", "symbolic-ref", "refs/remotes/origin/HEAD"]:
                return subprocess.CompletedProcess(argv, 0, "refs/remotes/origin/main\n", "")
            if argv == ["git", "fetch", "--quiet", "origin", "main"]:
                return subprocess.CompletedProcess(argv, 0, "", "")
            if argv == ["git", "rev-parse", "--verify", "refs/remotes/origin/main^{commit}"]:
                return subprocess.CompletedProcess(argv, 0, "c" * 40 + "\n", "")
            raise AssertionError(argv)

        evidence = collect_direct("/repo", "not-a-sha", runner,
                                  lambda: datetime(2026, 11, 13, 10, 1, tzinfo=timezone.utc))
        self.assertIn("full commit SHA", evidence["observation_error"])

    def test_non_github_origin_fails_closed_without_running_gh(self):
        calls = []

        def runner(argv, **kwargs):
            calls.append(argv)
            if argv == ["git", "rev-parse", "--show-toplevel"]:
                return subprocess.CompletedProcess(argv, 0, "/repo\n", "")
            if argv == ["git", "remote", "get-url", "origin"]:
                return subprocess.CompletedProcess(argv, 0, "https://example.invalid/repo.git\n", "")
            raise AssertionError(argv)

        evidence = collect("/repo", runner=runner)
        self.assertEqual(evidence["repository"], "unknown/unknown")
        self.assertEqual(evidence["observation_error"], "origin is not a GitHub repository")
        self.assertFalse(any(call and call[0] == "gh" for call in calls))

    def test_collects_master_zero_check_repo_as_none_state(self):
        head = "d" * 40
        merge = "e" * 40
        master = "f" * 40

        def runner(argv, **kwargs):
            if argv == ["git", "rev-parse", "--show-toplevel"]:
                return subprocess.CompletedProcess(argv, 0, "/repo\n", "")
            if argv == ["git", "remote", "get-url", "origin"]:
                return subprocess.CompletedProcess(argv, 0, "git@github.com:org/zero-ci.git\n", "")
            if argv[:3] == ["gh", "pr", "view"]:
                result = {"url": "https://github.com/org/zero-ci/pull/7", "state": "MERGED", "baseRefName": "master",
                          "headRefOid": head, "mergedAt": "2026-11-18T10:00:00Z", "mergeCommit": {"oid": merge}}
                return subprocess.CompletedProcess(argv, 0, json.dumps(result), "")
            if argv == ["git", "symbolic-ref", "refs/remotes/origin/HEAD"]:
                return subprocess.CompletedProcess(argv, 0, "refs/remotes/origin/master\n", "")
            if argv[:4] == ["gh", "api", "--paginate", "--slurp"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps([{"check_runs": []}]), "")
            if argv[:2] == ["gh", "api"] and argv[-1].endswith("/status"):
                return subprocess.CompletedProcess(argv, 0, json.dumps({"state": "pending", "statuses": []}), "")
            if argv == ["git", "fetch", "--quiet", "origin", "master"]:
                return subprocess.CompletedProcess(argv, 0, "", "")
            if argv == ["git", "rev-parse", "--verify", "refs/remotes/origin/master^{commit}"]:
                return subprocess.CompletedProcess(argv, 0, master + "\n", "")
            if argv == ["git", "merge-base", "--is-ancestor", merge, "refs/remotes/origin/master"]:
                return subprocess.CompletedProcess(argv, 0, "", "")
            raise AssertionError(argv)

        evidence = collect("/repo", "7", runner,
                           lambda: datetime(2026, 11, 18, 10, 1, tzinfo=timezone.utc))
        self.assertEqual(evidence["base_ref"], "master")
        self.assertEqual(evidence["default_branch"], "master")
        self.assertEqual(evidence["checks_state"], "none")
        self.assertEqual(evidence["checks_total"], 0)
        self.assertEqual(evidence["main_head_sha"], master)
        self.assertEqual(evidence["default_head_sha"], master)
        self.assertTrue(evidence["merge_commit_in_main"])
        self.assertNotIn("observation_error", evidence)


    def test_remote_head_wins_over_pr_base_for_custom_defaults(self):
        from agent_hub_host.merge_evidence import default_branch
        head = "d" * 40
        merge = "e" * 40
        default = "f" * 40

        def runner(argv, **kwargs):
            if argv == ["git", "rev-parse", "--show-toplevel"]:
                return subprocess.CompletedProcess(argv, 0, "/repo\n", "")
            if argv == ["git", "remote", "get-url", "origin"]:
                return subprocess.CompletedProcess(argv, 0, "git@github.com:org/custom.git\n", "")
            if argv[:3] == ["gh", "pr", "view"]:
                result = {"url": "https://github.com/org/custom/pull/9", "state": "MERGED", "baseRefName": "production",
                          "headRefOid": head, "mergedAt": "2026-11-18T10:00:00Z", "mergeCommit": {"oid": merge}}
                return subprocess.CompletedProcess(argv, 0, json.dumps(result), "")
            if argv[:4] == ["gh", "api", "--paginate", "--slurp"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps([{"check_runs": []}]), "")
            if argv[:2] == ["gh", "api"] and argv[-1].endswith("/status"):
                return subprocess.CompletedProcess(argv, 0, json.dumps({"state": "pending", "statuses": []}), "")
            if argv == ["git", "symbolic-ref", "refs/remotes/origin/HEAD"]:
                return subprocess.CompletedProcess(argv, 0, "refs/remotes/origin/production\n", "")
            if argv == ["git", "fetch", "--quiet", "origin", "production"]:
                return subprocess.CompletedProcess(argv, 0, "", "")
            if argv == ["git", "rev-parse", "--verify", "refs/remotes/origin/production^{commit}"]:
                return subprocess.CompletedProcess(argv, 0, default + "\n", "")
            if argv == ["git", "merge-base", "--is-ancestor", merge, "refs/remotes/origin/production"]:
                return subprocess.CompletedProcess(argv, 0, "", "")
            raise AssertionError(argv)

        self.assertEqual(default_branch("/repo", runner, "production"), ("production", None))
        evidence = collect("/repo", "9", runner,
                           lambda: datetime(2026, 11, 18, 10, 1, tzinfo=timezone.utc))
        self.assertEqual(evidence["base_ref"], "production")
        self.assertEqual(evidence["default_branch"], "production")
        self.assertEqual(evidence["main_head_sha"], default)
        self.assertEqual(evidence["default_head_sha"], default)
        self.assertTrue(evidence["merge_commit_in_main"])
        self.assertNotIn("observation_error", evidence)

    def test_pr_base_is_the_fallback_without_a_local_remote_head(self):
        from agent_hub_host.merge_evidence import default_branch

        def runner(argv, **kwargs):
            if argv == ["git", "symbolic-ref", "refs/remotes/origin/HEAD"]:
                return subprocess.CompletedProcess(argv, 1, "", "")
            if argv[:3] == ["git", "rev-parse", "--verify"]:
                return subprocess.CompletedProcess(argv, 1, "", "")
            if argv[:2] == ["git", "ls-remote"]:
                return subprocess.CompletedProcess(argv, 0, "", "")
            raise AssertionError(argv)

        self.assertEqual(default_branch("/repo", runner, "master"), ("master", None))
        branch, error = default_branch("/repo", runner)
        self.assertEqual(branch, "main")
        self.assertIn("could not be determined", error or "")

    def test_live_remote_head_beats_a_non_default_pr_base(self):
        # The B1 scenario: a PR to a non-default branch must not resolve the
        # default to its own base; the gate then flags the mismatch.
        from agent_hub_host.merge_evidence import default_branch

        def runner(argv, **kwargs):
            if argv == ["git", "symbolic-ref", "refs/remotes/origin/HEAD"]:
                return subprocess.CompletedProcess(argv, 1, "", "")
            if argv[:3] == ["git", "rev-parse", "--verify"]:
                return subprocess.CompletedProcess(argv, 1, "", "")
            if argv == ["git", "ls-remote", "--symref", "origin", "HEAD"]:
                return subprocess.CompletedProcess(argv, 0, "ref: refs/heads/main\tHEAD\nabc123\tHEAD\n", "")
            raise AssertionError(argv)

        self.assertEqual(default_branch("/repo", runner, "release"), ("main", None))


REPO, HEAD = "org/repo", "a1" * 20
RUNS = f"repos/{REPO}/actions/runs?head_sha={HEAD}&per_page=100"
ACTIONS, OTHER_APP = 15368, 42  # the GitHub App id on every Actions check run, and any other GitHub App


def serving(routes, fail=()):
    """A gh runner answering from fixed responses; anything else fails like an unreadable API."""
    def runner(argv, **kwargs):
        out = None if argv[-1] in fail else routes.get(argv[-1])
        return subprocess.CompletedProcess(argv, 0 if out is not None else 1, json.dumps(out or ""), "")
    return runner


BASE = datetime(2026, 11, 13, 12, 0, tzinfo=timezone.utc)


def at(minutes, seconds=0):
    """A GitHub timestamp this long after ``BASE``."""
    return (BASE + timedelta(minutes=minutes, seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def check_run(id, name, conclusion="success", status="completed", suite=11, app=ACTIONS, started=None, completed=None):
    """A check run of the workflow run that owns ``suite``. Unspecified times follow the suite:
    suite N ran (N - 10) * 10 minutes after ``BASE`` and took a minute, so a higher suite number
    is a later execution whatever the listing order or the ids say."""
    offset = 10 * (suite - 10)
    started = (at(offset) if status != "queued" else None) if started is None else started
    completed = (at(offset + 1) if status == "completed" else None) if completed is None else completed
    return {"id": id, "name": name, "status": status, "conclusion": conclusion, "check_suite": {"id": suite}, "app": {"id": app},
            "started_at": started, "completed_at": completed}


def workflow_run(id, suite, workflow=10, sha=HEAD, event="push", branch="main", created=None, title="CI"):
    """The Actions run owning ``suite``, triggered a minute before its default check runs start."""
    return {"id": id, "workflow_id": workflow, "check_suite_id": suite, "head_sha": sha, "event": event, "head_branch": branch,
            "created_at": at(10 * (suite - 10) - 1) if created is None else created, "display_title": title}


STEPS = ("Set up job", "Run the check", "Complete job")


def jobs_route(run_id, repo=REPO):
    return f"repos/{repo}/actions/runs/{run_id}/jobs?filter=all&per_page=100"


def jobs_listing(run_id, check_runs, workflow_runs, records=None):
    """GitHub's jobs listing of one workflow run, every attempt: the job behind each check run of
    its check suite, on the same runner with the same steps unless ``records`` (check run id ->
    job fields) says otherwise."""
    owned = [run for run in workflow_runs if run.get("id") == run_id]
    suites = {run.get("check_suite_id") for run in owned}
    jobs = []
    for check in check_runs:
        if isinstance(check.get("check_suite"), dict) and check["check_suite"].get("id") in suites and "id" in check:
            job = {"id": check["id"], "run_id": run_id, "head_sha": owned[0].get("head_sha"), "name": check.get("name"),
                   "status": check.get("status"), "conclusion": check.get("conclusion"),
                   "check_run_url": f"https://api.github.com/repos/{REPO}/check-runs/{check['id']}",
                   "labels": ["ubuntu-24.04"], "steps": [{"name": step, "number": n} for n, step in enumerate(STEPS, 1)]}
            job.update((records or {}).get(check["id"], {}))
            jobs.append(job)
    return [{"total_count": len(jobs), "jobs": jobs}]


REPEATED_REPO, REPEATED_SHA = "example-org/docs", "d4" * 20


def repeated_workflows_fixture():
    """The same synthetic GitHub responses as host/tests/test_hub2_merge_check.py, for the zipapp CLI."""
    path = Path(__file__).resolve().parents[3] / "host/tests/fixtures/merge-check-repeated-workflows.json"
    return json.loads(path.read_text(encoding="utf-8"))


def state(e):
    return (e["checks_state"], e["checks_total"], e["checks_successful"], e["checks_pending"], e["checks_failed"], e["checks_superseded"])


class SupersededRunsTests(unittest.TestCase):
    """Intake bd66a140, the same rule as the zipapp CLI (host/agent_hub_host/hub2_merge_evidence.py):
    GitHub keeps the check run of every workflow run on a commit, so a workflow dispatched
    again on the same head left its older attempt red for good. A workflow check is
    (producer app id, workflow id, head branch, check name): the trigger event never
    identifies it. An execution of it is left out only when one from another run began
    after it completed and ran the same thing. Nothing else is ever left out."""

    def checks(self, runs, *workflow_runs, **kw):
        routes = {f"repos/{REPO}/commits/{HEAD}/check-runs": [{"check_runs": runs}],
                  f"repos/{REPO}/commits/{HEAD}/status": kw.pop("status", {"state": "pending", "statuses": []})}
        if workflow_runs:
            routes[RUNS] = [{"workflow_runs": list(workflow_runs)}]
        records = kw.pop("jobs", None)
        for run in workflow_runs:
            if isinstance(run.get("id"), int):
                routes[jobs_route(run["id"])] = jobs_listing(run["id"], runs, list(workflow_runs), records)
        return _checks(REPO, HEAD, "/repo", serving(routes, fail=kw.pop("fail", ())))

    def test_older_failed_executions_are_superseded_by_the_latest_success(self):
        runs = [check_run(1, "sync (dtc-podwiki)", "failure", suite=11), check_run(2, "sync (dtc-content)", suite=11),
                check_run(3, "sync (dtc-podwiki)", "failure", suite=12), check_run(4, "sync (dtc-content)", suite=12),
                check_run(5, "sync (dtc-podwiki)", suite=13), check_run(6, "sync (dtc-content)", suite=13)]
        workflow_runs = (workflow_run(103, 13), workflow_run(101, 11), workflow_run(102, 12))
        self.assertEqual(state(self.checks(runs, *workflow_runs)), ("success", 2, 2, 0, 0, 4))
        self.assertEqual(state(self.checks(runs[::-1], *workflow_runs[::-1])), ("success", 2, 2, 0, 0, 4))
        evidence = collect("/repo", "23", self.pr_runner(runs, workflow_runs), lambda: datetime(2026, 11, 13, 10, 1, tzinfo=timezone.utc))
        self.assertEqual((evidence["checks_state"], evidence["checks_total"], evidence["checks_failed"], evidence["checks_superseded"]), ("success", 2, 0, 4))

    @staticmethod
    def pr_runner(runs, workflow_runs):
        """The merged-PR runner of this file's first test, with identified check runs and workflow runs."""
        def runner(argv, **kwargs):
            if argv[:3] == ["gh", "pr", "view"]:
                result = {"url": "https://github.com/org/repo/pull/23", "state": "MERGED", "baseRefName": "main",
                          "headRefOid": HEAD, "mergedAt": "2026-11-13T10:00:00Z", "mergeCommit": {"oid": "b" * 40}}
                return subprocess.CompletedProcess(argv, 0, json.dumps(result), "")
            if argv[-1] == RUNS:
                return subprocess.CompletedProcess(argv, 0, json.dumps([{"workflow_runs": list(workflow_runs)}]), "")
            if "/jobs?" in argv[-1]:
                run_id = int(argv[-1].split("/actions/runs/", 1)[1].split("/", 1)[0])
                return subprocess.CompletedProcess(argv, 0, json.dumps(jobs_listing(run_id, runs, list(workflow_runs))), "")
            if argv[:4] == ["gh", "api", "--paginate", "--slurp"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps([{"check_runs": runs}]), "")
            if argv[:2] == ["gh", "api"] and argv[-1].endswith("/status"):
                return subprocess.CompletedProcess(argv, 0, json.dumps({"state": "pending", "statuses": []}), "")
            if argv == ["git", "rev-parse", "--show-toplevel"]:
                return subprocess.CompletedProcess(argv, 0, "/repo\n", "")
            if argv == ["git", "remote", "get-url", "origin"]:
                return subprocess.CompletedProcess(argv, 0, "git@github.com:org/repo.git\n", "")
            if argv == ["git", "symbolic-ref", "refs/remotes/origin/HEAD"]:
                return subprocess.CompletedProcess(argv, 0, "refs/remotes/origin/main\n", "")
            if argv == ["git", "fetch", "--quiet", "origin", "main"]:
                return subprocess.CompletedProcess(argv, 0, "", "")
            if argv == ["git", "rev-parse", "--verify", "refs/remotes/origin/main^{commit}"]:
                return subprocess.CompletedProcess(argv, 0, "c" * 40 + "\n", "")
            if argv == ["git", "merge-base", "--is-ancestor", "b" * 40, "refs/remotes/origin/main"]:
                return subprocess.CompletedProcess(argv, 0, "", "")
            raise AssertionError(argv)
        return runner

    def test_latest_is_the_execution_that_started_last_not_the_largest_run_id(self):
        # Run 101 was dispatched first and run 102 later; then run 101 was re-run after 102 had
        # finished, and GitHub lists that attempt alone. It is the latest execution, whatever its state.
        for conclusion, status, expected in (("failure", "completed", ("failure", 1, 0, 0, 1, 1)),
                                             # Not completed yet: nothing shows what it ran, so the older success counts beside it.
                                             ("in_progress", "in_progress", ("pending", 2, 1, 1, 0, 0)),
                                             ("success", "completed", ("success", 1, 1, 0, 0, 1))):
            with self.subTest(status=status, conclusion=conclusion):
                rerun = check_run(11, "deploy", conclusion, status, suite=11, started=at(40), completed=at(41) if status == "completed" else None)
                for runs in ([check_run(9, "deploy", suite=12), rerun], [rerun, check_run(9, "deploy", suite=12)]):
                    e = self.checks(runs, workflow_run(101, 11), workflow_run(102, 12))
                    self.assertEqual(state(e), expected)
        # Within one trigger the later run wins whatever the check run ids and the listing order say.
        e = self.checks([check_run(9, "deploy", suite=12), check_run(3, "deploy", "failure", suite=13)],
                        workflow_run(102, 12), workflow_run(103, 13))
        self.assertEqual(state(e), ("failure", 1, 0, 0, 1, 1))

    def test_newer_pending_or_failed_execution_blocks_an_older_success(self):
        # A newer pending execution blocks: the older success counts next to it until it completes.
        for status, conclusion, expected in (("in_progress", None, ("pending", 2, 1, 1, 0, 0)),
                                             ("queued", None, ("pending", 2, 1, 1, 0, 0)),
                                             ("completed", "failure", ("failure", 1, 0, 0, 1, 1)),
                                             ("completed", "cancelled", ("failure", 1, 0, 0, 1, 1)),
                                             ("completed", "timed_out", ("failure", 1, 0, 0, 1, 1)),
                                             ("completed", "action_required", ("failure", 1, 0, 0, 1, 1))):
            with self.subTest(status=status, conclusion=conclusion):
                e = self.checks([check_run(1, "deploy", suite=11), check_run(2, "deploy", conclusion, status, suite=12)],
                                workflow_run(101, 11), workflow_run(102, 12))
                self.assertEqual(state(e), expected)
        # A queued execution has not started: it counts from the start of its run.
        queued = {key: value for key, value in check_run(2, "deploy", None, "queued", suite=12).items() if key != "started_at"}
        e = self.checks([check_run(1, "deploy", suite=11), queued], workflow_run(101, 11), workflow_run(102, 12))
        self.assertEqual(state(e), ("pending", 2, 1, 1, 0, 0))

    def test_an_execution_that_has_not_completed_is_never_superseded(self):
        # A pending execution of an older run is a pending check next to the newer success.
        for status in ("in_progress", "queued"):
            with self.subTest(status=status):
                e = self.checks([check_run(1, "deploy", None, status, suite=11), check_run(2, "deploy", suite=12)],
                                workflow_run(101, 11), workflow_run(102, 12))
                self.assertEqual(state(e), ("pending", 2, 1, 1, 0, 0))
        # Even next to a completion time, when GitHub still reports a state that has not completed.
        stamped = {**check_run(1, "deploy", None, "in_progress", suite=11), "completed_at": at(11)}
        e = self.checks([stamped, check_run(2, "deploy", suite=12)], workflow_run(101, 11), workflow_run(102, 12))
        self.assertEqual(state(e), ("pending", 2, 1, 1, 0, 0))

    def test_overlapping_or_untimed_executions_both_count(self):
        first, later = workflow_run(101, 11), workflow_run(102, 12)
        red, green = check_run(1, "deploy", "failure", suite=11), check_run(2, "deploy", suite=12)
        cases = {
            # The newer run began before the older execution completed: which of them applies is not tellable.
            "overlapping executions": ([{**red, "completed_at": at(25)}, green], (first, later)),
            "the same second": ([{**red, "completed_at": at(20)}, {**green, "started_at": at(20)}], (first, later)),
            "an unreadable completion time": ([{**red, "completed_at": "yesterday"}, green], (first, later)),
            "no completion time": ([{k: v for k, v in red.items() if k != "completed_at"}, green], (first, later)),
            "a newer run whose trigger time is unreadable": ([red, green], (first, workflow_run(102, 12, created=""))),
        }
        for name, (listed, workflow_runs) in cases.items():
            with self.subTest(name):
                self.assertEqual(state(self.checks(listed, *workflow_runs)), ("failure", 2, 1, 0, 1, 0))

    def test_a_failed_push_is_superseded_by_a_later_green_dispatch(self):
        red, green = check_run(1, "deploy", "failure", suite=11), check_run(2, "deploy", suite=12)
        superseded = ("success", 1, 1, 0, 0, 1)
        self.assertEqual(state(self.checks([red, green], workflow_run(101, 11),
                                           workflow_run(102, 12, event="workflow_dispatch"))), superseded)
        self.assertEqual(state(self.checks([red, green], workflow_run(101, 11),
                                           workflow_run(102, 12, event=None))), superseded)
        counted = ("failure", 2, 1, 0, 1, 0)
        for name, later in {
            "the same commit on another branch": workflow_run(102, 12, branch="release"),
            "a run without its branch": workflow_run(102, 12, branch=[]),
        }.items():
            with self.subTest(name):
                self.assertEqual(state(self.checks([red, green], workflow_run(101, 11), later)), counted)
        # The reported blocker: a content sync dispatched again supersedes the failed dispatches before it.
        dispatches = (workflow_run(101, 11, event="workflow_dispatch"), workflow_run(102, 12, event="workflow_dispatch"))
        self.assertEqual(state(self.checks([red, green], *dispatches)), superseded)

    def test_push_failure_superseded_by_dispatch_success_despite_run_titles(self):
        # Regression for ac111817: across events only the job name, runner and
        # steps are compared.
        red = check_run(1, "deploy", "failure", suite=11)
        green = check_run(2, "deploy", suite=12)
        push = workflow_run(101, 11, event="push", title="fix(deploy): accept prior Hub slot base_url in service_exchange_rollback_safe")
        dispatch = workflow_run(102, 12, event="workflow_dispatch", title="Hub 2 production")
        self.assertEqual(state(self.checks([red, green], push, dispatch)), ("success", 1, 1, 0, 0, 1))

    def test_distinct_same_name_checks_are_never_superseded(self):
        cases = {
            "the same job name in two workflows": (
                [check_run(1, "deploy", suite=11), check_run(2, "deploy", "failure", suite=12)],
                (workflow_run(101, 11, 10), workflow_run(102, 12, 11)), ("failure", 2, 1, 0, 1, 0)),
            # Which of two same-name jobs of one run a later run re-executed is not tellable.
            "distinct jobs of one workflow run": (
                [check_run(1, "deploy", suite=11), check_run(2, "deploy", "failure", suite=11), check_run(3, "deploy", suite=12)],
                (workflow_run(101, 11), workflow_run(102, 12)), ("failure", 3, 2, 0, 1, 0)),
            "the same name from two producers": (
                [check_run(1, "deploy", suite=11), check_run(2, "deploy", "failure", suite=12, app=OTHER_APP)],
                (workflow_run(101, 11), workflow_run(102, 12)), ("failure", 2, 1, 0, 1, 0)),
        }
        for name, (runs, workflow_runs, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(state(self.checks(runs, *workflow_runs)), expected)

    def test_without_a_verifiable_workflow_every_check_run_counts(self):
        runs = [check_run(1, "deploy", "failure", suite=11), check_run(2, "deploy", suite=12)]
        counted = ("failure", 2, 1, 0, 1, 0)
        other_commit = "b2" * 40
        cases = {
            "workflow runs unreadable": ([], dict(fail=(RUNS,))),
            "no workflow run for the check suite": ([workflow_run(103, 14)], {}),
            "workflow run of another commit": ([workflow_run(101, 11, sha=other_commit), workflow_run(102, 12)], {}),
            "check suite shared by two workflow runs": ([workflow_run(101, 11), workflow_run(102, 11), workflow_run(103, 12)], {}),
            "workflow run without a workflow id": ([{key: value for key, value in workflow_run(run, suite).items() if key != "workflow_id"}
                                                     for run, suite in ((101, 11), (102, 12))], {}),
            "both workflow runs without a branch": ([workflow_run(101, 11, branch=[]), workflow_run(102, 12, branch=[])], {}),
            "a second run of the red check suite without a readable start": (
                [workflow_run(999, 11, created=""), workflow_run(101, 11), workflow_run(102, 12)], {}),
            "the same, listed after the readable run": (
                [workflow_run(101, 11), workflow_run(999, 11, created=""), workflow_run(102, 12)], {}),
        }
        for name, (workflow_runs, kw) in cases.items():
            with self.subTest(name):
                self.assertEqual(state(self.checks(runs, *workflow_runs, **kw)), counted)
        # A check run without its check suite is nobody's execution of a workflow check.
        bare = {"id": 1, "name": "deploy", "status": "completed", "conclusion": "failure"}
        self.assertEqual(state(self.checks([bare, check_run(2, "deploy", suite=11)], workflow_run(101, 11))), counted)
        # So are check runs without their producer app, whatever runs they belong to.
        appless = [{**run, "app": None} for run in runs]
        self.assertEqual(state(self.checks(appless, workflow_run(101, 11), workflow_run(102, 12))), counted)
        # A check name that is not a string is not compared at all.
        odd = {**check_run(1, "deploy", "failure", suite=11), "name": ["deploy"]}
        self.assertEqual(state(self.checks([odd, check_run(2, "deploy", suite=12)], workflow_run(101, 11), workflow_run(102, 12))), counted)

    def test_dispatches_that_ran_something_else_are_never_superseded(self):
        # The verifier's case: two workflow_dispatch runs of one workflow, producer, branch and SHA,
        # each with a single job displayed as Verify. The first dispatch selected Linux and failed;
        # the second selected Windows and passed after it. The inputs are not recorded, so the
        # Windows run does not show that it re-executed the Linux check: both count.
        dispatches = (workflow_run(101, 11, event="workflow_dispatch"), workflow_run(102, 12, event="workflow_dispatch"))
        linux, windows = check_run(1, "Verify", "failure", suite=11), check_run(2, "Verify", suite=12)
        cases = {
            "Linux then Windows": {1: {"labels": ["ubuntu-latest"]}, 2: {"labels": ["windows-latest"]}},
            "the same runner, other steps": {2: {"steps": [{"name": "Set up job"}, {"name": "Run the Windows check"}, {"name": "Complete job"}]}},
            "the same runner, fewer steps": {2: {"steps": [{"name": "Set up job"}, {"name": "Complete job"}]}},
            "an extra runner label": {2: {"labels": ["ubuntu-24.04", "gpu"]}},
        }
        for name, records in cases.items():
            with self.subTest(name):
                self.assertEqual(state(self.checks([linux, windows], *dispatches, jobs=records)), ("failure", 2, 1, 0, 1, 0))
        # A run-name that shows the inputs tells the dispatches apart as well.
        titled = (workflow_run(101, 11, event="workflow_dispatch", title="Verify linux"),
                  workflow_run(102, 12, event="workflow_dispatch", title="Verify windows"))
        self.assertEqual(state(self.checks([linux, windows], *titled)), ("failure", 2, 1, 0, 1, 0))
        # The other order of the same dispatches: the newer Linux failure counts, and so does the Windows success.
        self.assertEqual(state(self.checks([check_run(1, "Verify", suite=11), check_run(2, "Verify", "failure", suite=12)], *dispatches,
                                           jobs={1: {"labels": ["windows-latest"]}})), ("failure", 2, 1, 0, 1, 0))
        # The same job on the same runner with the same steps is the same check executed again.
        self.assertEqual(state(self.checks([linux, windows], *dispatches, jobs={1: {"labels": ["windows-latest"]}, 2: {"labels": ["windows-latest"]}})),
                         ("success", 1, 1, 0, 0, 1))
        self.assertEqual(state(self.checks([linux, windows], *dispatches, jobs={2: {"labels": ["ubuntu-24.04"], "runner_name": "other"}})),
                         ("success", 1, 1, 0, 0, 1))
        # Linux failed, Windows passed, then Linux passed: only the Linux failure is replaced.
        third = check_run(3, "Verify", suite=13)
        runs = (*dispatches, workflow_run(103, 13, event="workflow_dispatch"))
        records = {1: {"labels": ["ubuntu-latest"]}, 2: {"labels": ["windows-latest"]}, 3: {"labels": ["ubuntu-latest"]}}
        self.assertEqual(state(self.checks([linux, windows, third], *runs, jobs=records)), ("success", 2, 2, 0, 0, 1))

    def test_an_unreadable_or_incomplete_job_record_supersedes_nothing(self):
        runs, workflow_runs = [check_run(1, "deploy", "failure", suite=11), check_run(2, "deploy", suite=12)], (workflow_run(101, 11), workflow_run(102, 12))
        counted = ("failure", 2, 1, 0, 1, 0)
        self.assertEqual(state(self.checks(runs, *workflow_runs)), ("success", 1, 1, 0, 0, 1))
        self.assertEqual(state(self.checks(runs, *workflow_runs, fail=(jobs_route(101), jobs_route(102)))), counted)
        self.assertEqual(state(self.checks(runs, *workflow_runs, fail=(jobs_route(102),))), counted)
        cases = {
            "no job behind the check run": {1: {"check_run_url": "https://api.github.com/repos/org/repo/check-runs/77"}},
            "a job without its check run": {2: {"check_run_url": None}},
            "a job of another run": {1: {"run_id": 102}},
            "a job of another commit": {2: {"head_sha": "b2" * 20}},
            "a job under another name": {1: {"name": "deploy (old)"}},
            "a job without runner labels": {1: {"labels": None}},
            "both jobs without runner labels": {1: {"labels": None}, 2: {"labels": None}},
            "a runner label that is not text": {2: {"labels": [7]}},
            "a job without its steps": {2: {"steps": None}},
            "both jobs without their steps": {1: {"steps": None}, 2: {"steps": None}},
            "a step without its name": {1: {"steps": [{"number": 1}]}},
            # A job that failed before its first step, then one skipped by its job-level if: neither ran anything.
            "a failure without steps, then a skip without steps": {1: {"steps": []}, 2: {"steps": [], "labels": ["ubuntu-24.04"]}},
            "a later execution without steps": {2: {"steps": []}},
        }
        for name, records in cases.items():
            with self.subTest(name):
                self.assertEqual(state(self.checks(runs, *workflow_runs, jobs=records)), counted)
        with self.subTest("a run without its title"):
            self.assertEqual(state(self.checks(runs, workflow_run(101, 11, title=None), workflow_run(102, 12, title=None))), counted)
        with self.subTest("a check run claimed by two jobs"):
            twice = [{"jobs": jobs_listing(101, runs, list(workflow_runs))[0]["jobs"] * 2}]
            current, superseded = _current_runs(HEAD, [{"check_runs": runs}], [{"workflow_runs": list(workflow_runs)}],
                                                lambda run: twice if run == 101 else jobs_listing(run, runs, list(workflow_runs)))
            self.assertEqual((len(current), superseded), (2, 0))

    def test_legacy_commit_status_is_counted_next_to_the_current_check_runs(self):
        # A combined status as the Statuses API reports it: codecov's two contexts.
        status = {"state": "success", "statuses": [
            {"context": "codecov/patch", "state": "success"},
            {"context": "codecov/project", "state": "success"},
        ]}
        runs = [check_run(1, "deploy", "failure", suite=11), check_run(2, "deploy", suite=12)]
        workflow_runs = (workflow_run(101, 11), workflow_run(102, 12))
        self.assertEqual(state(self.checks(runs, *workflow_runs, status=status)), ("success", 3, 3, 0, 0, 1))
        # A status context is its own producer: a same-named check run never supersedes it.
        same_named = [check_run(1, "codecov/patch", suite=11), check_run(2, "codecov/patch", suite=12)]
        self.assertEqual(state(self.checks(same_named, *workflow_runs, status=status)), ("success", 3, 3, 0, 0, 1))
        for state_name, expected in (("error", ("failure", 3, 2, 0, 1, 1)), ("failure", ("failure", 3, 2, 0, 1, 1)),
                                     ("pending", ("pending", 3, 2, 1, 0, 1))):
            with self.subTest(state_name):
                changed = {**status, "state": state_name, "statuses": [{**status["statuses"][0], "state": state_name}, status["statuses"][1]]}
                self.assertEqual(state(self.checks(runs, *workflow_runs, status=changed)), expected)

    def test_exact_head_repeated_workflows_count_exactly_as_the_zipapp_cli(self):
        root = Path(__file__).resolve().parents[3]
        fixture = repeated_workflows_fixture()
        repo, sha = REPEATED_REPO, REPEATED_SHA
        self.assertEqual((len([r for p in fixture["check_runs"] for r in p["check_runs"]]),
                          len([r for p in fixture["workflow_runs"] for r in p["workflow_runs"]])), (63, 15))
        routes = {f"repos/{repo}/commits/{sha}/check-runs": fixture["check_runs"], f"repos/{repo}/commits/{sha}/status": fixture["status"],
                  f"repos/{repo}/actions/runs?head_sha={sha}&per_page=100": fixture["workflow_runs"]}
        routes.update({jobs_route(run, repo): pages for run, pages in fixture["jobs"].items()})
        e = _checks(repo, sha, "/repo", serving(routes))
        self.assertEqual(state(e), ("success", 19, 19, 0, 0, 44))
        # The evidence the zipapp CLI produced from the same workflow runs, which the Hub2 gate accepts.
        gate = json.loads((root / "hub2/tests/fixtures/merge-gate-direct-main-repeated-workflows.json").read_text(encoding="utf-8"))
        self.assertEqual({k: e[k] for k in ("checks_state", "checks_total", "checks_successful", "checks_pending", "checks_failed", "checks_superseded")},
                         {k: gate[k] for k in ("checks_state", "checks_total", "checks_successful", "checks_pending", "checks_failed", "checks_superseded")})
        # Without the workflow runs every one of the 63 check runs counts, the two stale failures included.
        self.assertEqual(state(_checks(repo, sha, "/repo", serving(routes, fail=(f"repos/{repo}/actions/runs?head_sha={sha}&per_page=100",)))),
                         ("failure", 63, 61, 0, 2, 0))
        # So does every one of them without the job records: nothing shows what the executions ran.
        self.assertEqual(state(_checks(repo, sha, "/repo", serving(routes, fail=tuple(jobs_route(run, repo) for run in fixture["jobs"])))),
                         ("failure", 63, 61, 0, 2, 0))

if __name__ == "__main__":
    unittest.main()
