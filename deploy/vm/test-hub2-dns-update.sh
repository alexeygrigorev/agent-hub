#!/usr/bin/env bash
# Exercise DNS address selection and the generated UPSERT with local stubs.
set -euo pipefail

ROOT="$(dirname "${BASH_SOURCE[0]}")/../.."
grep -Fxq 'EnvironmentFile=-/etc/agent-hub/dns-updater.env' "$ROOT/deploy/vm/agent-hub-dns-update.service"
python3 - "$ROOT" <<'PY'
from pathlib import Path
import os
import subprocess
import sys
import tempfile

root = Path(sys.argv[1])
script = (root / 'deploy/vm/hub2-dns-update.sh').read_text()
scratch = root / '.local/tmp'
scratch.mkdir(parents=True, exist_ok=True)
with tempfile.TemporaryDirectory(prefix='hub-dns-update-', dir=scratch) as temporary:
    work = Path(temporary)
    env_file = work / 'dns-updater.env'
    env_file.write_text('AWS_ACCESS_KEY_ID=test\nAWS_SECRET_ACCESS_KEY=test\n')
    script = script.replace('/etc/agent-hub/dns-updater.env', str(env_file))
    stubs = '''
curl() {
  case "${*: -1}" in
    http://metadata.google.internal/*) echo metadata >> "$CALLS"; echo 192.0.2.10 ;;
    https://route53.amazonaws.com/*)
      echo upsert >> "$CALLS"
      while [[ "$1" != --data ]]; do shift; done
      printf '%s\n' "$2" > "$CHANGE"
      ;;
    *) exit 99 ;;
  esac
}
dig() { echo dig >> "$CALLS"; echo 192.0.2.1; }
'''
    calls = work / 'calls'
    change = work / 'change.xml'

    def run(override):
        calls.write_text('')
        change.write_text('')
        env = dict(PATH=os.environ['PATH'], CALLS=str(calls), CHANGE=str(change))
        if override is not None:
            env['HUB_EXTERNAL_IP'] = override
        return subprocess.run(['bash', '-euc', stubs + script], env=env,
                              text=True, capture_output=True)

    result = run(None)
    assert result.returncode == 0, result.stderr
    assert calls.read_text().splitlines() == ['metadata', 'dig', 'upsert']
    assert '<Value>192.0.2.10</Value>' in change.read_text()

    result = run('203.0.113.255')
    assert result.returncode == 0, result.stderr
    assert calls.read_text().splitlines() == ['dig', 'upsert']
    assert '<Value>203.0.113.255</Value>' in change.read_text()

    # A direct run has only the settings file, not the unit's environment.
    base = env_file.read_text()
    env_file.write_text(base + 'HUB_EXTERNAL_IP=198.51.100.7\n')
    result = run(None)
    assert result.returncode == 0, result.stderr
    assert calls.read_text().splitlines() == ['dig', 'upsert']
    assert '<Value>198.51.100.7</Value>' in change.read_text()
    env_file.write_text(base)

    for bad in ('', '256.0.0.1', '1234.0.0.1', '192.00.2.1', '192.0.2',
                '192.0.2.1/32', '192.0.2.1\n', '::1', 'example.com'):
        result = run(bad)
        assert result.returncode == 1, (bad, result.stderr)
        assert 'HUB_EXTERNAL_IP must be a valid IPv4 address' in result.stderr
        assert calls.read_text() == '', f'network command invoked for {bad!r}'
PY

printf '%s\n' 'Hub DNS updater checks passed.'
