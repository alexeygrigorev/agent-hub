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
      printf '%s\n' "$3" >> "$FIXTURE/probe-limits"
      if [[ -f "$FIXTURE/inject-timeout" ]]; then printf 200; return 28; fi
      if [[ -f "$FIXTURE/slow-first" && ! -e "$FIXTURE/slow-done" ]]; then
        touch "$FIXTURE/slow-done"
        sleep 7
      fi
      if [[ -f "$FIXTURE/inject-502" ]]; then printf 502; else printf 200; fi
      ;;
    http://127.0.0.1:*/healthz)
      local port="${url%/healthz}"
      port="${port##*:}"
      [[ "$(active_port)" != "$port" ]] || return 1
      printf '{"state":"standby","port":%s}' "$port"
      ;;
    http://127.0.0.1:*/health)
      [[ "$url" == "http://127.0.0.1:$(active_port)/health" ]] || return 1
      if [[ "$*" == *'Connection: close'* ]]; then
        [[ "$3" == 35 ]] || return 1
        printf 'drain active=%s\n' "$(active_port)" >> "$FIXTURE/events"
        if [[ -f "$FIXTURE/dead-owner" ]]; then return 28; fi
      fi
      if [[ -f "$FIXTURE/health-fail-remaining" ]]; then
        local remaining
        remaining="$(cat "$FIXTURE/health-fail-remaining")"
        if ((remaining > 0)); then
          printf '%s\n' "$((remaining - 1))" > "$FIXTURE/health-fail-remaining"
          return 28
        fi
      fi
      printf '{"ok":true,"service":"hub2"}'
      ;;
    *) return 1 ;;
  esac
}

select_slot 8787
ensure_legacy_boot_guard
start_standby_slot 8791 "$(slot_unit 8791)"
# A valid baseline may take longer than the old six-second polling loop.
touch "$FIXTURE/slow-first"
start_public_probe
test -f "$FIXTURE/slow-done"
switch_slots 8787 8791 "$ROOT/deploy/hub.caddy"
finish_public_probe
grep -Fxq '{$HUB_SITE_ADDRESS::80} {' "$CADDY_SITE"
grep -Fq 'reverse_proxy 127.0.0.1:9100' "$CADDY_SITE"
[[ "$(head -1 "$FIXTURE/probe-limits")" == 45 ]]
[[ "$(tail -1 "$FIXTURE/probe-limits")" == 90 ]]
[[ "$(active_port)" == 8791 ]]
[[ "$(cat "$FIXTURE/events")" == $'start agent-hub-hub2-slot-8791.service active=8787\nenable agent-hub-hub2-slot-8791.service active=8787\n127.0.0.1:8791 127.0.0.1:8787\ndrain active=8787\nstop agent-hub-hub2.service active=8787' ]]
[[ ! -e "$RUNTIME_ROOT/slot-8791" ]]
grep -Fxq 'ExecCondition=/usr/bin/grep -qx 8787 '"$SLOT_ROOT/active-port" "$UNIT_ROOT/agent-hub-hub2.service.d/50-deploy-slot.conf"

write_root_file "$TRANSACTION_DIR/previous-port" 8787
write_root_file "$TRANSACTION_DIR/candidate-port" 8791
touch "$SLOT_ROOT/slot-8791.checkout"
# An unresponsive candidate must not strand rollback on its drain check.
touch "$FIXTURE/dead-owner"
rollback_slot_switch
grep -Fxq 'drain active=8791' "$FIXTURE/events"
[[ "$(active_port)" == 8787 ]]
grep -Fxq '127.0.0.1:8787 127.0.0.1:8791' "$FIXTURE/events"
grep -Fxq 'stop agent-hub-hub2-slot-8791.service active=8791' "$FIXTURE/events"
grep -Fxq 'start agent-hub-hub2.service active=8787' "$FIXTURE/events"
grep -Fq 'lb_try_duration 90s' "$CADDY_SITE"

# Rollback to a staged slot must serve the restored canonical config, not
# the stale .dev.vars frozen in that slot's checkout when it was staged:
# the slot unit loads $checkout/.dev.vars, so without the sync a rollback
# resurrects superseded config (e.g. a missing HUB_ADDITIONAL_ADMINS line
# added to the canonical file after the slot was staged) and the
# ops-watchdog probe alternates OPEN/RECOVERED with the active slot.
prev_checkout="$FIXTURE/.local/releases/$(printf 'a%.0s' {1..40})-$(printf 'b%.0s' {1..32})"
mkdir -p "$prev_checkout"
printf 'HUB2_RELEASE_MODE=active\n' > "$prev_checkout/.dev.vars"
printf 'HUB2_RELEASE_MODE=active\nHUB_ADDITIONAL_ADMINS=orin@datatalks.club\n' > "$REPO/.dev.vars"
printf '%s\n' "$prev_checkout" > "$SLOT_ROOT/slot-8792.checkout"
write_root_file "$TRANSACTION_DIR/previous-port" 8792
write_root_file "$TRANSACTION_DIR/candidate-port" 8791
select_slot 8791
rollback_slot_switch
[[ "$(active_port)" == 8792 ]]
cmp -s -- "$REPO/.dev.vars" "$prev_checkout/.dev.vars"
grep -Fxq 'HUB_ADDITIONAL_ADMINS=orin@datatalks.club' "$prev_checkout/.dev.vars"
grep -Fxq 'stop agent-hub-hub2-slot-8792.service active=8791' "$FIXTURE/events"
grep -Fxq 'start agent-hub-hub2-slot-8792.service active=8791' "$FIXTURE/events"
select_slot 8787

# Even an HTTP 200 header does not excuse a transfer timeout.
start_public_probe
touch "$FIXTURE/inject-timeout"
if finish_public_probe; then
  echo 'public sampler accepted a timed-out transfer' >&2
  exit 1
fi
grep -qx 000 "$PROBE_DIR/status"
unlink "$FIXTURE/inject-timeout"

# Verify a nonzero count fails the cutover check even when Caddy reload and
# the newly selected private health endpoint both succeeded.
start_public_probe
touch "$FIXTURE/inject-502"
if finish_public_probe; then
  echo 'public sampler accepted a 502' >&2
  exit 1
fi

cancel_public_probe

# Verify wait_for_slot retries transient /health timeouts and uses the 90s
# active budget (tested via AGENT_HUB_SLOT_ACTIVE_TIMEOUT_S override).
printf '2\n' > "$FIXTURE/health-fail-remaining"
wait_for_slot 8787 active
printf '99\n' > "$FIXTURE/health-fail-remaining"
if err_out="$(AGENT_HUB_SLOT_ACTIVE_TIMEOUT_S=2 wait_for_slot 8787 active 2>&1)"; then
  echo 'wait_for_slot unexpectedly succeeded when health stayed down' >&2
  exit 1
fi
[[ "$err_out" == *'ERROR: Hub slot 8787 did not become active within 2 seconds.'* ]]
rm -f "$FIXTURE/health-fail-remaining"

# Verify publish_cli_release retries transient /health timeouts without
# raising JSONDecodeError, and fails cleanly when /health stays empty.
pub_sha="$(printf 'a%.0s' {1..40})"
pub_digest="$(printf 'b%.0s' {1..64})"
pub_token="$(printf 'c%.0s' {1..32})"
write_root_file "$TRANSACTION_DIR/applied" "2026-12-21T00:00:00Z"
write_root_file "$TRANSACTION_DIR/cli-assets-required" "yes"
write_root_file "$TRANSACTION_DIR/target.sha" "$pub_sha"
write_root_file "$TRANSACTION_DIR/transaction-token" "$pub_token"
mkdir -p "$FIXTURE/.git"
git() {
  if [[ "$*" == *"rev-parse HEAD"* ]]; then
    printf '%s\n' "$pub_sha"
    return 0
  fi
  command git "$@"
}
pub_dir="$(publisher_directory "$pub_token")"
mkdir -p "$pub_dir/scripts"
write_root_file "$pub_dir/ready" "yes"
cat > "$pub_dir/scripts/publish-hub2-release.py" <<'PY'
import sys
print("stub-publish", *sys.argv[1:])
PY

printf '2\n' > "$FIXTURE/health-fail-remaining"
pub_out="$(publish_cli_release "$pub_sha" "$pub_digest" 2>&1)"
[[ "$pub_out" == *'stub-publish'* ]]
[[ "$pub_out" != *'JSONDecodeError'* ]]

printf '99\n' > "$FIXTURE/health-fail-remaining"
sleep() { :; }
if pub_err="$(publish_cli_release "$pub_sha" "$pub_digest" 2>&1)"; then
  echo 'publish_cli_release unexpectedly succeeded when health stayed empty' >&2
  exit 1
fi
[[ "$pub_err" == *'ERROR: the active Hub2 API must be healthy before release publication'* ]]
[[ "$pub_err" != *'JSONDecodeError'* ]]
unset -f sleep git
rm -f "$FIXTURE/health-fail-remaining"

# Verify non-active JSON (e.g. bootstrap mode) fails immediately without 15s sleep.
curl() {
  local url="${@: -1}"
  if [[ "$url" == "http://127.0.0.1:$(active_port)/health" ]]; then
    printf '{"status":"bootstrap","dispatch_enabled":false}'
    return 0
  fi
  return 1
}
git() {
  if [[ "$*" == *"rev-parse HEAD"* ]]; then
    printf '%s\n' "$pub_sha"
    return 0
  fi
  command git "$@"
}
sleep() {
  echo 'unexpected sleep on non-active JSON health response' >&2
  return 1
}
if pub_err="$(publish_cli_release "$pub_sha" "$pub_digest" 2>&1)"; then
  echo 'publish_cli_release unexpectedly succeeded on bootstrap health response' >&2
  exit 1
fi
[[ "$pub_err" == *'ERROR: the active Hub2 API must be healthy before release publication'* ]]
unset -f sleep git curl

printf 'PASS: Hub slot ownership, prior-service rollback, publish health retry and HTTP 502 gate\n'
