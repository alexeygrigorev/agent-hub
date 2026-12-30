#!/usr/bin/env bash
# Checks for Chunk 6 (GAP-13) agent-hub-vm host telemetry:
# installer pins + hash-verifies node_exporter, the systemd unit serves
# loopback only as an unprivileged user, and the Caddy site exposes it solely
# through an IP-allowlisted /node-metrics handle (never a public :9100).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
INSTALLER="$ROOT/deploy/vm/install-hub2-node.sh"
UNIT="$ROOT/deploy/agent-hub-node-exporter.service"
SITE="$ROOT/deploy/hub.caddy"

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }
pass() { printf 'PASS: %s\n' "$*"; }

bash -n "$INSTALLER" || fail 'installer is not valid bash'
test -s "$UNIT" || fail 'node_exporter unit file is missing'

grep -Fq 'NODE_EXPORTER_VERSION="1.9.1"' "$INSTALLER" \
  || fail 'installer must pin node_exporter 1.9.1'
grep -Fq 'NODE_EXPORTER_SHA256="becb950ee80daa8ae7331d77966d94a611af79ad0d3307380907e0ec08f5b4e8"' "$INSTALLER" \
  || fail 'installer must pin the node_exporter tarball sha256'
grep -Fq 'sha256sum -c -' "$INSTALLER" \
  || fail 'installer must verify the tarball checksum before install'
grep -Fq 'install -m 644 "$DEPLOY_DIR/agent-hub-node-exporter.service"' "$INSTALLER" \
  || fail 'installer must install the node_exporter unit'
grep -Fq 'useradd --system' "$INSTALLER" && grep -Fq 'node_exporter' "$INSTALLER" \
  || fail 'installer must run the exporter as a dedicated system user'

grep -Fq -- '--web.listen-address=127.0.0.1:9100' "$UNIT" \
  || fail 'unit must bind node_exporter to loopback only'
grep -Fq 'User=node_exporter' "$UNIT" \
  || fail 'unit must run as the node_exporter user'
grep -Fq 'NoNewPrivileges=yes' "$UNIT" \
  || fail 'unit must set NoNewPrivileges'

python3 - "$SITE" "$INSTALLER" "$ROOT" <<'PY'
from pathlib import Path
import re
import subprocess
import sys
import tempfile

site = Path(sys.argv[1]).read_text()
assert '{$HUB_SITE_ADDRESS::80} {' in site, 'Caddy site must default to :80'
assert re.search(r"handle\s+/node-metrics\s*\{", site), "missing /node-metrics handle"
scraper = re.search(r'@scraper\s*\{([^}]+)\}', site)
assert scraper, 'missing direct scraper matcher'
assert set(scraper[1].strip().splitlines()[0].split()) == {
    'remote_ip', '127.0.0.1/32', '135.181.114.209/32', '169.58.119.163/32',
}, 'scraper allowlist changed'
for header in ('X-Forwarded-For', 'X-Forwarded-Host'):
    assert f'header !{header}' in scraper[1], f'scraper matcher must reject {header}'
assert 'handle @scraper {' in site and 'respond "forbidden" 403' in site
assert "reverse_proxy 127.0.0.1:9100" in site, "missing loopback proxy to node_exporter"
assert "uri replace /node-metrics /metrics" in site, "missing metrics path rewrite"
# Only the loopback proxy may mention :9100: no public listener is exposed.
assert ":9100" not in site.replace("127.0.0.1:9100", ""), "no public :9100 listener may be exposed"

installer = Path(sys.argv[2]).read_text()
start = installer.index('\nif [[ -e /etc/agent-hub/host.env')
end = installer.index('\n\nif [[ -n "$STAGE_SLOT" ]]', start)
block = installer[start:end]
scratch = Path(sys.argv[3]) / '.local/tmp'
scratch.mkdir(parents=True, exist_ok=True)
with tempfile.TemporaryDirectory(prefix='hub-telemetry-', dir=scratch) as temporary:
    work = Path(temporary)
    host_env = work / 'host.env'
    exporter = work / 'node_exporter'
    exporter.write_text('#!/bin/sh\necho "node_exporter, version 1.9.1"\n')
    exporter.chmod(0o755)
    block = block.replace('/etc/agent-hub/host.env', str(host_env))
    block = block.replace('/usr/local/bin/node_exporter', str(exporter))
    stubs = '''
DEPLOY_DIR=fixture
fail() { echo "ERROR: $*" >&2; exit 1; }
curl() { exit 1; }
id() { return 1; }
useradd() { echo useradd; }
install() { echo install; }
systemctl() { echo "systemctl $*"; }
'''
    for contents, external in (
        (None, False),
        ('# HUB_HOST_TELEMETRY=external\nHUB_HOST_TELEMETRY=external \n', False),
        ('exit 42\nHUB_HOST_TELEMETRY=external\n', True),
    ):
        if contents is not None:
            host_env.write_text(contents)
        result = subprocess.run(['bash', '-euc', stubs + block], text=True,
                                capture_output=True, check=True)
        if external:
            assert result.stdout == '== host telemetry managed externally\n', result.stdout
        else:
            for operation in ('already installed', 'useradd', 'install\n',
                              'systemctl enable agent-hub-node-exporter.service',
                              'systemctl restart agent-hub-node-exporter.service'):
                assert operation in result.stdout, result.stdout
    # An unreadable setting must stop the install, never fall through to it.
    host_env.unlink()
    unreadable = block.replace(f'! -r {host_env}', f'! -r {work}/missing')
    host_env.write_text('HUB_HOST_TELEMETRY=external\n')
    result = subprocess.run(['bash', '-euc', stubs + unreadable], text=True, capture_output=True)
    assert result.returncode == 1 and 'cannot read' in result.stderr and result.stdout == '', result
PY

pass 'node_exporter installer, unit and caddy handle are pinned and loopback-only'
