import argparse
import io
import json
import unittest
from urllib.error import HTTPError
from unittest import mock

from agent_hub_host import intake


class IntakeDesignGateCliTests(unittest.TestCase):
    def test_create_passes_ui_and_no_ui_flags(self):
        ap = argparse.ArgumentParser()
        sub = ap.add_subparsers(dest='cmd')
        intake.add_commands(sub)

        with mock.patch.object(intake, 'request', return_value={'intake': {'id': '1'}}) as req:
            args = ap.parse_args([
                'intake', 'create',
                '--project', 'org/app',
                '--title', 'UI tweak',
                '--text', 'Update page',
                '--acceptance-criteria', 'Works',
                '--ui',
                '--key', 'k-ui-1',
            ])
            intake.execute(args)
            self.assertTrue(req.call_args[0][2]['ui'])

        with mock.patch.object(intake, 'request', return_value={'intake': {'id': '2'}}) as req:
            args = ap.parse_args([
                'intake', 'create',
                '--project', 'org/app',
                '--title', 'Backend tweak',
                '--text', 'Update worker',
                '--acceptance-criteria', 'Works',
                '--no-ui',
                '--key', 'k-ui-2',
            ])
            intake.execute(args)
            self.assertFalse(req.call_args[0][2]['ui'])

    def test_update_passes_ui_and_no_ui_flags(self):
        ap = argparse.ArgumentParser()
        sub = ap.add_subparsers(dest='cmd')
        intake.add_commands(sub)

        with mock.patch.object(intake, 'cas_update', return_value={'intake': {'id': '1'}}) as cas:
            args = ap.parse_args([
                'intake', 'update', 'abcdef12',
                '--version', '5',
                '--ui',
                '--key', 'k-upd-ui',
            ])
            intake.execute(args)
            self.assertTrue(cas.call_args[0][1]['ui'])

        with mock.patch.object(intake, 'cas_update', return_value={'intake': {'id': '1'}}) as cas:
            args = ap.parse_args([
                'intake', 'update', 'abcdef12',
                '--version', '5',
                '--no-ui',
                '--note', 'clear false ui_task',
                '--key', 'k-upd-no-ui',
            ])
            intake.execute(args)
            self.assertFalse(cas.call_args[0][1]['ui'])
            self.assertEqual(cas.call_args[0][1]['note'], 'clear false ui_task')

    def test_close_passes_changed_files(self):
        ap = argparse.ArgumentParser()
        sub = ap.add_subparsers(dest='cmd')
        intake.add_commands(sub)

        with mock.patch.object(intake, 'cas_update', return_value={'intake': {'status': 'archived'}}) as cas:
            args = ap.parse_args([
                'intake', 'close', 'abcdef12',
                '--version', '10',
                '--key', 'k-close-1',
                '--changed-file', 'templates/index.html',
                '--changed-file', 'static/app.css',
            ])
            intake.execute(args)
            payload = cas.call_args[0][1]
            self.assertEqual(payload['changed_files'], ['templates/index.html', 'static/app.css'])

    def test_design_review_required_error_formatting(self):
        body = json.dumps({'error': 'design_review_required'}).encode('utf-8')
        exc = HTTPError('https://hub.example/api/intake/tasks/1', 409, 'Conflict', {}, io.BytesIO(body))
        err = intake.http_error(exc, 'POST', {'key': 'k1', 'expected_version': 1})
        self.assertEqual(err.code, 'design_review_required')
        self.assertIn('desktop + mobile screenshots', str(err))


if __name__ == '__main__':
    unittest.main()
