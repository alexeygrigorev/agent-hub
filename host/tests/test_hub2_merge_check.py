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
FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'hub2', 'tests', 'fixtures', 'merge-gate-direct-main-protected.json')


class FakeGh:
    def __init__(self, merged=True, runs=(('completed', 'success'),), statuses=(), compare='ahead', pulls=None, fail=(), workflows=0,
                 default_branch='main', repo_default=True):
        self.merged, self.runs, self.statuses, self.compare, self.pulls, self.fail = merged, runs, statuses, compare, pulls or [], set(fail)
        self.workflows, self.default_branch, self.repo_default = workflows, default_branch, repo_default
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
            out = [{'check_runs': [{'status': s, 'conclusion': c} for s, c in self.runs]}]
        elif argv[-1].endswith('/status'):
            key = 'status'
            out = {'state': 'success' if all(s == 'success' for s in self.statuses) and self.statuses else 'pending',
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


if __name__ == '__main__':
    unittest.main()
