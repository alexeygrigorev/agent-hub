"""Hub2 merge gate from the installed CLI (intake 52f5e130). Fake gh and Hub; no network."""
import argparse
import json
import os
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from agent_hub_host import hub2_merge_evidence as hme
from agent_hub_host import intake

HEAD = 'a1' * 20
MERGE = 'b2' * 20
MAIN = 'c3' * 20
REPO = 'org/project'
PR = f'https://github.com/{REPO}/pull/7'
NOW = lambda: datetime(2026, 11, 13, 12, 0, tzinfo=timezone.utc)
FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'hub2', 'tests', 'fixtures')
FIXTURE = os.path.join(FIXTURES, 'merge-gate-direct-main-protected.json')
REPEATED_GATE_FIXTURE = os.path.join(FIXTURES, 'merge-gate-direct-main-repeated-workflows.json')
ACTIONS = 15368  # GitHub App id on every GitHub Actions check run
OTHER_APP = 42  # any other GitHub App that reports check runs


BASE = datetime(2026, 11, 13, 12, 0, tzinfo=timezone.utc)


def at(minutes, seconds=0):
    """A GitHub timestamp this long after ``BASE``."""
    return (BASE + timedelta(minutes=minutes, seconds=seconds)).strftime('%Y-%m-%dT%H:%M:%SZ')


def check_run(id, name, conclusion='success', status='completed', suite=11, app=ACTIONS, started=None, completed=None):
    """A check run of the workflow run that owns ``suite``. Unspecified times follow the suite:
    suite N ran (N - 10) * 10 minutes after ``BASE`` and took a minute, so a higher suite number
    is a later execution whatever the listing order or the ids say."""
    offset = 10 * (suite - 10)
    started = (at(offset) if status != 'queued' else None) if started is None else started
    completed = (at(offset + 1) if status == 'completed' else None) if completed is None else completed
    return {'id': id, 'name': name, 'status': status, 'conclusion': conclusion, 'check_suite': {'id': suite}, 'app': {'id': app},
            'started_at': started, 'completed_at': completed}


def workflow_run(id, suite, workflow=10, sha=HEAD, event='push', branch='main', created=None, title='CI'):
    """The Actions run owning ``suite``, triggered a minute before its default check runs start."""
    return {'id': id, 'workflow_id': workflow, 'check_suite_id': suite, 'head_sha': sha, 'event': event, 'head_branch': branch,
            'created_at': at(10 * (suite - 10) - 1) if created is None else created, 'display_title': title}


STEPS = ('Set up job', 'Run the check', 'Complete job')


def jobs_listing(run_id, check_runs, workflow_runs, records=None, repo=REPO):
    """GitHub's jobs listing of one workflow run, every attempt: the job behind each check run of
    its check suite, on the same runner with the same steps unless ``records`` (check run id ->
    job fields) says otherwise."""
    owned = [run for run in workflow_runs if run.get('id') == run_id]
    suites = {run.get('check_suite_id') for run in owned}
    jobs = []
    for check in check_runs:
        if isinstance(check.get('check_suite'), dict) and check['check_suite'].get('id') in suites and 'id' in check:
            job = {'id': check['id'], 'run_id': run_id, 'head_sha': owned[0].get('head_sha'), 'name': check.get('name'),
                   'status': check.get('status'), 'conclusion': check.get('conclusion'),
                   'check_run_url': f'https://api.github.com/repos/{repo}/check-runs/{check["id"]}',
                   'labels': ['ubuntu-24.04'], 'steps': [{'name': step, 'number': n} for n, step in enumerate(STEPS, 1)]}
            job.update((records or {}).get(check['id'], {}))
            jobs.append(job)
    return [{'total_count': len(jobs), 'jobs': jobs}]


def workflow_pages(*runs):
    return [{'workflow_runs': list(runs)}]


REPEATED_REPO, REPEATED_SHA = 'example-org/docs', 'd4' * 20


def repeated_workflows_fixture():
    """The synthetic GitHub responses of the reported exact-head runs: four workflow families
    with fifteen executions and two stale failures, shared with the host wheel's tests."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixtures', 'merge-check-repeated-workflows.json')
    with open(path, encoding='utf-8') as fixture:
        return json.load(fixture)


def replay_gh(fixture, unreadable=()):
    """Serves synthetic GitHub responses to the real collector."""
    repo, sha = REPEATED_REPO, REPEATED_SHA
    routes = {f'repos/{repo}/commits/{sha}/check-runs': fixture['check_runs'], f'repos/{repo}/commits/{sha}/status': fixture['status'],
              f'repos/{repo}/actions/runs?head_sha={sha}&per_page=100': fixture['workflow_runs'],
              f'repos/{repo}/commits/{sha}': fixture['commit'], f'repos/{repo}': fixture['repository'],
              f'repos/{repo}/branches/main': fixture['branch'], f'repos/{repo}/compare/{sha}...{sha}': fixture['compare']}
    routes.update({f'repos/{repo}/actions/runs/{run}/jobs?filter=all&per_page=100': pages for run, pages in fixture['jobs'].items()})

    def runner(argv, **kw):
        out = None if any(part in argv[-1] for part in unreadable) else routes.get(argv[-1])
        return subprocess.CompletedProcess(argv, 0 if out is not None else 1, stdout=json.dumps(out or ''), stderr='')
    return runner


class FakeGh:
    def __init__(self, merged=True, runs=(('completed', 'success'),), statuses=(), compare='ahead', pulls=None, fail=(), workflows=0,
                 default_branch='main', repo_default=True, check_runs=None, workflow_runs=None, status=None, jobs=None):
        self.merged, self.runs, self.statuses, self.compare, self.pulls, self.fail = merged, runs, statuses, compare, pulls or [], set(fail)
        self.workflows, self.default_branch, self.repo_default = workflows, default_branch, repo_default
        self.check_runs, self.workflow_runs, self.status, self.jobs = check_runs, workflow_runs, status, jobs
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        assert argv[0] == 'gh', argv
        key, out = ' '.join(argv[1:3]), None
        if argv[1:3] == ['pr', 'view']:
            out = {'url': PR, 'baseRefName': self.default_branch, 'headRefOid': HEAD, 'mergedAt': '2026-11-13T10:00:00Z' if self.merged else None,
                   'mergeCommit': {'oid': MERGE} if self.merged else None}
        elif argv[1:3] == ['pr', 'list']:
            out = self.pulls
        elif argv[-1].endswith('/check-runs'):
            key = 'check-runs'
            out = self.check_runs if self.check_runs is not None else [{'check_runs': [{'status': s, 'conclusion': c} for s, c in self.runs]}]
        elif argv[-1].endswith('/status'):
            key = 'status'
            out = self.status if self.status is not None else {
                'state': 'success' if all(s == 'success' for s in self.statuses) and self.statuses else 'pending',
                'statuses': [{'state': s} for s in self.statuses]}
        elif argv[-1] == f'repos/{REPO}':
            key = 'repo'
            out = {'default_branch': self.default_branch} if self.repo_default else None
        elif '/branches/' in argv[-1]:
            name = argv[-1].rsplit('/branches/', 1)[-1]
            key = name
            out = {'commit': {'sha': MAIN}} if name == self.default_branch else None
        elif argv[-1].endswith('/actions/workflows'):
            key = 'workflows'
            out = {'total_count': self.workflows}
        elif '/compare/' in argv[-1]:
            key = 'compare'
            out = {'status': self.compare}
        elif '/actions/runs?' in argv[-1]:
            key = 'workflow-runs'
            out = self.workflow_runs
        elif '/jobs?' in argv[-1]:
            key = 'jobs'
            run_id = int(argv[-1].split('/actions/runs/', 1)[1].split('/', 1)[0])
            out = jobs_listing(run_id, [run for page in self.check_runs or [] for run in page['check_runs']],
                               [run for page in self.workflow_runs or [] for run in page['workflow_runs']], self.jobs)
        if key in self.fail or out is None:
            return subprocess.CompletedProcess(argv, 1, stdout='', stderr='boom')
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(out), stderr='')


class CollectTests(unittest.TestCase):
    def test_merged_green_pr_is_complete_evidence(self):
        e = hme.collect(REPO, PR, runner=FakeGh(), now=NOW)
        self.assertEqual((e['pr_url'], e['base_ref'], e['head_sha'], e['checks_head_sha'], e['checks_state']), (PR, 'main', HEAD, HEAD, 'success'))
        self.assertEqual((e['merge_commit_sha'], e['main_head_sha'], e['merge_commit_in_main']), (MERGE, MAIN, True))
        self.assertEqual((e['checks_total'], e['checks_successful'], e['checks_pending'], e['checks_failed']), (1, 1, 0, 0))
        self.assertNotIn('observation_error', e)
        self.assertEqual(e['checked_at'], '2026-11-13T12:00:00Z')

    def test_master_main_and_custom_default_branches_resolve_from_repo_metadata(self):
        for default in ('master', 'main', 'production'):
            with self.subTest(default=default):
                gh = FakeGh(default_branch=default)
                e = hme.collect(REPO, PR, runner=gh, now=NOW)
                self.assertEqual(e['default_branch'], default)
                self.assertEqual(e['base_ref'], default)
                self.assertEqual(e['main_head_sha'], MAIN)
                self.assertEqual(e['default_head_sha'], MAIN)
                self.assertTrue(e['merge_commit_in_main'])
                self.assertNotIn('observation_error', e)
                branches = [c[-1] for c in gh.calls if '/branches/' in c[-1]]
                self.assertTrue(branches, 'the default branch head must be read')
                self.assertTrue(all(b.endswith(f'/branches/{default}') for b in branches),
                                f'every branch read must target {default}: {branches}')

    def test_unreadable_repo_metadata_falls_back_to_pr_base(self):
        gh = FakeGh(default_branch='master', repo_default=False)
        e = hme.collect(REPO, PR, runner=gh, now=NOW)
        self.assertEqual(e['default_branch'], 'master')
        self.assertNotIn('observation_error', e)

    def test_undeterminable_default_branch_fails_closed(self):
        gh = FakeGh(repo_default=False, fail={'main', 'master'})
        branch, error = hme.default_branch(REPO, gh)
        self.assertEqual(branch, 'main')
        self.assertIn('could not be determined', error)
        e = hme.collect(REPO, None, runner=gh, now=NOW)
        self.assertIn('could not be determined', e['observation_error'])
        self.assertFalse(e['merge_commit_in_main'])

    def test_branch_failures_preserve_http_status_without_raw_output(self):
        private_value = 'private value from a local environment'

        def runner(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, stdout=private_value,
                                               stderr=f'gh: {private_value} (HTTP 403)')

        for evidence in (hme.collect(REPO, None, runner=runner, now=NOW),
                         hme.collect_direct(REPO, HEAD, runner=runner, now=NOW)):
            error = evidence['observation_error']
            self.assertIn('could not be determined (GitHub HTTP 403)', error)
            self.assertIn('could not be read (GitHub HTTP 403)', error)
            self.assertNotIn(private_value, error)
            self.assertFalse(evidence['merge_commit_in_main'])

    def test_merge_observation_uses_discovered_gh_executable(self):
        executable = r'C:\Program Files\GitHub CLI\gh.exe'
        fake = FakeGh(default_branch='main')

        def run(argv, **kwargs):
            self.assertEqual(argv[0], executable)
            return fake(['gh', *argv[1:]], **kwargs)

        with patch.object(hme.subprocess, 'run', side_effect=run) as runner, \
                patch('agent_hub_host.git_noninteractive.find_gh', return_value=executable):
            evidence = hme.collect(REPO, PR, runner=runner, now=NOW)
        self.assertEqual(evidence['default_head_sha'], MAIN)
        self.assertNotIn('observation_error', evidence)

    def test_missing_gh_is_visible_in_branch_errors(self):
        def runner(argv, **kwargs):
            raise FileNotFoundError('private path')

        evidence = hme.collect(REPO, None, runner=runner, now=NOW)
        self.assertIn('could not be determined (gh executable not found)', evidence['observation_error'])
        self.assertIn('could not be read (gh executable not found)', evidence['observation_error'])
        self.assertNotIn('private path', evidence['observation_error'])

    def test_default_branch_resolution_order(self):
        self.assertEqual(hme.default_branch(REPO, FakeGh(default_branch='master')), ('master', None))
        # The PR base is a last resort: live probes beat it.
        probing = FakeGh(default_branch='other', repo_default=False)
        self.assertEqual(hme.default_branch(REPO, probing, pr_base='staging'), ('staging', None))
        self.assertEqual([c[-1] for c in probing.calls if '/branches/' in c[-1]],
                         [f'repos/{REPO}/branches/main', f'repos/{REPO}/branches/master'])
    def test_merged_pr_without_any_ci_is_recorded_as_none_never_success(self):
        e = hme.collect(REPO, PR, runner=FakeGh(runs=()), now=NOW)
        self.assertEqual((e['checks_state'], e['checks_total']), ('none', 0))
        skipped = hme.collect(REPO, PR, runner=FakeGh(runs=(), workflows=3), now=NOW)
        self.assertEqual(skipped['checks_state'], 'failure', 'a repo with workflows but no checks on the head stays blocked')
        unknown = hme.collect(REPO, PR, runner=FakeGh(runs=(), fail={'workflows'}), now=NOW)
        self.assertIn('workflows', unknown['observation_error'])

    def test_red_pending_unmerged_and_diverged_are_failures(self):
        self.assertEqual(hme.collect(REPO, PR, runner=FakeGh(runs=(('completed', 'failure'),)))['checks_state'], 'failure')
        self.assertEqual(hme.collect(REPO, PR, runner=FakeGh(runs=(('in_progress', None),)))['checks_state'], 'pending')
        open_pr = hme.collect(REPO, PR, runner=FakeGh(merged=False, runs=()))
        self.assertEqual((open_pr['merged_at'], open_pr['merge_commit_in_main'], open_pr['checks_state']), (None, False, 'failure'))
        self.assertFalse(hme.collect(REPO, PR, runner=FakeGh(compare='diverged'))['merge_commit_in_main'])

    def test_unreadable_github_is_named_not_guessed(self):
        e = hme.collect(REPO, PR, runner=FakeGh(fail={'check-runs', 'compare'}))
        self.assertIn('checks could not be read', e['observation_error'])
        self.assertIn('ancestry', e['observation_error'])
        self.assertFalse(e['merge_commit_in_main'])
        none = hme.collect(REPO, None, runner=FakeGh())
        self.assertIn('pass --pr', none['observation_error'])
        self.assertEqual(hme.collect('not a repo', PR)['repository'], 'unknown/unknown')

    def test_pr_discovery_prefers_newest_cited_pr_of_the_project_then_salvaged_branch(self):
        events = [{'body': {'note': f'old https://github.com/{REPO}/pull/3'}},
                  {'body': {'evidence': {'acceptance': [{'proof': 'https://github.com/other/repo/pull/9'}]}}},
                  {'body': {'note': f'merged https://github.com/{REPO}/pull/4 and done'}}]
        self.assertEqual(hme.find_pr(REPO, events, runner=FakeGh()), f'https://github.com/{REPO}/pull/4')
        salvaged = [{'body': {'evidence': {'git_salvage': {'branch': 'hub/intake-abc'}}}}]
        gh = FakeGh(pulls=[{'url': f'https://github.com/{REPO}/pull/11', 'mergedAt': None}, {'url': PR, 'mergedAt': '2026-11-13T10:00:00Z'}])
        self.assertEqual(hme.find_pr(REPO, salvaged, runner=gh), PR)
        self.assertIn('hub/intake-abc', gh.calls[0])
        self.assertIsNone(hme.find_pr(REPO, [], runner=FakeGh()))


class CliTests(unittest.TestCase):
    def parse(self, *argv):
        parser = argparse.ArgumentParser()
        intake.add_commands(parser.add_subparsers(dest='cmd', required=True))
        return parser.parse_args(['intake', *argv])

    def test_hub2_merge_check_posts_canonical_evidence_and_returns_merge_state(self):
        calls = []

        def fake(method, path, payload=None, **kw):
            calls.append((method, path, payload))
            if path.endswith('/merge-state'):
                return {'merge_gate': {'ok': True}}
            if '/history' in path:
                return {'events': [{'seq': 1, 'body': {'note': 'PR ' + PR}}], 'next': None}
            if method == 'GET':
                return {'intake': {'id': 'i-1', 'project': REPO}, 'task': {'id': 'i-1'}}
            return {'appended': True}
        with patch.object(intake, 'request', side_effect=fake), \
                patch.object(hme, 'collect', return_value={'kind': 'merge_gate', 'repository': REPO}) as collect:
            result = intake.execute(self.parse('merge-check', 'i-1', '--key', 'mc-1'))
        collect.assert_called_once_with(REPO, PR)
        self.assertEqual(result, {'merge_gate': {'ok': True}})
        post = [c for c in calls if c[0] == 'POST']
        self.assertEqual(post, [('POST', '/api/intake/tasks/i-1/merge-evidence', {'key': 'mc-1', 'evidence': {'kind': 'merge_gate', 'repository': REPO}})])

    def test_dry_run_and_explicit_pr_do_not_post(self):
        with patch.object(intake, 'request', return_value={'intake': {'id': 'i-1', 'project': REPO}}) as request, \
                patch.object(hme, 'collect', return_value={'kind': 'merge_gate'}) as collect:
            result = intake.execute(self.parse('merge-check', 'i-1', '--pr', '7', '--dry-run'))
        collect.assert_called_once_with(REPO, '7')
        self.assertTrue(result['dry_run'])
        self.assertEqual([c.args[0] for c in request.call_args_list], ['GET'])

    def test_pr_url_of_another_repository_is_collected_against_that_repository(self):
        other = 'https://github.com/org/site/pull/1'
        with patch.object(intake, 'request', return_value={'intake': {'id': 'i-1', 'project': REPO}}), \
                patch.object(hme, 'collect', return_value={'kind': 'merge_gate'}) as collect:
            intake.execute(self.parse('merge-check', 'i-1', '--pr', other, '--dry-run'))
        collect.assert_called_once_with('org/site', other)
        with patch.object(intake, 'request', return_value={'intake': {'id': 'i-1', 'project': REPO}}):
            with self.assertRaises(intake.IntakeInputError):
                intake.execute(self.parse('merge-check', 'i-1', '--pr', 'https://example.com/pull/1', '--dry-run'))

    def test_merge_state_and_reevaluate_routes(self):
        with patch.object(intake, 'request', return_value={}) as request:
            intake.execute(self.parse('merge-state', 'i-1'))
            intake.execute(self.parse('reevaluate', 'i-1', '--reason', 'PR merged', '--key', 'r-1'))
        self.assertEqual(request.call_args_list[0].args, ('GET', '/api/intake/tasks/i-1/merge-state'))
        self.assertEqual(request.call_args_list[1].args, ('POST', '/api/intake/tasks/i-1/reevaluate', {'key': 'r-1', 'reason': 'PR merged'}))


class DirectMainTests(unittest.TestCase):
    class Gh(FakeGh):
        def __init__(self, protected=False, branch_ok=True, **kw):
            super().__init__(**kw)
            self.protected, self.branch_ok = protected, branch_ok

        def __call__(self, argv, **kw):
            if argv[-1].endswith(f'/commits/{HEAD}'):
                self.calls.append(argv)
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({'sha': HEAD, 'commit': {'committer': {'date': '2026-12-01T00:00:00Z'}}}), stderr='')
            if argv[-1].endswith('/branches/main'):
                self.calls.append(argv)
                if not self.branch_ok:
                    return subprocess.CompletedProcess(argv, 1, stdout='', stderr='boom')
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({'commit': {'sha': MAIN}, 'protected': self.protected}), stderr='')
            return super().__call__(argv, **kw)

    def test_exact_sha_on_unprotected_main_is_direct_evidence_without_pr(self):
        e = hme.collect_direct(REPO, HEAD, runner=self.Gh(), now=NOW)
        self.assertEqual((e['merge_path'], e['head_sha'], e['checks_head_sha'], e['merge_commit_sha'], e['main_protected']), ('direct_main', HEAD, HEAD, HEAD, False))
        self.assertEqual((e['checks_state'], e['merge_commit_in_main']), ('success', True))
        self.assertNotIn('pr_url', e); self.assertNotIn('observation_error', e)

    def test_protected_main_diverged_and_red_checks_are_recorded_honestly(self):
        self.assertTrue(hme.collect_direct(REPO, HEAD, runner=self.Gh(protected=True))['main_protected'])
        self.assertFalse(hme.collect_direct(REPO, HEAD, runner=self.Gh(compare='diverged'))['merge_commit_in_main'])
        self.assertEqual(hme.collect_direct(REPO, HEAD, runner=self.Gh(runs=(('completed', 'failure'),)))['checks_state'], 'failure')
        self.assertEqual(hme.collect_direct(REPO, HEAD, runner=self.Gh(runs=()))['checks_state'], 'failure')
        self.assertIn('full commit SHA', hme.collect_direct(REPO, 'abc123')['observation_error'])

    def test_protected_main_green_ancestor_is_complete_direct_evidence(self):
        # ff6ba8d3 (t4013u): protection is recorded but never an observation failure.
        # The shared fixture is checked by the Hub2 gate (hub2/tests/merge-gate-direct-main.test.ts).
        e = hme.collect_direct(REPO, HEAD, runner=self.Gh(protected=True), now=NOW)
        with open(FIXTURE, encoding='utf-8') as f:
            self.assertEqual(e, json.load(f))
        self.assertEqual((e['main_protected'], e['checks_state'], e['merge_commit_in_main']), (True, 'success', True))
        self.assertEqual((e['checks_total'], e['checks_successful'], e['checks_pending'], e['checks_failed']), (1, 1, 0, 0))
        self.assertNotIn('observation_error', e); self.assertNotIn('pr_url', e)

    def test_protected_main_fail_closed_observations(self):
        cases = {
            'red checks': (dict(runs=(('completed', 'failure'),)), lambda e: e['checks_state'] == 'failure' and e['checks_failed'] == 1),
            'pending checks': (dict(runs=(('in_progress', None),)), lambda e: e['checks_state'] == 'pending' and e['checks_pending'] == 1),
            'pending status': (dict(statuses=('pending',)), lambda e: e['checks_state'] == 'pending'),
            'no checks': (dict(runs=()), lambda e: e['checks_state'] == 'failure' and e['checks_total'] == 0),
            'checks unreadable': (dict(fail={'check-runs'}), lambda e: 'checks could not be read' in e['observation_error']),
            'sha not on main': (dict(compare='diverged'), lambda e: e['merge_commit_in_main'] is False),
            'sha behind main only': (dict(compare='behind'), lambda e: e['merge_commit_in_main'] is False),
            'ancestry unreadable': (dict(fail={'compare'}), lambda e: 'ancestry' in e['observation_error'] and not e['merge_commit_in_main']),
            'main unreadable': (dict(branch_ok=False), lambda e: 'could not be read' in e['observation_error'] and not e['merge_commit_in_main']),
        }
        for name, (kw, failed) in cases.items():
            with self.subTest(name):
                e = hme.collect_direct(REPO, HEAD, runner=self.Gh(protected=True, **kw), now=NOW)
                self.assertTrue(e['main_protected'])
                self.assertTrue(failed(e), e)
        e = hme.collect_direct(REPO, 'abc123', runner=self.Gh(protected=True), now=NOW)
        self.assertIn('full commit SHA', e['observation_error'])

    def test_cli_merge_check_sha_on_protected_main_records_green_direct_evidence(self):
        # End to end through the CLI collector: `hub intake merge-check <id> --sha <sha>`.
        parser = argparse.ArgumentParser()
        intake.add_commands(parser.add_subparsers(dest='cmd', required=True))
        args = parser.parse_args(['intake', 'merge-check', 'i-1', '--sha', HEAD, '--key', 'mc-1'])
        calls = []

        def fake(method, url, body=None):
            calls.append((method, url, body))
            return {'intake': {'id': 'i-1', 'project': REPO}} if url.endswith('/tasks/i-1') else {'merge_gate': {'ok': True}}
        real = hme.collect_direct
        with patch.object(intake, 'request', side_effect=fake), \
                patch.object(hme, 'collect_direct', side_effect=lambda repo, sha: real(repo, sha, runner=self.Gh(protected=True), now=NOW)):
            result = intake.execute(args)
        posted = [b for m, u, b in calls if m == 'POST' and u.endswith('/tasks/i-1/merge-evidence')]
        self.assertEqual(len(posted), 1)
        with open(FIXTURE, encoding='utf-8') as f:
            self.assertEqual(posted[0], {'key': 'mc-1', 'evidence': json.load(f)})
        self.assertEqual(result, {'merge_gate': {'ok': True}})

    def test_cli_with_sha_and_no_pr_uses_direct_path_and_keeps_dry_run(self):
        parser = argparse.ArgumentParser()
        intake.add_commands(parser.add_subparsers(dest='cmd', required=True))
        args = parser.parse_args(['intake', 'merge-check', 'i-1', '--sha', HEAD, '--dry-run'])
        with patch.object(intake, 'request', return_value={'intake': {'id': 'i-1', 'project': REPO}}), \
                patch.object(hme, 'collect_direct', return_value={'kind': 'merge_gate'}) as direct, \
                patch.object(hme, 'collect') as pr:
            result = intake.execute(args)
        direct.assert_called_once_with(REPO, HEAD)
        pr.assert_not_called()
        self.assertTrue(result['dry_run'])

    def test_short_sha_is_resolved_to_the_full_sha_against_the_repo(self):
        short = HEAD[:8]

        def runner(argv, **kw):
            if argv[-1].endswith('/commits/' + short):
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(
                    {'sha': HEAD, 'commit': {'committer': {'date': '2026-12-01T00:00:00Z'}}}), stderr='')
            return self.Gh()(argv, **kw)
        e = hme.collect_direct(REPO, short, runner=runner, now=NOW)
        self.assertEqual(e['head_sha'], HEAD)
        self.assertEqual(e['merge_commit_sha'], HEAD)
        self.assertEqual(e['checks_state'], 'success')
        self.assertNotIn('observation_error', e)

    def test_unresolvable_short_sha_is_a_failed_observation(self):
        e = hme.collect_direct(REPO, HEAD[:8], runner=self.Gh(), now=NOW)
        self.assertIn('could not be resolved', e['observation_error'])
        self.assertEqual(e['head_sha'], '')


class DirectMainRecheckTests(unittest.TestCase):
    """Follow-up of 9bcb59c5 (PocketShell intakes 5a97fea9, 3f796940): exact-SHA direct-main
    evidence must survive the verifier's re-check, and gh's UTF-8 JSON must decode on Windows."""
    DIRECT = {'kind': 'merge_gate', 'merge_path': 'direct_main', 'repository': REPO, 'head_sha': HEAD.upper()}

    def parse(self, *argv):
        parser = argparse.ArgumentParser()
        intake.add_commands(parser.add_subparsers(dest='cmd', required=True))
        return parser.parse_args(['intake', *argv])

    def test_gh_json_is_decoded_as_utf8_not_the_ansi_code_page(self):
        # Bytes cp1252 cannot decode (0x8d, 0x81 inside U+2014/U+0441) in a commit message.
        payload = json.dumps({'sha': HEAD, 'commit': {'message': 'fix — сборка ✓'}}, ensure_ascii=False)
        child = f'import sys; sys.stdout.buffer.write({payload.encode("utf-8")!r})'
        seen = {}

        def runner(argv, **kw):
            seen.update(kw)
            kw.pop('env', None)
            return subprocess.run([sys.executable, '-c', child], **kw)
        self.assertEqual(hme._gh(runner, ['api', 'x'])['commit']['message'], 'fix — сборка ✓')
        self.assertEqual((seen['encoding'], seen['errors']), ('utf-8', 'replace'))

    def test_newest_direct_main_observation_is_found_unless_a_newer_pr_observation_exists(self):
        pr_obs = {'body': {'evidence': {'kind': 'merge_gate', 'repository': REPO, 'pr_url': PR}}}
        no_pr = {'body': {'evidence': {'kind': 'merge_gate', 'repository': REPO, 'observation_error': 'no pull request'}}}
        direct = {'body': {'evidence': self.DIRECT}}
        self.assertEqual(hme.recorded_direct_main([pr_obs, direct, no_pr]), (REPO, HEAD))
        self.assertIsNone(hme.recorded_direct_main([direct, pr_obs]))
        self.assertIsNone(hme.recorded_direct_main([no_pr, {'body': {'note': PR}}]))
        self.assertIsNone(hme.recorded_direct_main([{'body': {'evidence': {**self.DIRECT, 'head_sha': '288b5e0'}}}]))

    def test_recheck_without_pr_or_sha_reobserves_the_recorded_direct_sha(self):
        calls = []

        def fake(method, path, payload=None, **kw):
            calls.append((method, path, payload))
            if path.endswith('/merge-state'):
                return {'merge_gate': {'ok': True}}
            if '/history' in path:
                return {'events': [{'seq': 1, 'body': {'note': 'pushed straight to main, no PR'}},
                                   {'seq': 2, 'body': {'evidence': self.DIRECT}}], 'next': None}
            return {'intake': {'id': 'i-1', 'project': REPO}, 'task': {'id': 'i-1'}}
        with patch.object(intake, 'request', side_effect=fake),                 patch.object(hme, 'collect_direct', return_value={'kind': 'merge_gate', 'merge_path': 'direct_main'}) as direct,                 patch.object(hme, 'collect') as pr, patch.object(hme, 'find_pr') as find:
            intake.execute(self.parse('merge-check', 'i-1', '--key', 'verify-1'))
        direct.assert_called_once_with(REPO, HEAD)
        pr.assert_not_called(); find.assert_not_called()
        self.assertIn(('POST', '/api/intake/tasks/i-1/merge-evidence', {'key': 'verify-1', 'evidence': {'kind': 'merge_gate', 'merge_path': 'direct_main'}}), calls)

    def test_pr_intakes_keep_the_pr_path(self):
        def fake(method, path, payload=None, **kw):
            if '/history' in path:
                return {'events': [{'seq': 1, 'body': {'note': 'PR ' + PR}}], 'next': None}
            return {'intake': {'id': 'i-1', 'project': REPO}}
        with patch.object(intake, 'request', side_effect=fake),                 patch.object(hme, 'collect_direct') as direct, patch.object(hme, 'collect', return_value={'kind': 'merge_gate'}) as pr:
            intake.execute(self.parse('merge-check', 'i-1', '--dry-run'))
        pr.assert_called_once_with(REPO, PR)
        direct.assert_not_called()

    def test_bare_merge_check_discovers_a_cited_landed_commit(self):
        sha = 'd' * 40

        def fake(method, path, payload=None, **kw):
            if path.endswith('/merge-state'):
                return {'merge_gate': {'ok': True}}
            if '/history' in path:
                return {'events': [{'seq': 1, 'body': {'note': 'DONE: landed ' + sha + ' with green CI'}}], 'next': None}
            if method == 'GET':
                return {'intake': {'id': 'i-1', 'project': REPO}, 'task': {'id': 'i-1'}}
            return {'appended': True}
        with patch.object(intake, 'request', side_effect=fake),                 patch.object(hme, 'collect', return_value={'kind': 'merge_gate'}) as pr,                 patch.object(hme, 'collect_direct', return_value={'kind': 'merge_gate', 'merge_path': 'direct_main'}) as direct,                 patch.object(hme, 'discover_landed_commit', return_value=sha) as discover:
            intake.execute(self.parse('merge-check', 'i-1', '--key', 'disc-1'))
        discover.assert_called_once_with(REPO, [{'seq': 1, 'body': {'note': 'DONE: landed ' + sha + ' with green CI'}}], intake_id='i-1')
        direct.assert_called_once_with(REPO, sha)
        pr.assert_not_called()


class DiscoveryTests(unittest.TestCase):
    SHA_A = 'd' * 40
    SHA_B = 'e' * 40

    def events(self, *bodies):
        return [{'seq': n + 1, 'body': body} for n, body in enumerate(bodies)]

    def runner(self, landed):
        def run(argv, **kw):
            last = argv[-1]
            if last == f'repos/{REPO}':
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({'default_branch': 'main'}), stderr='')
            if last == f'repos/{REPO}/branches/main':
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({'commit': {'sha': MAIN}}), stderr='')
            if '/compare/' in last:
                status = 'ahead' if any(last.startswith(f'repos/{REPO}/compare/{sha}') for sha in landed) else 'diverged'
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({'status': status}), stderr='')
            raise AssertionError(last)
        return run

    def test_cited_commits_are_newest_first_and_skip_merge_observations(self):
        events = self.events(
            {'note': 'pushed ' + self.SHA_A},
            {'evidence': {'kind': 'merge_gate', 'head_sha': self.SHA_B}},
            {'evidence': {'kind': 'session_finished', 'summary': 'done',
                          'acceptance': [{'status': 'met', 'proof': 'commit ' + self.SHA_B + ' CI green'}]}},
        )
        self.assertEqual(hme.cited_commits(events), [self.SHA_B, self.SHA_A])

    def test_observed_shas_cover_recorded_heads_and_merges(self):
        events = self.events({'evidence': {'kind': 'merge_gate', 'head_sha': self.SHA_A, 'merge_commit_sha': self.SHA_B}})
        self.assertEqual(hme.observed_shas(events), {self.SHA_A, self.SHA_B})

    def test_find_landed_commit_returns_the_first_landed_sha(self):
        run = self.runner({self.SHA_B})
        self.assertEqual(hme.find_landed_commit(REPO, [self.SHA_A, self.SHA_B], run), self.SHA_B)
        self.assertIsNone(hme.find_landed_commit(REPO, [self.SHA_A], run))
        self.assertIsNone(hme.find_landed_commit(REPO, [], run))

    def test_discover_skips_already_evidenced_shas(self):
        events = self.events(
            {'evidence': {'kind': 'merge_gate', 'head_sha': self.SHA_B, 'merge_commit_sha': self.SHA_B}},
            {'note': 'DONE: landed ' + self.SHA_A + ' and ' + self.SHA_B},
        )
        self.assertEqual(hme.discover_landed_commit(REPO, events, self.runner({self.SHA_A, self.SHA_B})), self.SHA_A)
        self.assertIsNone(hme.discover_landed_commit(REPO, events, self.runner({self.SHA_B})))
        self.assertIsNone(hme.discover_landed_commit(REPO, [], self.runner({self.SHA_A})))
        self.assertIsNone(hme.discover_landed_commit('not a repo', events, self.runner({self.SHA_A})))

    def trailer_runner(self, commits, landed=None):
        """gh stub: default branch main plus a newest-first commit listing."""
        def run(argv, **kw):
            last = argv[-1]
            if last == f'repos/{REPO}':
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({'default_branch': 'main'}), stderr='')
            if last == f'repos/{REPO}/branches/main':
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({'commit': {'sha': MAIN}}), stderr='')
            if last.startswith(f'repos/{REPO}/commits?'):
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps([
                    {'sha': sha, 'commit': {'message': message}} for sha, message in commits]), stderr='')
            if '/compare/' in last:
                ok = landed is None or any(last.startswith(f'repos/{REPO}/compare/{sha}') for sha in landed)
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({'status': 'ahead' if ok else 'diverged'}), stderr='')
            raise AssertionError(last)
        return run

    def test_trailer_search_finds_the_newest_citing_main_commit(self):
        iid = '77c4d069-318c-45c5-86bb-4c9605cd4a4a'
        commits = [
            ('f' * 40, 'docs: tweak wording'),
            (self.SHA_A, 'fix: close the loop\n\nHub-Task: ' + iid),
            (self.SHA_B, 'fix: earlier attempt\n\nCloses hub:' + iid),
        ]
        self.assertEqual(hme.trailer_landed_commit(REPO, iid, self.trailer_runner(commits)), self.SHA_A)
        self.assertEqual(
            hme.discover_landed_commit(REPO, self.events({'note': 'no SHA here'}), self.trailer_runner(commits), intake_id=iid),
            self.SHA_A)

    def test_trailer_search_ignores_case_and_bare_uuid(self):
        iid = '77C4D069-318C-45C5-86BB-4C9605CD4A4A'
        commits = [(self.SHA_B, 'fix: probe\n\ncloses ' + iid.lower())]
        self.assertEqual(hme.trailer_landed_commit(REPO, iid, self.trailer_runner(commits)), self.SHA_B)

    def test_trailer_search_needs_github_and_a_valid_intake(self):
        iid = '77c4d069-318c-45c5-86bb-4c9605cd4a4a'
        run = self.trailer_runner([(self.SHA_A, 'fix\n\nHub-Task: ' + iid)])
        self.assertIsNone(hme.trailer_landed_commit('not a repo', iid, run))
        self.assertIsNone(hme.trailer_landed_commit(REPO, 'not-an-id', run))
        self.assertIsNone(hme.trailer_landed_commit(REPO, iid, self.trailer_runner([])))
        self.assertIsNone(hme.trailer_landed_commit(REPO, iid, self.trailer_runner([(self.SHA_A, 'fix: unrelated')])))
        # Without the intake ID only SHA citations are discovered: a
        # trailer-only commit stays invisible, as before.
        events = self.events({'note': 'pushed straight to main, no SHA written'})
        self.assertIsNone(hme.discover_landed_commit(REPO, events, self.trailer_runner(
            [(self.SHA_A, 'fix\n\nHub-Task: ' + iid)])))

    def test_cited_sha_discovery_wins_over_trailer_search(self):
        iid = '77c4d069-318c-45c5-86bb-4c9605cd4a4a'
        events = self.events({'note': 'DONE: landed ' + self.SHA_B + ' with green CI'})
        commits = [(self.SHA_A, 'fix\n\nHub-Task: ' + iid)]
        run = self.trailer_runner(commits, landed={self.SHA_B})
        self.assertEqual(hme.discover_landed_commit(REPO, events, run, intake_id=iid), self.SHA_B)

    def test_long_commit_messages_keep_their_intake_trailer(self):
        trailer = 'Hub-Task: 77c4d069-318c-45c5-86bb-4c9605cd4a4a'
        long_message = 'fix: ' + 'x' * 2000 + '\n\n' + trailer + '\n'
        kept = hme.commit_message_for_evidence(long_message)
        self.assertLessEqual(len(kept), 1000)
        self.assertIn(trailer, kept)
        self.assertIn('fix:', kept)
        short = 'fix: one line\n\n' + trailer + '\n'
        self.assertEqual(hme.commit_message_for_evidence(short), short.strip())


class CrossRepoOverrideTests(unittest.TestCase):
    def test_explicit_sha_reads_commit_checks_and_main_in_the_override_repository(self):
        parser = argparse.ArgumentParser()
        intake.add_commands(parser.add_subparsers(dest='cmd', required=True))
        args = parser.parse_args(['intake', 'merge-check', 'i-1', '--repo', REPEATED_REPO,
                                  '--sha', REPEATED_SHA, '--dry-run'])
        # The fixture serves only the content repository. A request to the
        # intake project for any part of the proof fails the observation.
        runner = replay_gh(repeated_workflows_fixture())
        collect = hme.collect_direct
        with patch.object(intake, 'request', return_value={'intake': {'id': 'i-1', 'project': REPO}}), \
                patch.object(hme, 'collect_direct', side_effect=lambda repo, sha: collect(repo, sha, runner=runner, now=NOW)):
            evidence = intake.execute(args)['evidence']
        self.assertEqual(evidence['repository'], REPEATED_REPO)
        self.assertEqual(evidence['checks_head_sha'], REPEATED_SHA)
        self.assertEqual(evidence['checks_state'], 'success')
        self.assertEqual(evidence['main_head_sha'], REPEATED_SHA)
        self.assertTrue(evidence['merge_commit_in_main'])
        self.assertNotIn('observation_error', evidence)

    def test_repo_override_names_a_cross_repo_push(self):
        def fake(method, path, payload=None, **kw):
            if '/history' in path:
                return {'events': [], 'next': None}
            return {'intake': {'id': 'i-1', 'project': REPO}}
        parser = argparse.ArgumentParser()
        intake.add_commands(parser.add_subparsers(dest='cmd', required=True))
        args = parser.parse_args(['intake', 'merge-check', 'i-1', '--repo', 'org/other', '--dry-run'])
        with patch.object(intake, 'request', side_effect=fake), \
                patch.object(intake, '_hub2_bare_target', return_value=None) as bare, \
                patch.object(hme, 'collect', return_value={'kind': 'merge_gate'}) as collect, \
                patch.object(hme, 'collect_direct') as direct:
            result = intake.execute(args)
        bare.assert_called_once_with('org/other', [], intake_id='i-1')
        collect.assert_called_once_with('org/other', None)
        direct.assert_not_called()
        self.assertTrue(result['dry_run'])


class SupersededRunsTests(unittest.TestCase):
    """Intake bd66a140: GitHub keeps the check run of every workflow run on a commit, so
    a workflow dispatched again on the same head left its older attempt red for good.
    A workflow check is (producer app id, workflow id, head branch, check
    name): the trigger event never identifies it. An execution of it is left out
    only when one from another run began after it completed and ran the same
    thing (across events the run title is not compared). Nothing else is ever
    left out."""

    def checks(self, runs, *workflow_runs, **kw):
        kw.setdefault('workflow_runs', workflow_pages(*workflow_runs) if workflow_runs else None)
        return hme._checks(REPO, HEAD, FakeGh(check_runs=[{'check_runs': runs}], **kw))

    def state(self, e):
        return (e['checks_state'], e['checks_total'], e['checks_successful'], e['checks_pending'], e['checks_failed'], e['checks_superseded'])

    def test_older_failed_executions_are_superseded_by_the_latest_success(self):
        # Content Sync dispatched three times on one head: the podwiki sync failed twice, then passed.
        runs = [check_run(1, 'sync (dtc-podwiki, DataTalksClub/podwiki)', 'failure', suite=11), check_run(2, 'sync (dtc-content, DataTalksClub/content)', suite=11),
                check_run(3, 'sync (dtc-podwiki, DataTalksClub/podwiki)', 'failure', suite=12), check_run(4, 'sync (dtc-content, DataTalksClub/content)', suite=12),
                check_run(5, 'sync (dtc-podwiki, DataTalksClub/podwiki)', suite=13), check_run(6, 'sync (dtc-content, DataTalksClub/content)', suite=13)]
        workflow_runs = (workflow_run(103, 13), workflow_run(101, 11), workflow_run(102, 12))  # in no particular order
        self.assertEqual(self.state(self.checks(runs, *workflow_runs)), ('success', 2, 2, 0, 0, 4))
        self.assertEqual(self.state(self.checks(runs[::-1], *workflow_runs[::-1])), ('success', 2, 2, 0, 0, 4))
        # The pull request path counts the same way.
        e = hme.collect(REPO, PR, runner=FakeGh(check_runs=[{'check_runs': runs}], workflow_runs=workflow_pages(*workflow_runs)), now=NOW)
        self.assertEqual((e['checks_state'], e['checks_total'], e['checks_failed'], e['checks_superseded']), ('success', 2, 0, 4))

    def test_latest_is_the_execution_that_started_last_not_the_largest_run_id(self):
        # Run 101 was dispatched first and run 102 later; then run 101 was re-run after 102 had
        # finished, and GitHub lists that attempt alone. It is the latest execution, whatever its state.
        for conclusion, status, expected in (('failure', 'completed', ('failure', 1, 0, 0, 1, 1)),
                                             # Not completed yet: nothing shows what it ran, so the older success counts beside it.
                                             ('in_progress', 'in_progress', ('pending', 2, 1, 1, 0, 0)),
                                             ('success', 'completed', ('success', 1, 1, 0, 0, 1))):
            with self.subTest(status=status, conclusion=conclusion):
                rerun = check_run(11, 'deploy', conclusion, status, suite=11, started=at(40), completed=at(41) if status == 'completed' else None)
                for runs in ([check_run(9, 'deploy', suite=12), rerun], [rerun, check_run(9, 'deploy', suite=12)]):
                    e = self.checks(runs, workflow_run(101, 11), workflow_run(102, 12))
                    self.assertEqual(self.state(e), expected)
        # Within one trigger the later run wins whatever the check run ids and the listing order say.
        e = self.checks([check_run(9, 'deploy', suite=12), check_run(3, 'deploy', 'failure', suite=13)],
                        workflow_run(102, 12), workflow_run(103, 13))
        self.assertEqual(self.state(e), ('failure', 1, 0, 0, 1, 1))

    def test_newer_pending_or_failed_execution_blocks_an_older_success(self):
        # A newer pending execution blocks: the older success counts next to it until it completes.
        for status, conclusion, expected in (('in_progress', None, ('pending', 2, 1, 1, 0, 0)),
                                             ('queued', None, ('pending', 2, 1, 1, 0, 0)),
                                             ('completed', 'failure', ('failure', 1, 0, 0, 1, 1)),
                                             ('completed', 'cancelled', ('failure', 1, 0, 0, 1, 1)),
                                             ('completed', 'timed_out', ('failure', 1, 0, 0, 1, 1)),
                                             ('completed', 'action_required', ('failure', 1, 0, 0, 1, 1))):
            with self.subTest(status=status, conclusion=conclusion):
                e = self.checks([check_run(1, 'deploy', suite=11), check_run(2, 'deploy', conclusion, status, suite=12)],
                                workflow_run(101, 11), workflow_run(102, 12))
                self.assertEqual(self.state(e), expected)
        # A queued execution has not started: it counts from the start of its run.
        queued = {key: value for key, value in check_run(2, 'deploy', None, 'queued', suite=12).items() if key != 'started_at'}
        e = self.checks([check_run(1, 'deploy', suite=11), queued], workflow_run(101, 11), workflow_run(102, 12))
        self.assertEqual(self.state(e), ('pending', 2, 1, 1, 0, 0))

    def test_an_execution_that_has_not_completed_is_never_superseded(self):
        # A pending execution of an older run is a pending check next to the newer success.
        for status in ('in_progress', 'queued'):
            with self.subTest(status=status):
                e = self.checks([check_run(1, 'deploy', None, status, suite=11), check_run(2, 'deploy', suite=12)],
                                workflow_run(101, 11), workflow_run(102, 12))
                self.assertEqual(self.state(e), ('pending', 2, 1, 1, 0, 0))
        # Even next to a completion time, when GitHub still reports a state that has not completed.
        stamped = {**check_run(1, 'deploy', None, 'in_progress', suite=11), 'completed_at': at(11)}
        e = self.checks([stamped, check_run(2, 'deploy', suite=12)], workflow_run(101, 11), workflow_run(102, 12))
        self.assertEqual(self.state(e), ('pending', 2, 1, 1, 0, 0))

    def test_overlapping_or_untimed_executions_both_count(self):
        first, later = workflow_run(101, 11), workflow_run(102, 12)
        red, green = check_run(1, 'deploy', 'failure', suite=11), check_run(2, 'deploy', suite=12)
        cases = {
            # The newer run began before the older execution completed: which of them applies is not tellable.
            'overlapping executions': ([{**red, 'completed_at': at(25)}, green], (first, later)),
            'the same second': ([{**red, 'completed_at': at(20)}, {**green, 'started_at': at(20)}], (first, later)),
            'an unreadable completion time': ([{**red, 'completed_at': 'yesterday'}, green], (first, later)),
            'no completion time': ([{k: v for k, v in red.items() if k != 'completed_at'}, green], (first, later)),
            'a newer run whose trigger time is unreadable': ([red, green], (first, workflow_run(102, 12, created=''))),
        }
        for name, (listed, workflow_runs) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.state(self.checks(listed, *workflow_runs)), ('failure', 2, 1, 0, 1, 0))

    def test_a_failed_push_is_superseded_by_a_later_green_dispatch(self):
        # Intake 9a03d59a (ac111817): the Hub 2 production deploy failed in the
        # push run and passed in a later workflow_dispatch run on the same head
        # SHA. The trigger event never identifies the check, so the green
        # dispatch supersedes the red push. Only a different branch (or an
        # unverifiable owner) keeps the executions apart.
        red, green = check_run(1, 'deploy', 'failure', suite=11), check_run(2, 'deploy', suite=12)
        superseded = ('success', 1, 1, 0, 0, 1)
        self.assertEqual(self.state(self.checks([red, green], workflow_run(101, 11),
                                                workflow_run(102, 12, event='workflow_dispatch'))), superseded)
        self.assertEqual(self.state(self.checks([red, green], workflow_run(101, 11),
                                                workflow_run(102, 12, event=None))), superseded)
        counted = ('failure', 2, 1, 0, 1, 0)
        for name, later in {
            'the same commit on another branch': workflow_run(102, 12, branch='release'),
            'a run without its branch': workflow_run(102, 12, branch=[]),
        }.items():
            with self.subTest(name):
                self.assertEqual(self.state(self.checks([red, green], workflow_run(101, 11), later)), counted)
        # The reported blocker: a content sync dispatched again supersedes the failed dispatches before it.
        dispatches = (workflow_run(101, 11, event='workflow_dispatch'), workflow_run(102, 12, event='workflow_dispatch'))
        self.assertEqual(self.state(self.checks([red, green], *dispatches)), superseded)

    def test_push_failure_superseded_by_dispatch_success_despite_run_titles(self):
        # Regression for ac111817: a push names its run with the commit message
        # while a dispatch names it with the workflow name, so the recorded
        # titles can never match. Across events only the job name, runner and
        # steps are compared, and the identical deploy job supersedes.
        red = check_run(1, 'deploy', 'failure', suite=11)
        green = check_run(2, 'deploy', suite=12)
        push = workflow_run(101, 11, event='push', title='fix(deploy): accept prior Hub slot base_url in service_exchange_rollback_safe')
        dispatch = workflow_run(102, 12, event='workflow_dispatch', title='Hub 2 production')
        self.assertEqual(self.state(self.checks([red, green], push, dispatch)), ('success', 1, 1, 0, 0, 1))
        # Within one event the title still keeps differently-named runs apart.
        titled = (workflow_run(101, 11, event='workflow_dispatch', title='Verify linux'),
                  workflow_run(102, 12, event='workflow_dispatch', title='Verify windows'))
        linux, windows = check_run(1, 'Verify', 'failure', suite=11), check_run(2, 'Verify', suite=12)
        self.assertEqual(self.state(self.checks([linux, windows], *titled)), ('failure', 2, 1, 0, 1, 0))

    def test_distinct_same_name_checks_are_never_superseded(self):
        cases = {
            'the same job name in two workflows': (
                [check_run(1, 'deploy', suite=11), check_run(2, 'deploy', 'failure', suite=12)],
                (workflow_run(101, 11, 10), workflow_run(102, 12, 11)), ('failure', 2, 1, 0, 1, 0)),
            # Which of two same-name jobs of one run a later run re-executed is not tellable.
            'distinct jobs of one workflow run': (
                [check_run(1, 'deploy', suite=11), check_run(2, 'deploy', 'failure', suite=11), check_run(3, 'deploy', suite=12)],
                (workflow_run(101, 11), workflow_run(102, 12)), ('failure', 3, 2, 0, 1, 0)),
            'the same name from two producers': (
                [check_run(1, 'deploy', suite=11), check_run(2, 'deploy', 'failure', suite=12, app=OTHER_APP)],
                (workflow_run(101, 11), workflow_run(102, 12)), ('failure', 2, 1, 0, 1, 0)),
        }
        for name, (runs, workflow_runs, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.state(self.checks(runs, *workflow_runs)), expected)

    def test_without_a_verifiable_workflow_every_check_run_counts(self):
        runs = [check_run(1, 'deploy', 'failure', suite=11), check_run(2, 'deploy', suite=12)]
        counted = ('failure', 2, 1, 0, 1, 0)
        cases = {
            'workflow runs unreadable': dict(fail={'workflow-runs'}),
            'no workflow run for the check suite': dict(),
            'workflow run of another commit': dict(workflow_runs=workflow_pages(workflow_run(101, 11, sha=MERGE), workflow_run(102, 12))),
            'check suite shared by two workflow runs': dict(workflow_runs=workflow_pages(workflow_run(101, 11), workflow_run(102, 11), workflow_run(103, 12))),
            'workflow run without a workflow id': dict(workflow_runs=workflow_pages(
                *[{key: value for key, value in workflow_run(run, suite).items() if key != 'workflow_id'} for run, suite in ((101, 11), (102, 12))])),
            'both workflow runs without a branch': dict(workflow_runs=workflow_pages(workflow_run(101, 11, branch=[]), workflow_run(102, 12, branch=[]))),
            'a second run of the red check suite without a readable start': dict(
                workflow_runs=workflow_pages(workflow_run(999, 11, created=''), workflow_run(101, 11), workflow_run(102, 12))),
            'the same, listed after the readable run': dict(
                workflow_runs=workflow_pages(workflow_run(101, 11), workflow_run(999, 11, created=''), workflow_run(102, 12))),
        }
        for name, kw in cases.items():
            with self.subTest(name):
                self.assertEqual(self.state(self.checks(runs, **kw)), counted)
        bare = {'id': 1, 'name': 'deploy', 'status': 'completed', 'conclusion': 'failure'}
        # A check run without its check suite is nobody's execution of a workflow check.
        self.assertEqual(self.state(self.checks([bare, check_run(2, 'deploy', suite=11)], workflow_run(101, 11))), counted)
        # So are check runs without their producer app, whatever runs they belong to.
        appless = [{**run, 'app': None} for run in runs]
        self.assertEqual(self.state(self.checks(appless, workflow_run(101, 11), workflow_run(102, 12))), counted)
        # A check name that is not a string is not compared at all.
        odd = {**check_run(1, 'deploy', 'failure', suite=11), 'name': ['deploy']}
        self.assertEqual(self.state(self.checks([odd, check_run(2, 'deploy', suite=12)], workflow_run(101, 11), workflow_run(102, 12))), counted)

    def test_dispatches_that_ran_something_else_are_never_superseded(self):
        # The verifier's case: two workflow_dispatch runs of one workflow, producer, branch and SHA,
        # each with a single job displayed as Verify. The first dispatch selected Linux and failed;
        # the second selected Windows and passed after it. The inputs are not recorded, so the
        # Windows run does not show that it re-executed the Linux check: both count.
        dispatches = (workflow_run(101, 11, event='workflow_dispatch'), workflow_run(102, 12, event='workflow_dispatch'))
        linux, windows = check_run(1, 'Verify', 'failure', suite=11), check_run(2, 'Verify', suite=12)
        cases = {
            'Linux then Windows': {1: {'labels': ['ubuntu-latest']}, 2: {'labels': ['windows-latest']}},
            'the same runner, other steps': {2: {'steps': [{'name': 'Set up job'}, {'name': 'Run the Windows check'}, {'name': 'Complete job'}]}},
            'the same runner, fewer steps': {2: {'steps': [{'name': 'Set up job'}, {'name': 'Complete job'}]}},
            'an extra runner label': {2: {'labels': ['ubuntu-24.04', 'gpu']}},
        }
        for name, records in cases.items():
            with self.subTest(name):
                self.assertEqual(self.state(self.checks([linux, windows], *dispatches, jobs=records)), ('failure', 2, 1, 0, 1, 0))
        # A run-name that shows the inputs tells the dispatches apart as well.
        titled = (workflow_run(101, 11, event='workflow_dispatch', title='Verify linux'),
                  workflow_run(102, 12, event='workflow_dispatch', title='Verify windows'))
        self.assertEqual(self.state(self.checks([linux, windows], *titled)), ('failure', 2, 1, 0, 1, 0))
        # The other order of the same dispatches: the newer Linux failure counts, and so does the Windows success.
        self.assertEqual(self.state(self.checks([check_run(1, 'Verify', suite=11), check_run(2, 'Verify', 'failure', suite=12)], *dispatches,
                                                jobs={1: {'labels': ['windows-latest']}})), ('failure', 2, 1, 0, 1, 0))
        # The same job on the same runner with the same steps is the same check executed again.
        self.assertEqual(self.state(self.checks([linux, windows], *dispatches, jobs={1: {'labels': ['windows-latest']}, 2: {'labels': ['windows-latest']}})),
                         ('success', 1, 1, 0, 0, 1))
        self.assertEqual(self.state(self.checks([linux, windows], *dispatches, jobs={2: {'labels': ['ubuntu-24.04'], 'runner_name': 'other'}})),
                         ('success', 1, 1, 0, 0, 1))
        # Linux failed, Windows passed, then Linux passed: only the Linux failure is replaced.
        third = check_run(3, 'Verify', suite=13)
        runs = (*dispatches, workflow_run(103, 13, event='workflow_dispatch'))
        records = {1: {'labels': ['ubuntu-latest']}, 2: {'labels': ['windows-latest']}, 3: {'labels': ['ubuntu-latest']}}
        self.assertEqual(self.state(self.checks([linux, windows, third], *runs, jobs=records)), ('success', 2, 2, 0, 0, 1))

    def test_an_unreadable_or_incomplete_job_record_supersedes_nothing(self):
        runs, workflow_runs = [check_run(1, 'deploy', 'failure', suite=11), check_run(2, 'deploy', suite=12)], (workflow_run(101, 11), workflow_run(102, 12))
        counted = ('failure', 2, 1, 0, 1, 0)
        self.assertEqual(self.state(self.checks(runs, *workflow_runs)), ('success', 1, 1, 0, 0, 1))
        self.assertEqual(self.state(self.checks(runs, *workflow_runs, fail={'jobs'})), counted)
        cases = {
            'no job behind the check run': {1: {'check_run_url': 'https://api.github.com/repos/org/project/check-runs/77'}},
            'a job without its check run': {2: {'check_run_url': None}},
            'a job of another run': {1: {'run_id': 102}},
            'a job of another commit': {2: {'head_sha': MERGE}},
            'a job under another name': {1: {'name': 'deploy (old)'}},
            'a job without runner labels': {1: {'labels': None}},
            'both jobs without runner labels': {1: {'labels': None}, 2: {'labels': None}},
            'a runner label that is not text': {2: {'labels': [7]}},
            'a job without its steps': {2: {'steps': None}},
            'both jobs without their steps': {1: {'steps': None}, 2: {'steps': None}},
            'a step without its name': {1: {'steps': [{'number': 1}]}},
            # A job that failed before its first step, then one skipped by its job-level if: neither ran anything.
            'a failure without steps, then a skip without steps': {1: {'steps': []}, 2: {'steps': [], 'labels': ['ubuntu-24.04']}},
            'a later execution without steps': {2: {'steps': []}},
        }
        for name, records in cases.items():
            with self.subTest(name):
                self.assertEqual(self.state(self.checks(runs, *workflow_runs, jobs=records)), counted)
        with self.subTest('a run without its title'):
            self.assertEqual(self.state(self.checks(runs, workflow_run(101, 11, title=None), workflow_run(102, 12, title=None))), counted)
        with self.subTest('a check run claimed by two jobs'):
            pages = jobs_listing(101, runs, list(workflow_runs))
            twice = [{'jobs': pages[0]['jobs'] * 2}]
            current, superseded = hme._current_runs(HEAD, [{'check_runs': runs}], workflow_pages(*workflow_runs),
                                                    lambda run: twice if run == 101 else jobs_listing(run, runs, list(workflow_runs)))
            self.assertEqual((len(current), superseded), (2, 0))

    def test_legacy_commit_status_is_counted_next_to_the_current_check_runs(self):
        # A combined status as the Statuses API reports it: codecov's two contexts.
        status = {'state': 'success', 'statuses': [
            {'context': 'codecov/patch', 'state': 'success'},
            {'context': 'codecov/project', 'state': 'success'},
        ]}
        runs, workflow_runs = [check_run(1, 'deploy', 'failure', suite=11), check_run(2, 'deploy', suite=12)], (workflow_run(101, 11), workflow_run(102, 12))
        self.assertEqual(self.state(self.checks(runs, *workflow_runs, status=status)), ('success', 3, 3, 0, 0, 1))
        # A status context is its own producer: a same-named check run never supersedes it.
        same_named = [check_run(1, 'codecov/patch', suite=11), check_run(2, 'codecov/patch', suite=12)]
        self.assertEqual(self.state(self.checks(same_named, *workflow_runs, status=status)), ('success', 3, 3, 0, 0, 1))
        for state, expected in (('pending', ('pending', 3, 2, 1, 0, 1)), ('error', ('failure', 3, 2, 0, 1, 1)),
                                ('failure', ('failure', 3, 2, 0, 1, 1))):
            with self.subTest(state):
                changed = {**status, 'state': state, 'statuses': [{**status['statuses'][0], 'state': state}, status['statuses'][1]]}
                self.assertEqual(self.state(self.checks(runs, *workflow_runs, status=changed)), expected)

    def test_exact_head_passes_once_the_superseded_executions_are_left_out(self):
        fixture = repeated_workflows_fixture()
        listed = [run for page in fixture['check_runs'] for run in page['check_runs']]
        self.assertEqual((len(listed), sum(len(page['workflow_runs']) for page in fixture['workflow_runs'])), (63, 15))
        e = hme.collect_direct(REPEATED_REPO, REPEATED_SHA, runner=replay_gh(fixture), now=NOW)
        self.assertEqual((e['checks_state'], e['checks_total'], e['checks_successful'], e['checks_failed'], e['checks_superseded']),
                         ('success', 19, 19, 0, 44))
        self.assertEqual((e['merge_path'], e['merge_commit_in_main'], e['main_protected']), ('direct_main', True, False))
        self.assertNotIn('observation_error', e)
        with open(REPEATED_GATE_FIXTURE, encoding='utf-8') as f:
            self.assertEqual(e, json.load(f))  # the Hub2 gate reads this fixture (hub2/tests/merge-gate-superseded.test.ts)
        # The reported blocker, replayed: without the workflow runs the same exact-head check runs
        # count the two stale failures of the first two executions.
        before = hme.collect_direct(REPEATED_REPO, REPEATED_SHA, runner=replay_gh(fixture, unreadable=('/actions/runs?',)), now=NOW)
        self.assertEqual((before['checks_state'], before['checks_total'], before['checks_successful'], before['checks_failed'], before['checks_superseded']),
                         ('failure', 63, 61, 2, 0))
        obsolete = {1, 5}
        self.assertEqual({run['id'] for run in listed if run['conclusion'] == 'failure'}, obsolete)
        current, _ = hme._current_runs(REPEATED_SHA, fixture['check_runs'], fixture['workflow_runs'],
                                       lambda run: fixture['jobs'].get(str(run)))
        self.assertTrue(obsolete.isdisjoint({run['id'] for run in current}))
        # Without the job records nothing shows what the executions ran: every check run counts.
        nojobs = hme.collect_direct(REPEATED_REPO, REPEATED_SHA, runner=replay_gh(fixture, unreadable=('/jobs?',)), now=NOW)
        self.assertEqual((nojobs['checks_state'], nojobs['checks_total'], nojobs['checks_failed'], nojobs['checks_superseded']),
                         ('failure', 63, 2, 0))

    def test_cli_merge_check_sha_uses_the_exact_head_workflows(self):
        # End to end through the supported command: `hub intake merge-check <id> --sha <sha>`.
        fixture = repeated_workflows_fixture()
        parser = argparse.ArgumentParser()
        intake.add_commands(parser.add_subparsers(dest='cmd', required=True))
        args = parser.parse_args(['intake', 'merge-check', 'i-1', '--sha', REPEATED_SHA, '--key', 'mc-repeated'])
        calls = []

        def fake(method, url, body=None):
            calls.append((method, url, body))
            return {'intake': {'id': 'i-1', 'project': REPEATED_REPO}} if url.endswith('/tasks/i-1') else {'merge_gate': {'ok': True}}
        real = hme.collect_direct
        with patch.object(intake, 'request', side_effect=fake), \
                patch.object(hme, 'collect_direct', side_effect=lambda repo, sha: real(repo, sha, runner=replay_gh(fixture), now=NOW)):
            result = intake.execute(args)
        posted = [b for m, u, b in calls if m == 'POST' and u.endswith('/tasks/i-1/merge-evidence')]
        with open(REPEATED_GATE_FIXTURE, encoding='utf-8') as f:
            self.assertEqual(posted, [{'key': 'mc-repeated', 'evidence': json.load(f)}])
        self.assertEqual(result, {'merge_gate': {'ok': True}})

if __name__ == '__main__':
    unittest.main()
