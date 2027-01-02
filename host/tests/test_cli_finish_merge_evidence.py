"""Post-finish auto-close: `hub sessions finish` records merge evidence itself.

Fake Hub; collector functions are stubbed (no gh, no network). Covered by the
legacy-cli CI shards via the test_cli* selector.
"""
import argparse
import unittest
from unittest.mock import patch

import test_hub2_merge_check as merge_fixtures
from agent_hub_host import hub2_merge_evidence as hme
from agent_hub_host import intake
from agent_hub_host import session_control as C

REPO = 'org/project'
SHA = 'd' * 40
PR = f'https://github.com/{REPO}/pull/7'
SID = '11111111-1111-4111-8111-111111111111'
IID = '22222222-2222-4222-8222-222222222222'
DIRECT = {'kind': 'merge_gate', 'merge_path': 'direct_main', 'repository': REPO, 'head_sha': SHA}
STATE = {'merge_gate': {'ok': True}}


def show(provenance=None, project=REPO):
    shown = {'intake': {'id': IID, 'project': project}, 'task': {'id': IID}}
    if provenance is not None:
        shown['intake']['provenance'] = provenance
    return shown


class ZeroCiDirectMainTests(unittest.TestCase):
    def collect(self, **kw):
        fx = merge_fixtures
        return hme.collect_direct(fx.REPO, fx.HEAD, runner=fx.DirectMainTests.Gh(runs=(), **kw), now=fx.NOW)

    def test_unprotected_main_of_a_repository_without_workflows_is_none_never_success(self):
        e = self.collect()
        self.assertEqual((e['checks_state'], e['checks_total'], e['main_protected'], e['merge_commit_in_main']),
                         ('none', 0, False, True))
        self.assertNotIn('observation_error', e)

    def test_zero_checks_stay_failed_with_workflows_protection_or_unreadable_github(self):
        for name, kw in {'workflows exist': {'workflows': 2}, 'protected main': {'protected': True},
                         'workflows unreadable': {'fail': {'workflows'}}, 'main unreadable': {'branch_ok': False}}.items():
            with self.subTest(name):
                self.assertEqual(self.collect(**kw)['checks_state'], 'failure')
        self.assertIn('workflows', self.collect(fail={'workflows'})['observation_error'])


class BareTargetTests(unittest.TestCase):
    def test_recorded_direct_sha_wins_over_pr_and_discovery(self):
        events = [{'seq': 2, 'body': {'evidence': DIRECT}},
                  {'seq': 1, 'body': {'note': 'PR ' + PR}}]
        with patch.object(hme, 'discover_landed_commit') as discover:
            self.assertEqual(intake._hub2_bare_target(REPO, events), ('direct', REPO, SHA))
            discover.assert_not_called()

    def test_pr_collected_when_no_recorded_direct_sha(self):
        events = [{'seq': 1, 'body': {'note': 'PR ' + PR}}]
        with patch.object(hme, 'discover_landed_commit') as discover:
            self.assertEqual(intake._hub2_bare_target(REPO, events), ('pr', REPO, PR))
            discover.assert_not_called()

    def test_landed_cited_commit_discovered_last(self):
        events = [{'seq': 1, 'body': {'note': 'DONE: landed ' + SHA}}]
        with patch.object(hme, 'find_pr', return_value=None), \
                patch.object(hme, 'discover_landed_commit', return_value=SHA):
            self.assertEqual(intake._hub2_bare_target(REPO, events), ('direct', REPO, SHA))

    def test_nothing_collectable_is_none(self):
        with patch.object(hme, 'find_pr', return_value=None), \
                patch.object(hme, 'discover_landed_commit', return_value=None) as discover:
            self.assertIsNone(intake._hub2_bare_target(REPO, [{'seq': 1, 'body': {'note': 'no refs'}}]))
            discover.assert_called_once()

    def test_bare_target_threads_the_intake_id_into_trailer_discovery(self):
        events = [{'seq': 1, 'body': {'note': 'pushed straight to main, no SHA written'}}]
        with patch.object(hme, 'find_pr', return_value=None), \
                patch.object(hme, 'discover_landed_commit', return_value=SHA) as discover:
            self.assertEqual(intake._hub2_bare_target(REPO, events, intake_id=IID), ('direct', REPO, SHA))
            discover.assert_called_once_with(REPO, events, intake_id=IID)


class RecordFinishMergeEvidenceTests(unittest.TestCase):
    def run_hook(self, shown, events=None, discover=None):
        calls = []

        def fake(method, path, payload=None, **kw):
            calls.append((method, path, payload))
            if '/history' in path:
                return {'events': events or [], 'next': None}
            if path.endswith('/merge-state'):
                return STATE
            if method == 'GET':
                return shown
            return {'appended': True}
        with patch.object(intake, 'request', side_effect=fake), \
                patch.object(hme, 'discover_landed_commit', return_value=discover), \
                patch.object(hme, 'collect_direct', return_value=dict(DIRECT)) as collect_direct, \
                patch.object(hme, 'collect', return_value={'kind': 'merge_gate'}) as collect:
            result = intake.record_finish_merge_evidence(IID, SID)
        return result, calls, collect_direct, collect

    def test_legacy_shape_records_nothing(self):
        result, calls, direct, pr = self.run_hook({'task': {'id': IID}})
        self.assertIsNone(result)
        self.assertEqual([c[0] for c in calls], ['GET'])
        direct.assert_not_called(); pr.assert_not_called()

    def test_non_code_intake_records_nothing(self):
        result, calls, direct, pr = self.run_hook(show({'code_task': False}))
        self.assertIsNone(result)
        self.assertEqual([c[0] for c in calls], ['GET'])

    def test_code_intake_without_provenance_flag_is_recorded(self):
        events = [{'seq': 1, 'body': {'note': 'PR ' + PR}}]
        result, calls, direct, pr = self.run_hook(show(), events)
        self.assertEqual(result, STATE)
        pr.assert_called_once_with(REPO, PR)

    def test_nothing_found_posts_no_evidence(self):
        result, calls, direct, pr = self.run_hook(show())
        self.assertIsNone(result)
        self.assertEqual([c[0] for c in calls], ['GET', 'GET'])
        direct.assert_not_called(); pr.assert_not_called()

    def test_discovered_landed_commit_is_collected_and_posted(self):
        events = [{'seq': 1, 'body': {'note': 'DONE: landed ' + SHA}}]
        result, calls, direct, pr = self.run_hook(show({'code_task': True}), events, discover=SHA)
        self.assertEqual(result, STATE)
        direct.assert_called_once_with(REPO, SHA)
        pr.assert_not_called()
        posts = [c for c in calls if c[0] == 'POST']
        self.assertEqual(len(posts), 1)
        self.assertTrue(posts[0][1].endswith('/merge-evidence'))
        self.assertTrue(posts[0][2]['key'].startswith('finish-merge-' + SID + '-'))
        self.assertEqual(posts[0][2]['evidence'], DIRECT)

    def test_recorded_direct_sha_is_reobserved(self):
        events = [{'seq': 2, 'body': {'evidence': DIRECT}},
                  {'seq': 1, 'body': {'note': 'PR ' + PR}}]
        result, calls, direct, pr = self.run_hook(show(), events)
        self.assertEqual(result, STATE)
        direct.assert_called_once_with(REPO, SHA)
        pr.assert_not_called()

    def test_transport_failure_is_none_not_raise(self):
        with patch.object(intake, 'request', side_effect=RuntimeError('boom')):
            self.assertIsNone(intake.record_finish_merge_evidence(IID, SID))


class FinishCommandTests(unittest.TestCase):
    def parse(self, content='{"kind":"session_finished","session_id":"%s","summary":"s","acceptance":[{"status":"met","proof":"p"}]}' % SID):
        import json
        import tempfile
        from pathlib import Path
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / 'claim.json'
        path.write_text(content)
        parser = argparse.ArgumentParser()
        C.add_commands(parser.add_subparsers(dest='cmd', required=True))
        return parser.parse_args(['sessions', 'finish', SID, '--intake-task-id', IID,
                                  '--key', 'finished-x', '--file', str(path)])

    def test_auto_record_failure_still_posts_finish_claim(self):
        with patch('agent_hub_host.intake.record_finish_merge_evidence', side_effect=RuntimeError('boom')), \
                patch.object(C, 'request', return_value={'appended': True}) as request:
            self.assertEqual(C.execute(self.parse()), {'appended': True})
        request.assert_called_once_with('POST', '/api/intakes/' + IID + '/finished',
                                        {'kind': 'session_finished', 'session_id': SID, 'summary': 's',
                                         'acceptance': [{'status': 'met', 'proof': 'p'}], 'key': 'finished-x'})

    def test_recorded_merge_state_is_attached_to_finish_result(self):
        with patch('agent_hub_host.intake.record_finish_merge_evidence', return_value=STATE), \
                patch.object(C, 'request', return_value={'appended': True}) as request:
            self.assertEqual(C.execute(self.parse()), {'appended': True, 'merge_evidence': STATE})
        request.assert_called_once()


if __name__ == '__main__':
    unittest.main()
