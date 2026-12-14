"""Offline PGX lifecycle tests. No host configuration, network or Docker access."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[3] / 'scripts'
spec = importlib.util.spec_from_file_location('policy_helper', SCRIPTS / 'apply-model-policy.py')
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)
ROWS = json.loads(policy.DEFAULT_CONFIG.read_text())['candidates']
PGX = next(row for row in ROWS if row['engine'] == 'pgx')
OTHER = next(row for row in ROWS if row['engine'] == 'go')


class PolicyTest(unittest.TestCase):
    def update(self, mode, responses):
        with mock.patch.object(policy, 'request', side_effect=responses) as request:
            self.request = request
            return policy.update_pgx(SimpleNamespace(action='pgx-' + mode, url='unused'), 'unused')

    def test_conflict_rebuilds_first_registration_from_the_new_snapshot(self):
        changed = dict(OTHER, enabled=False)
        self.update('up', [
            (200, {'version': 30, 'candidates': [OTHER]}),
            (409, {'error': 'model_policy_version_conflict'}),
            (200, {'version': 31, 'candidates': [changed]}),
            (200, {'version': 32, 'candidates': [changed, PGX]}),
        ])
        writes = [call.args[3] for call in self.request.call_args_list if call.args[2] == 'PUT']
        self.assertEqual(writes, [{'expected_version': 30, 'candidates': [OTHER, PGX]},
                                  {'expected_version': 31, 'candidates': [changed, PGX]}])

    def test_absence_and_repeated_disable_do_not_write(self):
        for rows in ([OTHER], [OTHER, dict(PGX, enabled=False)]):
            self.update('down', [(200, {'version': 30, 'candidates': rows})])
            self.assertEqual(self.request.call_count, 1)

    def test_enable_restores_weight_and_disable_only_toggles_pgx(self):
        disabled = dict(PGX, weight=1, enabled=False)
        for mode, before, after in [('up', disabled, PGX), ('down', PGX, dict(PGX, enabled=False))]:
            self.update(mode, [(200, {'version': 1, 'candidates': [before, OTHER]}),
                               (200, {'version': 2, 'candidates': [after, OTHER]})])
            self.assertEqual(self.request.call_args.args[3], {'expected_version': 1, 'candidates': [after, OTHER]})

    def test_mismatched_live_id_or_route_never_writes_in_either_direction(self):
        for mode in ('up', 'down'):
            for row in (dict(OTHER, id=PGX['id']), dict(OTHER, model=PGX['model']), dict(PGX, id='alias')):
                with self.assertRaisesRegex(policy.Problem, 'pgx_identity_mismatch'):
                    self.update(mode, [(200, {'version': 1, 'candidates': [row]})])
                self.assertEqual(self.request.call_count, 1)

    def test_only_version_conflicts_retry(self):
        for failure in [(409, {'error': 'model_policy_version_exhausted'}), (500, {}), policy.Problem('http_outcome_unknown')]:
            with self.assertRaises(policy.Problem):
                self.update('up', [(200, {'version': 1, 'candidates': [OTHER]}), failure])
            self.assertEqual(self.request.call_count, 2)


class ScriptTest(unittest.TestCase):
    def run_script(self, mode, failure=''):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            for name, content in [('aplexer/config.toml', ''), ('agent-hub/hub2-host.json', '{"engines":[]}'),
                                  ('opencode/opencode.json', '{' if failure == 'provider' else '{}')]:
                path = home / '.config' / name
                path.parent.mkdir(parents=True)
                path.write_text(content)
            (home / 'opencode').touch(mode=0o755)
            (home / 'policy.py').write_text('import sys\nprint(sys.argv[1])\n')
            return subprocess.run(['bash', '-c', r"""
exec 3>&1
source "$SCRIPT" --help >/dev/null
APPLY="$HOME/policy.py"
sleep() { :; }
curl() { [ "$MODE" = up ] && echo '{"data":[{"id":"glm-5.3-flash"}]}'; }
real_completion() { echo completion; }
systemctl() { [ "$FAIL" != restart ]; }
hub() {
  echo advertisement >&3
  if [ "$FAIL" = advertisement ]; then echo '{"machines":[{"machine_id":"hetzner-aplexer","connected":true,"engines":["pgx"],"capabilities":["modes:v1:pgx:i"]}]}'; else
    echo '{"machines":[{"machine_id":"hetzner-aplexer","connected":true,"engines":["pgx"],"capabilities":["modes:v1:pgx:hi"]}]}'
  fi
}
ssh() {
  [[ "$*" == *BatchMode=yes* ]] || return 1
  local host="${@: -2:1}" cmd="${@: -1}"
  echo "ssh $host" >&2
  case "$cmd" in
    *"docker inspect"*)
      if [ "$host" = pgx2 ]; then
        case "$FAIL" in
          ssh) return 255 ;;
          empty) return 0 ;;
          stuck) echo true; return ;;
          recheck) [ ! -e "$HOME/$host" ] || return 1 ;;
        esac
      fi
      if [ "$MODE" = up ] || [ -e "$HOME/$host" ]; then echo false; else echo true; fi ;;
    *"docker start"*) echo "start $host" ;;
    *"docker stop"*)
      if [ "$host" = pgx2 ] && [ "$FAIL" = stop ]; then return 1; fi
      touch "$HOME/$host" ;;
    *) return 1 ;;
  esac
}
"cmd_$MODE"
"""], env={'HOME': tmp, 'PATH': tmp + os.pathsep + os.environ['PATH'],
           'SCRIPT': str(SCRIPTS / 'pgx-glm53-flash.sh'), 'MODE': mode, 'FAIL': failure},
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=15)

    def test_enable_follows_verification_and_setup_errors_prevent_writes(self):
        result = self.run_script('up')
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertLess(result.stdout.index('advertisement'), result.stdout.index('pgx-up'))
        for failure in ('ssh', 'provider', 'restart', 'advertisement'):
            result = self.run_script('up', failure)
            self.assertNotEqual(result.returncode, 0, failure)
            self.assertNotIn('pgx-up', result.stdout)

    def test_disable_before_stop_and_both_ranks_verified(self):
        result = self.run_script('down')
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertLess(result.stdout.index('pgx-down'), result.stdout.index('ssh pgx1'))
        for host in ('pgx1', 'pgx2'):
            self.assertEqual(result.stdout.count('ssh ' + host), 3)
        for failure in ('ssh', 'empty', 'stop', 'stuck', 'recheck'):
            result = self.run_script('down', failure)
            self.assertNotEqual(result.returncode, 0, failure)
            self.assertNotIn('down complete', result.stdout)
