#!/usr/bin/env bash
set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
mkdir -p "$ROOT/.local/tmp"
export FIXTURE
FIXTURE="$(mktemp -d "$ROOT/.local/tmp/hub-slot-switch.XXXXXXXX")"
trap 'python3 -c "import shutil, sys; shutil.rmtree(sys.argv[1])" "$FIXTURE"' EXIT
export AGENT_HUB_DEPLOY_TEST_MODE=1
export AGENT_HUB_TEST_REPO="$FIXTURE"
export AGENT_HUB_TEST_TRANSACTION_DIR="$FIXTURE/transaction"
export AGENT_HUB_TEST_CADDY_CONFIG="$FIXTURE/Caddyfile"
export AGENT_HUB_TEST_CADDY_SITE="$FIXTURE/hub.caddy"
export AGENT_HUB_TEST_SLOT_ROOT="$FIXTURE/slots"
export AGENT_HUB_TEST_RUNTIME_ROOT="$FIXTURE/runtime"
export AGENT_HUB_TEST_UNIT_ROOT="$FIXTURE/units"
# Import the production functions only. The argument dispatcher is exercised by
# test-deploy-guard.sh, including the VM transaction lock and stale SHA check.
source <(sed '/^operation=/,$d' "$ROOT/deploy/vm/deploy-release-transaction.sh")
mkdir -p "$TRANSACTION_DIR" "$TMPDIR"
printf 'import /etc/caddy/sites/*.caddy\n' > "$CADDY_CONFIG"
cat > "$TRANSACTION_DIR/hub.caddy.previous" <<'CADDY'
:80 {
  reverse_proxy 127.0.0.1:8787 {
    header_up X-Forwarded-Host {http.request.header.X-Forwarded-Host}
  }
}
CADDY

run_root() {
  case "$1 $2" in
    'install -d'|'install -o')
      # The fixture user owns all files, including on an unprivileged runner.
      local -a args=()
      shift
      while (($#)); do
        case "$1" in
          -o|-g) shift 2 ;;
          *) args+=("$1"); shift ;;
        esac
      done
      command install "${args[@]}"
      ;;
    'systemctl reload')
      [[ "$3" == caddy ]]
      # Only the Hub slot upstream is tracked here: the site also proxies the
      # loopback node_exporter (Chunk 6 GAP-13 /node-metrics handle), which
      # must survive slot switches untouched.
      awk '/reverse_proxy 127\.0\.0\.1:(8787|8791|8792)/ {print $2,$3}' "$CADDY_SITE" >> "$FIXTURE/events"
      ;;
    'systemctl restart') return 1 ;;
    'systemctl enable'|'systemctl disable'|'systemctl stop'|'systemctl start')
      printf '%s %s active=%s\n' "$2" "$3" "$(active_port)" >> "$FIXTURE/events"
      ;;
    'systemctl daemon-reload'|'systemctl is-active') ;;
    'caddy validate') test -s "$4" ;;
    *) command "$@" ;;
  esac
}
curl() {
  local url="${*: -1}"
  case "$url" in
    https://hub.dtcdev.click/health*)
      if [[ -f "$FIXTURE/inject-502" ]]; then printf 502; else printf 200; fi
      ;;
    http://127.0.0.1:*/healthz)
      local port="${url%/healthz}"
      port="${port##*:}"
      [[ "$(active_port)" != "$port" ]] || return 1
      printf '{"state":"standby","port":%s}' "$port"
      ;;
    http://127.0.0.1:*/health)
      [[ "$url" == "http://127.0.0.1:$(active_port)/health" ]]
      ;;
    *) return 1 ;;
  esac
}

select_slot 8787
ensure_legacy_boot_guard
start_standby_slot 8791 "$(slot_unit 8791)"
start_public_probe
switch_slots 8787 8791 "$ROOT/deploy/hub.caddy"
finish_public_probe
[[ "$(active_port)" == 8791 ]]
[[ "$(cat "$FIXTURE/events")" == $'start agent-hub-hub2-slot-8791.service active=8787\nenable agent-hub-hub2-slot-8791.service active=8787\n127.0.0.1:8791 127.0.0.1:8787\nstop agent-hub-hub2.service active=8787' ]]
[[ ! -e "$RUNTIME_ROOT/slot-8791" ]]
grep -Fxq 'ExecCondition=/usr/bin/grep -qx 8787 '"$SLOT_ROOT/active-port" "$UNIT_ROOT/agent-hub-hub2.service.d/50-deploy-slot.conf"

write_root_file "$TRANSACTION_DIR/previous-port" 8787
write_root_file "$TRANSACTION_DIR/candidate-port" 8791
touch "$SLOT_ROOT/slot-8791.checkout"
rollback_slot_switch
[[ "$(active_port)" == 8787 ]]
grep -Fxq '127.0.0.1:8787 127.0.0.1:8791' "$FIXTURE/events"
grep -Fxq 'stop agent-hub-hub2-slot-8791.service active=8791' "$FIXTURE/events"
grep -Fxq 'start agent-hub-hub2.service active=8787' "$FIXTURE/events"
grep -Fq 'lb_try_duration 90s' "$CADDY_SITE"

# Verify a nonzero count fails the cutover check even when Caddy reload and
# the newly selected private health endpoint both succeeded.
start_public_probe
touch "$FIXTURE/inject-502"
if finish_public_probe; then
  echo 'public sampler accepted a 502' >&2
  exit 1
fi

cancel_public_probe
printf 'PASS: Hub slot ownership, prior-service rollback and HTTP 502 gate\n'
