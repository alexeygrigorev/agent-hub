"""`hub models`: model map listing, resolution and the one-command update."""
import argparse
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_hub_host import models_cli


def parse(*argv):
    parser = argparse.ArgumentParser()
    models_cli.add_commands(parser.add_subparsers(dest='cmd'))
    return parser.parse_args(['models', *argv])


SOL = {'family': 'sol', 'latest_model': 'gpt-6.2-sol', 'engine': 'codex', 'status': 'active', 'routable': True}
TERRA = {'family': 'terra', 'latest_model': 'gpt-6.1-terra', 'engine': 'codex', 'status': 'active', 'routable': False}


class ModelsCli(unittest.TestCase):
    def run_cli(self, *argv, response):
        with mock.patch.object(models_cli.intake, 'request', return_value=response) as request:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                models_cli.main(parse(*argv))
        return request, out.getvalue()

    def test_bare_command_lists_the_map_as_a_table(self):
        request, out = self.run_cli(response={'version': 3, 'families': [SOL, TERRA]})
        request.assert_called_once_with('GET', '/api/model-map')
        lines = out.splitlines()
        self.assertEqual(lines[0], 'model map version 3')
        self.assertIn('gpt-6.2-sol', lines[2])
        self.assertNotIn('no enabled policy route', lines[2])
        self.assertTrue(lines[3].endswith('(no enabled policy route)'))

    def test_set_latest_is_one_put_with_only_the_model(self):
        request, out = self.run_cli('set-latest', 'Sol', 'gpt-6.3-sol', response={'version': 4, 'family': dict(SOL, latest_model='gpt-6.3-sol')})
        request.assert_called_once_with('PUT', '/api/model-map/sol', {'latest_model': 'gpt-6.3-sol'})
        self.assertIn('gpt-6.3-sol', out)

    def test_set_latest_passes_optional_fields_for_a_new_family(self):
        request, _ = self.run_cli('set-latest', 'nova', 'gpt-7-nova', '--engine', 'codex', '--alias', 'Nv', '--status', 'disabled',
                                  '--note', 'preview', response={'version': 5, 'family': dict(SOL, family='nova')})
        request.assert_called_once_with('PUT', '/api/model-map/nova', {
            'latest_model': 'gpt-7-nova', 'engine': 'codex', 'status': 'disabled', 'note': 'preview', 'aliases': ['nv']})

    def test_resolve_names_the_model_and_warns_about_a_stale_id(self):
        request, out = self.run_cli('resolve', 'fable', response={
            'name': 'fable', 'resolved': True, 'model': 'claude-fable-5-2', 'engine': 'claude', 'status': 'active'})
        request.assert_called_once_with('GET', '/api/model-map/resolve?name=fable')
        self.assertEqual(out.strip(), 'fable -> claude-fable-5-2 (claude, active)')
        _, out = self.run_cli('resolve', 'gpt-6.3-sol', response={
            'name': 'gpt-6.3-sol', 'resolved': False, 'model': 'gpt-6.3-sol', 'warning': 'not_latest_model',
            'family': 'sol', 'latest_model': 'gpt-6.2-sol'})
        self.assertIn('the latest is gpt-6.2-sol', out)
        _, out = self.run_cli('resolve', 'custom/model', response={'name': 'custom/model', 'resolved': False, 'model': 'custom/model'})
        self.assertIn('used as an exact model id', out)

    def test_json_flag_prints_the_raw_response_before_or_after_the_subcommand(self):
        response = {'version': 3, 'families': [SOL]}
        for argv in (('--json',), ('--json', 'list'), ('list', '--json')):
            _, out = self.run_cli(*argv, response=response)
            self.assertEqual(json.loads(out), response)
        request, out = self.run_cli('show', 'sol', response={'version': 3, 'family': SOL})
        request.assert_called_once_with('GET', '/api/model-map/sol')
        self.assertTrue(out.startswith('sol '))


if __name__ == '__main__':
    unittest.main()
