import json
import subprocess
import unittest
from datetime import datetime, timezone
from pathlib import Path

from agent_hub_host.merge_evidence import _checks, collect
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


def check_run(id, name, conclusion="success", status="completed", suite=11, app=ACTIONS):
    return {"id": id, "name": name, "status": status, "conclusion": conclusion, "check_suite": {"id": suite}, "app": {"id": app}}


def workflow_run(id, suite, workflow=10):
    return {"id": id, "workflow_id": workflow, "check_suite_id": suite, "head_sha": HEAD}


def state(e):
    return (e["checks_state"], e["checks_total"], e["checks_successful"], e["checks_pending"], e["checks_failed"], e["checks_superseded"])


class SupersededRunsTests(unittest.TestCase):
    """Intake bd66a140, the same rule as the zipapp CLI (host/agent_hub_host/hub2_merge_evidence.py):
    GitHub keeps the check run of every workflow run on a commit, so a workflow dispatched
    again on the same head left its older attempt red for good. Executions of one workflow
    check are (producer app id, workflow id, check name) and the latest of them supersedes
    the older ones. Nothing else is ever left out."""

    def checks(self, runs, *workflow_runs, **kw):
        routes = {f"repos/{REPO}/commits/{HEAD}/check-runs": [{"check_runs": runs}],
                  f"repos/{REPO}/commits/{HEAD}/status": kw.pop("status", {"state": "pending", "statuses": []})}
        if workflow_runs:
            routes[RUNS] = [{"workflow_runs": list(workflow_runs)}]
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

    def test_newer_pending_or_failed_execution_supersedes_an_older_success(self):
        for status, conclusion, expected in (("in_progress", None, ("pending", 1, 0, 1, 0, 1)),
                                             ("completed", "failure", ("failure", 1, 0, 0, 1, 1)),
                                             ("completed", "cancelled", ("failure", 1, 0, 0, 1, 1))):
            with self.subTest(status=status, conclusion=conclusion):
                e = self.checks([check_run(1, "deploy", suite=11), check_run(2, "deploy", conclusion, status, suite=12)],
                                workflow_run(101, 11), workflow_run(102, 12))
                self.assertEqual(state(e), expected)

    def test_distinct_same_name_checks_are_never_superseded(self):
        cases = {
            "the same job name in two workflows": (
                [check_run(1, "deploy", suite=11), check_run(2, "deploy", "failure", suite=12)],
                (workflow_run(101, 11, 10), workflow_run(102, 12, 11)), ("failure", 2, 1, 0, 1, 0)),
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
        runs = [check_run(1, "deploy", "failure", suite=11), check_run(2, "deploy", suite=12)]
        for name, kw in {"workflow runs unreadable": dict(fail=(RUNS,)), "no workflow run for the check suite": dict()}.items():
            with self.subTest(name):
                self.assertEqual(state(self.checks(runs, *runs[:0], **kw)), ("failure", 2, 1, 0, 1, 0))

    def test_real_existing_status_is_counted_next_to_the_current_check_runs(self):
        root = Path(__file__).resolve().parents[3]
        real = json.loads((root / "host/tests/fixtures/merge-status-real.json").read_text(encoding="utf-8"))["status"]
        runs = [check_run(1, "deploy", "failure", suite=11), check_run(2, "deploy", suite=12)]
        workflow_runs = (workflow_run(101, 11), workflow_run(102, 12))
        self.assertEqual(state(self.checks(runs, *workflow_runs, status=real)), ("success", 3, 3, 0, 0, 1))
        for state_name, expected in (("error", ("failure", 3, 2, 0, 1, 1)), ("pending", ("pending", 3, 2, 1, 0, 1))):
            with self.subTest(state_name):
                changed = {**real, "state": state_name, "statuses": [{**real["statuses"][0], "state": state_name}, real["statuses"][1]]}
                self.assertEqual(state(self.checks(runs, *workflow_runs, status=changed)), expected)

    def test_exact_head_wiki_runs_count_exactly_as_the_zipapp_cli(self):
        root = Path(__file__).resolve().parents[3]
        captured = json.loads((root / "host/tests/fixtures/merge-check-website-18aecfa5.json").read_text(encoding="utf-8"))
        repo, sha = captured["provenance"]["repository"], captured["provenance"]["sha"]
        self.assertEqual((repo, len([r for p in captured["check_runs"] for r in p["check_runs"]])), ("DataTalksClub/website", 63))
        routes = {f"repos/{repo}/commits/{sha}/check-runs": captured["check_runs"], f"repos/{repo}/commits/{sha}/status": captured["status"],
                  f"repos/{repo}/actions/runs?head_sha={sha}&per_page=100": captured["workflow_runs"]}
        e = _checks(repo, sha, "/repo", serving(routes))
        self.assertEqual(state(e), ("success", 19, 19, 0, 0, 44))
        # The evidence the zipapp CLI produced from the same capture, which the Hub2 gate accepts.
        gate = json.loads((root / "hub2/tests/fixtures/merge-gate-direct-main-website-superseded.json").read_text(encoding="utf-8"))
        self.assertEqual({k: e[k] for k in ("checks_state", "checks_total", "checks_successful", "checks_pending", "checks_failed", "checks_superseded")},
                         {k: gate[k] for k in ("checks_state", "checks_total", "checks_successful", "checks_pending", "checks_failed", "checks_superseded")})
        # Without the workflow runs every one of the 63 check runs counts, the two obsolete podwiki jobs included.
        self.assertEqual(state(_checks(repo, sha, "/repo", serving(routes, fail=(f"repos/{repo}/actions/runs?head_sha={sha}&per_page=100",)))),
                         ("failure", 63, 61, 0, 2, 0))


if __name__ == "__main__":
    unittest.main()
