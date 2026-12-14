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
set -euo pipefail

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

Prerequisites:
  Run on hetzner-aplexer with an enrolled PGX-capable daemon, hub policy
  access, aplexer and OpenCode configured, and noninteractive SSH and sudo
  Docker access on pgx1 and pgx2. Recreating missing ranks requires cached
  weights and verify-model.py and launch.sh under /usr/local/lib/pgx-inference.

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

rank_ssh() {
  ssh -o ConnectTimeout=10 -o BatchMode=yes "$@"
}

container_state() {
  # Only a successful, empty exact-name listing proves absence. A failed
  # inspection (including a race with removal) must abort the operation.
  local state
  state="$(rank_ssh "$1" "
    names=\$(sudo -n docker container ls -a --filter 'name=^/${CONTAINER}$' --format '{{.Names}}') || exit 1
    if [ -z \"\$names\" ]; then
      echo missing
    else
      sudo -n docker inspect -f '{{.State.Running}}' ${CONTAINER}
    fi")" || die "cannot inspect ${CONTAINER} on $1"
  case "$state" in
    true|false|missing) printf '%s' "$state" ;;
    *) die "invalid container state on $1" ;;
  esac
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
      rank_ssh "$1" "sudo -n docker start ${CONTAINER}" \
        || die "docker start failed on $1" ;;
    missing)
      log "$1 ${CONTAINER} missing; recreating rank ${rank} from cached weights (first start takes ~15 min)"
      rank_ssh "$1" "python3 /usr/local/lib/pgx-inference/verify-model.py && sudo -n bash /usr/local/lib/pgx-inference/launch.sh serve ${rank}" \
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
      rank_ssh "$1" "sudo -n docker stop ${CONTAINER}" >/dev/null \
        || die "docker stop failed on $1" ;;
    false) log "$1 ${CONTAINER} already stopped" ;;
    missing) log "$1 ${CONTAINER} absent (nothing to stop)" ;;
  esac
  state="$(container_state "$1")"
  [ "$state" != true ] || die "$1 still running after stop"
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
if not isinstance(text, str) or 'PGX-ROUTE-OK' not in text:
    raise SystemExit('unexpected PGX completion')
print('real completion OK')
EOF
}

live_policy() {
  python3 "${APPLY}" show 2>/dev/null || die "cannot read live model policy (scripts/apply-model-policy.py show failed)"
}

apply_pgx_route() {
  python3 "${APPLY}" "pgx-$1" || die "policy update failed"
}

ensure_launcher() {
  local bin
  bin="$(command -v opencode)" || die "opencode not found"
  [ -x "$bin" ] || die "opencode is not executable"
  mkdir -p "$(dirname "${LAUNCHER}")"
  python3 - "${LAUNCHER}" "$bin" <<'EOF'
from pathlib import Path
import shlex, sys
path = Path(sys.argv[1])
content = '#!/bin/sh\nexec ' + shlex.quote(sys.argv[2]) + ' "$@"\n'
if not path.exists() or path.read_text() != content:
    path.write_text(content)
path.chmod(0o755)
EOF
}

ensure_aplexer_profile() {
  ensure_launcher
  python3 - "${APLEXER_CONFIG}" "${APLEXER_PROFILE}" "${LAUNCHER}" <<'EOF'
import json, sys, tomllib
from pathlib import Path
path, name, launcher = sys.argv[1:]
profile = tomllib.loads(Path(path).read_text()).get('profiles', {}).get(name)
if profile is None:
    with open(path, 'a') as config:
        config.write(f'\n[profiles.{name}]\nengine = "opencode"\ncommand = [{json.dumps(launcher)}]\n')
elif profile.get('engine') != 'opencode' or profile.get('command') != [launcher]:
    raise SystemExit('existing PGX profile does not use the managed OpenCode launcher')
EOF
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
    modes = [cap for cap in m.get('capabilities', []) if cap.startswith('modes:v1:pgx:')]
    if (m.get('machine_id') == 'hetzner-aplexer' and m.get('connected') is True
            and 'pgx' in (m.get('engines') or [])
            and modes and all(mode in ('modes:v1:pgx:h', 'modes:v1:pgx:hi') for mode in modes)
            and not any(e.get('engine') == 'pgx' for e in m.get('unhealthy_engines', []))):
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
  local engines adv attempt
  engines="$(ensure_daemon_engines)"
  maybe_restart_daemon "$engines"
  # A running daemon can need another probe and heartbeat after a restart
  # or after a previous down left the endpoint held.
  for attempt in {1..13}; do
    adv="$(host_advertises_pgx)"
    [ "$adv" != advertised ] || break
    [ "$attempt" = 13 ] || sleep 5
  done
  [ "$adv" = advertised ] || die "host does not advertise a healthy pgx engine; policy unchanged"
  apply_pgx_route up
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
  local head worker
  head="$(container_state pgx1)"
  worker="$(container_state pgx2)"
  printf 'containers: pgx1=%s pgx2=%s\n' "$head" "$worker"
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
