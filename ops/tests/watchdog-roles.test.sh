#!/usr/bin/env bash
# watchdog.sh role selection (OPS_WATCHDOG_ROLES). Uses a fake session-ctl.sh in
# a disposable directory; no session, systemd or Hub is contacted.
set -euo pipefail
repo="$(cd "$(dirname "$0")/../.." && pwd)"
work="$(mktemp -d)"; trap 'python3 -c "import shutil,sys; shutil.rmtree(sys.argv[1])" "$work"' EXIT
cp "$repo/ops/lib/watchdog.sh" "$work/watchdog.sh"
cat > "$work/session-ctl.sh" <<'FAKE'
#!/usr/bin/env bash
echo "$1 $2" >> "$CALLS"
[ "$1" != "${FAIL_ROLE:-}" ]
FAKE
cat > "$work/recovery_checks.py" <<'FAKE'
import os
import sys
sys.exit(int(os.environ.get("CHECKS_EXIT", "0")))
FAKE
chmod +x "$work/watchdog.sh" "$work/session-ctl.sh"
export CALLS="$work/calls" HOME="$work/home"; mkdir -p "$HOME"
run() { : > "$CALLS"; set +e; out=$(env "$@" "$work/watchdog.sh" 2>&1); rc=$?; set -e; }
fail() { echo "FAIL: $*"; echo "$out"; cat "$CALLS"; exit 1; }

run OPS_WATCHDOG_ROLES=
[ "$rc" = 0 ] && [ "$(cat "$CALLS")" = $'orchestrator check\noncall check' ] || fail "default checks both roles"
run -u OPS_WATCHDOG_ROLES
[ "$rc" = 0 ] && [ "$(cat "$CALLS")" = $'orchestrator check\noncall check' ] || fail "unset checks both roles"
run OPS_WATCHDOG_ROLES=oncall
[ "$rc" = 0 ] && [ "$(cat "$CALLS")" = 'oncall check' ] || fail "oncall only"
grep -q 'orchestrator not checked' <<<"$out" || fail "skipped role is logged"
run OPS_WATCHDOG_ROLES=oncall FAIL_ROLE=orchestrator
[ "$rc" = 0 ] || fail "a skipped failing role does not fail the run"
run OPS_WATCHDOG_ROLES=oncall FAIL_ROLE=oncall
[ "$rc" = 1 ] || fail "a watched failing role fails the run"
run OPS_WATCHDOG_ROLES="oncall bogus"
[ "$rc" = 1 ] && [ "$(cat "$CALLS")" = 'oncall check' ] && grep -q "unknown role 'bogus'" <<<"$out" || fail "unknown role fails"
run OPS_WATCHDOG_ROLES=oncall CHECKS_EXIT=1
[ "$rc" = 1 ] && [ "$(cat "$CALLS")" = 'oncall check' ] || fail "a failed independent check still runs the role check"
echo "watchdog-roles: ok"
TMPDIR="$work" python3 -m unittest discover -s "$repo/ops/tests" -p test_recovery_checks.py
