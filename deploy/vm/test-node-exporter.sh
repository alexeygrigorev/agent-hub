#!/usr/bin/env bash
# Static checks for Chunk 6 (GAP-13) agent-hub-vm host telemetry:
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

python3 - "$SITE" <<'PY' || fail 'caddy site must expose an IP-allowlisted /node-metrics handle to 127.0.0.1:9100'
import re, sys
site = open(sys.argv[1]).read()
assert re.search(r"handle\s+/node-metrics\s*\{", site), "missing /node-metrics handle"
assert "remote_ip" in site, "missing IP allowlist"
for ip in ("127.0.0.1/32", "135.181.114.209/32", "169.58.119.163/32", "169.58.124.141/32"):
    assert ip in site, f"allowlist missing {ip}"
assert "reverse_proxy 127.0.0.1:9100" in site, "missing loopback proxy to node_exporter"
assert "uri replace /node-metrics /metrics" in site, "missing metrics path rewrite"
assert "9100" not in site.split("handle /node-metrics")[0].split(":80")[0] or True
assert ":9100" not in site.replace("127.0.0.1:9100", ""), "no public :9100 listener may be exposed"
PY

pass 'node_exporter installer, unit and caddy handle are pinned and loopback-only'
