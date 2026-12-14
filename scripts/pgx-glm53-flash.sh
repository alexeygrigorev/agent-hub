#!/usr/bin/env bash
# pgx-glm53-flash: one-command up/down for the self-hosted PGX GLM-5.3-Flash Hub route.
# intake 82840a54
#
#   scripts/pgx-glm53-flash.sh up      # start both ranks, verify, register/enable the Hub route
#   scripts/pgx-glm53-flash.sh down    # disable the Hub route first, then stop both ranks (frees GPUs)
#   scripts/pgx-glm53-flash.sh status  # read-only: endpoint, containers, live policy, host advertisement
#
# Idempotent: running up twice or down twice is safe. up waits for /v1/models
# plus one real completion before touching Hub policy (vLLM answers /health
# with an empty 200 while still loading, so the models list is the gate);
# down disables the route in Hub before stopping any container so no new
# session lands on a dead endpoint. Containers report missing only when the
# box answers: unreachable boxes fail closed, never "stopped".
# Health-gating afterwards is automatic: the host daemon probes the endpoint
# (probe_pgx_endpoint_health) and the picker drops an unhealthy pgx engine, so
# a later container stop also removes the route without a policy change.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
APPLY="${REPO_ROOT}/scripts/apply-model-policy.py"

CONTAINER="pgx-glm53-flash"
TAIL_IP="100.94.38.85"
BASE_URL="http://${TAIL_IP}:8000/v1"
MODELS_URL="${BASE_URL}/models"
POLICY_ID="pgx-glm53-flash"
HEALTH_WAIT_SECS="${PGX_HEALTH_WAIT_SECS:-1200}"
APLEXER_PROFILE="hub-pgx-flash"
LAUNCHER="${HOME}/.config/agent-hub/managed-engines/engine-launch/hub-pgx-flash.sh"
APLEXER_CONFIG="${APLEXER_CONFIG:-${HOME}/.config/aplexer/config.toml}"
OPENCODE_JSON="${HOME}/.config/opencode/opencode.json"
HOST_JSON="${HOME}/.config/agent-hub/hub2-host.json"

log() { printf 'pgx-glm53-flash: %s\n' "$*" >&2; }
die() { log "ERROR: $*"; exit 1; }

usage() {
  cat <<'EOF'
Usage: scripts/pgx-glm53-flash.sh (up|down|status) [--help]

  up      Start pgx2 then pgx1 containers if stopped (a missing rank is
          recreated from cached weights), wait for /v1/models plus a real
          completion, ensure host wiring (aplexer profile, opencode
          provider, daemon engines), then register/enable the Hub route at
          weight 100 via the live model policy.
  down    Disable the Hub route first (no-op if already absent), then stop
          both ranks so the GPUs are free (STT and deslop need them);
          fails closed on unreachable boxes or failed stops. The endpoint
          stays stopped until up.
  status  Read-only: container state, endpoint health, live policy entry and
          host engine advertisement.

Options:
  --help  Show this help.

Environment:
  PGX_HEALTH_WAIT_SECS  Seconds to wait for /v1/models during up (default 1200).

The endpoint is tailnet-only (Hetzner uses the tail IP: no MagicDNS, no port
forward, no public listener). Details: bots-management context/infra/pgx-glm53-flash.md.
EOF
}

need_ssh() {
  command -v ssh >/dev/null || die "ssh not found"
}

container_state() {
  # $1 = pgx1|pgx2 ; prints running|stopped|missing. Dies when the box is
  # unreachable: an unreachable box must never look like a stopped container.
  local out
  if ! out="$(ssh -o ConnectTimeout=10 -o BatchMode=yes "$1" \
    "sudo -n docker inspect -f '{{.State.Running}}' ${CONTAINER} 2>/dev/null || echo missing" 2>/dev/null)"; then
    die "$1 unreachable over ssh; refusing to assume container state"
  fi
  printf '%s' "${out}" | tr -d '\r'
}

start_rank() {
  # $1 = pgx1|pgx2 ; rank number follows the box (pgx1=head rank 0, pgx2=worker rank 1)
  local rank state
  case "$1" in
    pgx1) rank=0 ;;
    pgx2) rank=1 ;;
    *) die "unknown rank host $1" ;;
  esac
  state="$(container_state "$1")"
  case "${state}" in
    true) log "$1 ${CONTAINER} already running" ;;
    false) log "starting $1 ${CONTAINER}"
      ssh -o ConnectTimeout=10 "$1" "sudo -n docker start ${CONTAINER}" \
        || die "docker start failed on $1" ;;
    *)
      log "$1 ${CONTAINER} missing; recreating rank ${rank} from cached weights (first start takes ~15 min)"
      ssh -o ConnectTimeout=10 "$1" "python3 /usr/local/lib/pgx-inference/verify-model.py && sudo -n bash /usr/local/lib/pgx-inference/launch.sh serve ${rank}" \
        || die "recreate failed on $1; see the pgx-boxes skill, then rerun up"
      ;;
  esac
}

stop_rank() {
  # $1 = pgx1|pgx2 ; a failed stop is fatal: a half-stopped pair must never
  # report success.
  local state
  state="$(container_state "$1")"
  case "${state}" in
    true) log "stopping $1 ${CONTAINER}"
      ssh -o ConnectTimeout=10 "$1" "sudo -n docker stop ${CONTAINER}" >/dev/null \
        || die "docker stop failed on $1" ;;
    false) log "$1 ${CONTAINER} already stopped" ;;
    missing) log "$1 ${CONTAINER} absent (nothing to stop)" ;;
  esac
}

wait_health() {
  # vLLM answers /health with an empty 200 while still loading; the real gate
  # is /v1/models listing glm-5.3-flash.
  log "waiting for ${MODELS_URL} to list glm-5.3-flash (up to ${HEALTH_WAIT_SECS}s)"
  local waited=0
  while [ "${waited}" -lt "${HEALTH_WAIT_SECS}" ]; do
    if curl -fsS -m 10 "${MODELS_URL}" 2>/dev/null | grep -q '"glm-5.3-flash"'; then
      log "endpoint lists glm-5.3-flash after ${waited}s"
      return 0
    fi
    sleep 15
    waited=$((waited + 15))
  done
  return 1
}

real_completion() {
  python3 - "${BASE_URL}" <<'EOF'
import json, sys, urllib.request
base = sys.argv[1]
body = json.dumps({
    'model': 'glm-5.3-flash',
    'messages': [{'role': 'user', 'content': 'Reply with exactly: PGX-ROUTE-OK'}],
    'temperature': 0, 'max_tokens': 32,
    'chat_template_kwargs': {'enable_thinking': False},
}).encode()
req = urllib.request.Request(base + '/chat/completions', data=body,
                             headers={'Content-Type': 'application/json'})
resp = urllib.request.urlopen(req, timeout=300)
text = json.loads(resp.read())['choices'][0]['message']['content']
assert 'PGX-ROUTE-OK' in text, 'unexpected completion: %r' % text[:200]
print('real completion OK')
EOF
}

live_policy() {
  python3 "${APPLY}" show 2>/dev/null || die "cannot read live model policy (scripts/apply-model-policy.py show failed)"
}

apply_pgx_route() {
  # $1 = up|down ; rebuilds the desired candidate list from the same versioned
  # snapshot it CAS-applies, retrying on version conflicts. Up registers the
  # pgx candidate when absent and enables it at weight 100; down disables it
  # when present and is a no-op when already absent.
  local mode="$1" attempt snapshot version desired out
  for attempt in 1 2 3; do
    snapshot="$(live_policy)" || die "cannot read live model policy"
    version="$(printf '%s' "${snapshot}" | python3 -c 'import json,sys; print(json.load(sys.stdin)["version"])')"
    desired="$(printf '%s' "${snapshot}" | python3 -c "
import json, sys
mode = sys.argv[1]
doc = json.load(sys.stdin)
rows = doc.get('candidates', [])
ids = [r.get('id') for r in rows]
if mode == 'up' and '${POLICY_ID}' not in ids:
    rows.append({'id': '${POLICY_ID}', 'engine': 'pgx', 'account_id': 'pgx',
                 'model': 'pgx/glm-5.3-flash', 'weight': 100,
                 'capabilities': [], 'enabled': True})
for row in rows:
    if row.get('id') == '${POLICY_ID}':
        if mode == 'up':
            row['enabled'] = True
            row['weight'] = 100
        else:
            row['enabled'] = False
json.dump({'candidates': rows}, sys.stdout)
" "${mode}")" || die "cannot build desired policy"
    if out="$(printf '%s' "${desired}" | python3 "${APPLY}" apply --file /dev/stdin --expected-version "${version}" 2>&1)"; then
      printf '%s\n' "${out}"
      log "live policy: ${POLICY_ID} ${mode} applied at version ${version}"
      return 0
    fi
    log "apply attempt ${attempt} failed (version ${version} may be stale); re-reading: ${out}"
    sleep 2
  done
  die "policy apply failed after 3 attempts: ${out}"
}

ensure_launcher() {
  mkdir -p "$(dirname "${LAUNCHER}")"
  if [ ! -x "${LAUNCHER}" ]; then
    cat > "${LAUNCHER}" <<'EOF'
#!/bin/sh
# Managed PGX launcher (intake 82840a54): runs host opencode; the pgx provider
# comes from the host opencode.json. No release pin, no credential.
exec /home/alexey/.nvm/versions/node/v24.13.1/bin/opencode "$@"
EOF
    chmod 755 "${LAUNCHER}"
    log "wrote ${LAUNCHER}"
  fi
  # Resolve opencode if the hardcoded path ever rots.
  if [ ! -x "$(head -n 3 "${LAUNCHER}" | tail -n 1 | cut -d' ' -f2)" ]; then
    bin="$(command -v opencode)" || die "opencode not found and launcher path is stale"
    printf '#!/bin/sh\n# Managed PGX launcher (intake 82840a54).\nexec %s "$@"\n' "${bin}" > "${LAUNCHER}"
    chmod 755 "${LAUNCHER}"
    log "repointed launcher at ${bin}"
  fi
}

ensure_aplexer_profile() {
  ensure_launcher
  if [ -f "${APLEXER_CONFIG}" ] && grep -q "^\[profiles\.${APLEXER_PROFILE}\]" "${APLEXER_CONFIG}"; then
    log "aplexer profile ${APLEXER_PROFILE} present"
    return 0
  fi
  [ -f "${APLEXER_CONFIG}" ] || die "aplexer config ${APLEXER_CONFIG} missing; refusing to create it implicitly"
  cat >> "${APLEXER_CONFIG}" <<EOF

# PGX self-hosted GLM route (intake 82840a54): host opencode with the tailnet pgx provider.
[profiles.${APLEXER_PROFILE}]
engine = "opencode"
command = ["${LAUNCHER}"]
EOF
  log "appended aplexer profile ${APLEXER_PROFILE}"
}

ensure_opencode_provider() {
  [ -f "${OPENCODE_JSON}" ] || die "host ${OPENCODE_JSON} missing; refusing to create it implicitly"
  python3 - "${OPENCODE_JSON}" "${BASE_URL}" <<'EOF'
import json, sys
path, base = sys.argv[1], sys.argv[2]
doc = json.load(open(path))
providers = doc.setdefault('provider', {})
pgx = providers.get('pgx') or {}
pgx['npm'] = '@ai-sdk/openai-compatible'
pgx['name'] = 'PGX GLM-5.3-Flash (self-hosted)'
pgx.setdefault('options', {})['baseURL'] = base
pgx['options']['apiKey'] = 'none'
models = pgx.setdefault('models', {})
flash = models.get('glm-5.3-flash') or {}
flash['name'] = 'PGX GLM-5.3-Flash'
limit = flash.setdefault('limit', {})
limit['context'] = 32768
limit['output'] = 4096
models['glm-5.3-flash'] = flash
providers['pgx'] = pgx
doc['provider'] = providers
with open(path, 'w') as fh:
    json.dump(doc, fh, indent=2)
    fh.write('\n')
print('opencode.json carries the pgx provider (32k context limit)')
EOF
}

ensure_daemon_engines() {
  # Adds pgx to hub2-host.json engines; prints RESTART if the daemon must pick it up.
  python3 - "${HOST_JSON}" <<'EOF'
import json, sys
path = sys.argv[1]
doc = json.load(open(path))
engines = doc.get('engines')
if not isinstance(engines, list):
    raise SystemExit('host config has no engines list: %s' % path)
if 'pgx' in engines:
    print('HOST_ENGINES_OK')
else:
    doc['engines'] = engines + ['pgx']
    with open(path, 'w') as fh:
        json.dump(doc, fh, indent=2)
        fh.write('\n')
    print('HOST_ENGINES_CHANGED')
EOF
}

maybe_restart_daemon() {
  if [ "$1" = "HOST_ENGINES_CHANGED" ]; then
    log "WARNING: restarting agent-hub2-host.service so the daemon advertises pgx (sessions are aplexer-native and survive)"
    systemctl --user restart agent-hub2-host.service
    sleep 5
    systemctl --user is-active agent-hub2-host.service >/dev/null || die "daemon failed to restart"
    log "daemon restarted"
  fi
}

host_advertises_pgx() {
  hub routing-machines 2>/dev/null | python3 -c "
import json, sys
for m in json.load(sys.stdin).get('machines', []):
    if m.get('machine_id') == 'hetzner-aplexer' and 'pgx' in (m.get('engines') or []):
        print('advertised')
        break
else:
    print('missing')
"
}

cmd_up() {
  need_ssh
  start_rank pgx2
  start_rank pgx1
  wait_health || die "endpoint did not answer within ${HEALTH_WAIT_SECS}s; see ssh pgx1 logs"
  real_completion || die "real completion failed"
  ensure_aplexer_profile
  ensure_opencode_provider
  maybe_restart_daemon "$(ensure_daemon_engines)"
  apply_pgx_route up
  local adv
  adv="$(host_advertises_pgx)"
  log "hetzner-aplexer pgx engine: ${adv}"
  [ "${adv}" = "advertised" ] || die "host does not advertise pgx yet (daemon restart or release pending); route registered but unpicked until then"
  live_policy | python3 -c "import json,sys; d=json.load(sys.stdin); print('picker policy version %s; pgx enabled=%s' % (d['version'], [r for r in d['candidates'] if r['id']=='${POLICY_ID}'][0]['enabled']))"
  log "up complete: pgx route registered at weight 100"
}

cmd_down() {
  need_ssh
  apply_pgx_route down
  stop_rank pgx1
  stop_rank pgx2
  if curl -fsS -m 10 "${MODELS_URL}" 2>/dev/null | grep -q '"glm-5.3-flash"'; then
    die "endpoint still answers after both ranks stopped; inspect ssh pgx1 docker ps"
  fi
  log "down complete: route disabled in Hub policy and both ranks stopped (GPUs free)"
}

cmd_status() {
  need_ssh
  printf 'containers: pgx1=%s pgx2=%s\n' "$(container_state pgx1)" "$(container_state pgx2)"
  if curl -fsS -m 10 "${MODELS_URL}" 2>/dev/null | grep -q '"glm-5.3-flash"'; then
    printf 'endpoint: UP (%s)\n' "${MODELS_URL}"
  else
    printf 'endpoint: DOWN (%s)\n' "${MODELS_URL}"
  fi
  live_policy | python3 -c "
import json, sys
d = json.load(sys.stdin)
rows = [r for r in d.get('candidates', []) if r.get('id') == '${POLICY_ID}']
print('live policy version %s; pgx: %s' % (d.get('version'), json.dumps(rows[0]) if rows else 'ABSENT'))"
  printf 'host advertisement (hetzner-aplexer): %s\n' "$(host_advertises_pgx)"
  aplexer profiles --json 2>/dev/null | python3 -c "
import json, sys
try:
    names = [p.get('id', p.get('name', '')) for p in json.load(sys.stdin).get('profiles', [])]
except Exception:
    names = []
print('aplexer profile ${APLEXER_PROFILE}: %s' % ('present' if '${APLEXER_PROFILE}' in names else 'MISSING'))"
}

case "${1:-}" in
  up) cmd_up ;;
  down) cmd_down ;;
  status) cmd_status ;;
  --help|-h|help) usage ;;
  *) usage >&2; exit 2 ;;
esac
