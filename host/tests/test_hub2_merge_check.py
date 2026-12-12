"""Hub2 merge gate from the installed CLI (intake 52f5e130). Fake gh and Hub; no network."""
import argparse
import json
import os
import subprocess
import sys
import unittest
from datetime import datetime, timezone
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
WIKI_GATE_FIXTURE = os.path.join(FIXTURES, 'merge-gate-direct-main-website-superseded.json')
CAPTURED = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixtures')
ACTIONS = 15368  # GitHub App id on every GitHub Actions check run
OTHER_APP = 42  # any other GitHub App that reports check runs


def check_run(id, name, conclusion='success', status='completed', suite=11, app=ACTIONS):
    return {'id': id, 'name': name, 'status': status, 'conclusion': conclusion, 'check_suite': {'id': suite}, 'app': {'id': app}}


def workflow_run(id, suite, workflow=10, sha=HEAD):
    return {'id': id, 'workflow_id': workflow, 'check_suite_id': suite, 'head_sha': sha}


def workflow_pages(*runs):
    return [{'workflow_runs': list(runs)}]


def captured(name):
    with open(os.path.join(CAPTURED, name), encoding='utf-8') as f:
        return json.load(f)


def replay_gh(fixture, unreadable=()):
    """Serves a captured fixture's GitHub responses to the real collector, read-only."""
    repo, sha = fixture['provenance']['repository'], fixture['provenance']['sha']
    routes = {f'repos/{repo}/commits/{sha}/check-runs': fixture['check_runs'], f'repos/{repo}/commits/{sha}/status': fixture['status'],
              f'repos/{repo}/actions/runs?head_sha={sha}&per_page=100': fixture['workflow_runs'],
              f'repos/{repo}/commits/{sha}': fixture['commit'], f'repos/{repo}': fixture['repository'],
              f'repos/{repo}/branches/main': fixture['branch'], f'repos/{repo}/compare/{sha}...{sha}': fixture['compare']}

    def runner(argv, **kw):
        out = None if any(part in argv[-1] for part in unreadable) else routes.get(argv[-1])
        return subprocess.CompletedProcess(argv, 0 if out is not None else 1, stdout=json.dumps(out or ''), stderr='')
    return runner


class FakeGh:
    def __init__(self, merged=True, runs=(('completed', 'success'),), statuses=(), compare='ahead', pulls=None, fail=(), workflows=0,
                 default_branch='main', repo_default=True, check_runs=None, workflow_runs=None, status=None):
        self.merged, self.runs, self.statuses, self.compare, self.pulls, self.fail = merged, runs, statuses, compare, pulls or [], set(fail)
        self.workflows, self.default_branch, self.repo_default = workflows, default_branch, repo_default
        self.check_runs, self.workflow_runs, self.status = check_runs, workflow_runs, status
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


WIKI, WIKI_SHA = 'DataTalksClub/website', '18aecfa5138920c8b67c0a58cf430cedb502228c'


class SupersededRunsTests(unittest.TestCase):
    """Intake bd66a140: GitHub keeps the check run of every workflow run on a commit, so
    a workflow dispatched again on the same head left its older attempt red for good.
    Executions of one workflow check are (producer app id, workflow id, check name) and
    the latest of them supersedes the older ones. Nothing else is ever left out."""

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

    def test_latest_means_the_newest_workflow_run_not_the_last_listed_check_run(self):
        e = self.checks([check_run(9, 'deploy', suite=12), check_run(3, 'deploy', 'failure', suite=13)],
                        workflow_run(102, 12), workflow_run(103, 13))
        self.assertEqual(self.state(e), ('failure', 1, 0, 0, 1, 1))

    def test_newer_pending_or_failed_execution_supersedes_an_older_success(self):
        for status, conclusion, expected in (('in_progress', None, ('pending', 1, 0, 1, 0, 1)),
                                             ('queued', None, ('pending', 1, 0, 1, 0, 1)),
                                             ('completed', 'failure', ('failure', 1, 0, 0, 1, 1)),
                                             ('completed', 'cancelled', ('failure', 1, 0, 0, 1, 1)),
                                             ('completed', 'timed_out', ('failure', 1, 0, 0, 1, 1))):
            with self.subTest(status=status, conclusion=conclusion):
                e = self.checks([check_run(1, 'deploy', suite=11), check_run(2, 'deploy', conclusion, status, suite=12)],
                                workflow_run(101, 11), workflow_run(102, 12))
                self.assertEqual(self.state(e), expected)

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
        cases = {
            'workflow runs unreadable': dict(fail={'workflow-runs'}),
            'no workflow run for the check suite': dict(),
            'workflow run of another commit': dict(workflow_runs=workflow_pages(workflow_run(101, 11, sha=MERGE), workflow_run(102, 12))),
            'check suite shared by two workflow runs': dict(workflow_runs=workflow_pages(workflow_run(101, 11), workflow_run(102, 11), workflow_run(103, 12))),
            'workflow run without a workflow id': dict(workflow_runs=workflow_pages({'id': 101, 'check_suite_id': 11, 'head_sha': HEAD}, workflow_run(102, 12))),
        }
        for name, kw in cases.items():
            with self.subTest(name):
                self.assertEqual(self.state(self.checks(runs, **kw)), ('failure', 2, 1, 0, 1, 0))
        nameless = [{'id': 1, 'name': 'deploy', 'status': 'completed', 'conclusion': 'failure'}, check_run(2, 'deploy', suite=11)]
        self.assertEqual(self.state(self.checks(nameless, workflow_run(101, 11))), ('failure', 2, 1, 0, 1, 0))

    def test_real_existing_status_is_counted_next_to_the_current_check_runs(self):
        real = captured('merge-status-real.json')['status']  # codecov reports through the legacy Statuses API
        self.assertEqual((real['state'], sorted(s['context'] for s in real['statuses'])), ('success', ['codecov/patch', 'codecov/project']))
        runs, workflow_runs = [check_run(1, 'deploy', 'failure', suite=11), check_run(2, 'deploy', suite=12)], (workflow_run(101, 11), workflow_run(102, 12))
        self.assertEqual(self.state(self.checks(runs, *workflow_runs, status=real)), ('success', 3, 3, 0, 0, 1))
        # A status context is its own producer: a same-named check run never supersedes it.
        same_named = [check_run(1, 'codecov/patch', suite=11), check_run(2, 'codecov/patch', suite=12)]
        self.assertEqual(self.state(self.checks(same_named, *workflow_runs, status=real)), ('success', 3, 3, 0, 0, 1))
        for state, expected in (('pending', ('pending', 3, 2, 1, 0, 1)), ('error', ('failure', 3, 2, 0, 1, 1)),
                                ('failure', ('failure', 3, 2, 0, 1, 1))):
            with self.subTest(state):
                changed = {**real, 'state': state, 'statuses': [{**real['statuses'][0], 'state': state}, real['statuses'][1]]}
                self.assertEqual(self.state(self.checks(runs, *workflow_runs, status=changed)), expected)

    def test_exact_head_wiki_runs_pass_once_the_superseded_executions_are_left_out(self):
        fixture = captured('merge-check-website-18aecfa5.json')
        listed = [run for page in fixture['check_runs'] for run in page['check_runs']]
        self.assertEqual((len(listed), len([run for page in fixture['workflow_runs'] for run in page['workflow_runs']]), fixture['provenance']['sha']),
                         (63, 15, WIKI_SHA))
        e = hme.collect_direct(WIKI, WIKI_SHA, runner=replay_gh(fixture), now=NOW)
        self.assertEqual((e['checks_state'], e['checks_total'], e['checks_successful'], e['checks_failed'], e['checks_superseded']),
                         ('success', 19, 19, 0, 44))
        self.assertEqual((e['merge_path'], e['merge_commit_in_main'], e['main_protected']), ('direct_main', True, False))
        self.assertNotIn('observation_error', e)
        with open(WIKI_GATE_FIXTURE, encoding='utf-8') as f:
            self.assertEqual(e, json.load(f))  # the Hub2 gate reads this fixture (hub2/tests/merge-gate-superseded.test.ts)
        # The reported blocker, replayed: without the workflow runs the same exact-head check runs count
        # the two obsolete podwiki jobs (48902802603/job/150397893613, 48903543733/job/150400478303).
        before = hme.collect_direct(WIKI, WIKI_SHA, runner=replay_gh(fixture, unreadable=('/actions/runs?',)), now=NOW)
        self.assertEqual((before['checks_state'], before['checks_total'], before['checks_successful'], before['checks_failed'], before['checks_superseded']),
                         ('failure', 63, 61, 2, 0))
        obsolete = {150397893613, 150400478303}
        self.assertEqual({run['id'] for run in listed if run['conclusion'] == 'failure'}, obsolete)
        current, _ = hme._current_runs(WIKI_SHA, fixture['check_runs'], fixture['workflow_runs'])
        self.assertTrue(obsolete.isdisjoint({run['id'] for run in current}))

    def test_cli_merge_check_sha_replays_the_exact_head_wiki_runs(self):
        # End to end through the supported command: `hub intake merge-check <id> --sha <sha>`.
        fixture = captured('merge-check-website-18aecfa5.json')
        parser = argparse.ArgumentParser()
        intake.add_commands(parser.add_subparsers(dest='cmd', required=True))
        args = parser.parse_args(['intake', 'merge-check', 'i-1', '--sha', WIKI_SHA, '--key', 'mc-wiki'])
        calls = []

        def fake(method, url, body=None):
            calls.append((method, url, body))
            return {'intake': {'id': 'i-1', 'project': WIKI}} if url.endswith('/tasks/i-1') else {'merge_gate': {'ok': True}}
        real = hme.collect_direct
        with patch.object(intake, 'request', side_effect=fake), \
                patch.object(hme, 'collect_direct', side_effect=lambda repo, sha: real(repo, sha, runner=replay_gh(fixture), now=NOW)):
            result = intake.execute(args)
        posted = [b for m, u, b in calls if m == 'POST' and u.endswith('/tasks/i-1/merge-evidence')]
        with open(WIKI_GATE_FIXTURE, encoding='utf-8') as f:
            self.assertEqual(posted, [{'key': 'mc-wiki', 'evidence': json.load(f)}])
        self.assertEqual(result, {'merge_gate': {'ok': True}})


if __name__ == '__main__':
    unittest.main()
