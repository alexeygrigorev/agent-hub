#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
INSTALLER="$ROOT/deploy/vm/install-hub2-node.sh"
WORKFLOW="$ROOT/.github/workflows/deploy.yml"

python3 - "$INSTALLER" "$WORKFLOW" <<'PY'
from pathlib import Path
import sys

installer = Path(sys.argv[1]).read_text(encoding="utf-8")
workflow = Path(sys.argv[2]).read_text(encoding="utf-8")
transaction = (Path(sys.argv[1]).parent / "deploy-release-transaction.sh").read_text(encoding="utf-8")

def require(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(f"FAIL: {message}")

def is_inside_hub_only_guard(needle: str) -> bool:
    pos = installer.find(needle)
    if pos < 0:
        return False
    guard = installer.rfind('if [[ "$HUB_ONLY" != true ]]; then', 0, pos)
    end = installer.find("\nfi", pos)
    return guard >= 0 and end > pos

require('HUB_ONLY=false' in installer, "installer must default to the full edge setup")
require('--hub-only)' in installer and 'HUB_ONLY=true' in installer,
        "installer must recognize the fixed --hub-only flag")
require(is_inside_hub_only_guard('install -m 644 "$DEPLOY_DIR/hub.caddy" "$CADDY_SITE"'),
        "Hub-only install must skip Hub site installation")
require(is_inside_hub_only_guard('systemctl reload caddy'),
        "Hub-only install must skip the Caddy reload")
require('systemctl restart caddy' not in installer,
        "the installer must never restart Caddy")
require('systemctl restart agent-hub-hub2.service' in installer,
        "Hub-only install must still restart Hub2")

require('HUB_ONLY: ${{ inputs.hub_only }}' in workflow,
        "deployment must receive the explicit hub_only choice")
require("true) caddy_mode=hub-only ;;" in workflow and "false|\"\") caddy_mode=full ;;" in workflow
        and 'apply "$DEPLOY_SHA" "$RELEASE_MODE" "$caddy_mode"' in workflow,
        "hub_only=true must select the fixed Hub-only transaction mode")
require('install-hub2-node.sh" --release-mode "$release_mode" --hub-only' in transaction,
        "the Hub-only transaction mode must select the fixed Hub-only installer flag")
require('sleep 3' not in installer,
        "installer must not rely on a single fixed sleep before health check")
require('wait_for_hub2_readiness()' in installer,
        "installer must poll Hub2 readiness with a bounded loop")

import os
import re
import subprocess
import tempfile

services_start = installer.index('echo "== services"')
services_block = installer[services_start:]
scratch = Path(sys.argv[1]).resolve().parents[1] / ".local/tmp"
scratch.mkdir(parents=True, exist_ok=True)

with tempfile.TemporaryDirectory(prefix="hub-installer-readiness-", dir=scratch) as tmp:
    work = Path(tmp)
    bindir = work / "bin"
    bindir.mkdir()

    (bindir / "systemctl").write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' \"$*\" >> \"${SYSTEMCTL_LOG:?}\"\n"
        "if [[ \"$1\" == is-active ]]; then\n"
        "  count=0\n"
        "  [[ ! -s \"${IS_ACTIVE_COUNT_FILE:?}\" ]] || read -r count < \"$IS_ACTIVE_COUNT_FILE\"\n"
        "  count=$((count + 1))\n"
        "  printf '%s\\n' \"$count\" > \"$IS_ACTIVE_COUNT_FILE\"\n"
        "  if [[ \"${FAIL_ACTIVE_AT:-0}\" =~ ^[0-9]+$ ]] && ((FAIL_ACTIVE_AT > 0 && count >= FAIL_ACTIVE_AT)); then\n"
        "    exit 3\n"
        "  fi\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    (bindir / "curl").write_text(
        "#!/usr/bin/env bash\n"
        "[[ \"$*\" == *'http://127.0.0.1:8787/health'* ]] || exit 96\n"
        "printf '%s\\n' \"$*\" >> \"${CURL_ARGS_LOG:?}\"\n"
        "count=0\n"
        "[[ ! -s \"${CURL_COUNT_FILE:?}\" ]] || read -r count < \"$CURL_COUNT_FILE\"\n"
        "count=$((count + 1))\n"
        "printf '%s\\n' \"$count\" > \"$CURL_COUNT_FILE\"\n"
        "if [[ \"${CURL_DELAY_S:-0}\" =~ ^[1-9][0-9]*$ ]]; then\n"
        "  /bin/sleep \"$CURL_DELAY_S\"\n"
        "fi\n"
        "if [[ \"${FAIL_CURL_FIRST:-0}\" =~ ^[0-9]+$ ]] && ((count <= FAIL_CURL_FIRST)); then\n"
        "  printf 'curl: (7) Failed to connect to 127.0.0.1 port 8787 after 0 ms: Could not connect to server\\n' >&2\n"
        "  exit 7\n"
        "fi\n"
        "printf '{\"ok\":true,\"service\":\"hub2\"}\\n'\n",
        encoding="utf-8",
    )
    (bindir / "sleep").write_text(
        "#!/usr/bin/env bash\n"
        "[[ \"$#\" == 1 && \"$1\" == 1 ]] || exit 100\n"
        "printf '%s\\n' \"$1\" >> \"${SLEEP_LOG:?}\"\n",
        encoding="utf-8",
    )
    for tool in ("systemctl", "curl", "sleep"):
        (bindir / tool).chmod(0o755)

    def run_services(hub_only: str = "true", fail_curl_first: int = 0, fail_active_at: int = 0, deadline_s: int = 0, curl_delay_s: int = 0, fake_clock: bool = False):
        systemctl_log = work / "systemctl.log"
        sleep_log = work / "sleep.log"
        curl_args_log = work / "curl.args"
        curl_count = work / "curl.count"
        active_count = work / "active.count"
        for f in (systemctl_log, sleep_log, curl_args_log, curl_count, active_count):
            f.write_text("", encoding="utf-8")
        env = dict(
            os.environ,
            PATH=f"{bindir}:{os.environ['PATH']}",
            HUB_ONLY=hub_only,
            SYSTEMCTL_LOG=str(systemctl_log),
            SLEEP_LOG=str(sleep_log),
            CURL_ARGS_LOG=str(curl_args_log),
            CURL_COUNT_FILE=str(curl_count),
            IS_ACTIVE_COUNT_FILE=str(active_count),
            FAIL_CURL_FIRST=str(fail_curl_first),
            FAIL_ACTIVE_AT=str(fail_active_at),
            CURL_DELAY_S=str(curl_delay_s),
        )
        if deadline_s > 0:
            env["AGENT_HUB_DEPLOY_TEST_MODE"] = "1"
            env["AGENT_HUB_TEST_READINESS_DEADLINE_S"] = str(deadline_s)
        # Unsetting SECONDS removes Bash's automatic clock for deterministic
        # elapsed-startup cases; each already-stubbed sleep advances it by 1s.
        clock = 'unset SECONDS; SECONDS=0; sleep() { command sleep "$@"; SECONDS=$((SECONDS + 1)); };\n' if fake_clock else ""
        proc = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", clock + services_block],
            env=env,
            text=True,
            capture_output=True,
            timeout=15,
        )
        return (
            proc,
            int(curl_count.read_text(encoding="utf-8").strip() or "0"),
            len(sleep_log.read_text(encoding="utf-8").splitlines()),
            systemctl_log.read_text(encoding="utf-8").splitlines(),
            curl_args_log.read_text(encoding="utf-8").splitlines(),
        )

    # 1. Transient ECONNREFUSED on first 3 attempts -> ready on attempt 4
    proc, curls, sleeps, sys_calls, _ = run_services(hub_only="true", fail_curl_first=3)
    require(proc.returncode == 0, f"transient ECONNREFUSED should recover cleanly: {proc.stderr}")
    require(curls == 4, f"expected 4 curl attempts, got {curls}")
    require(sleeps == 3, f"expected 3 sleep intervals, got {sleeps}")
    require('{"ok":true,"service":"hub2"}' in proc.stdout, "missing health response on stdout")
    require(not any("caddy" in line for line in sys_calls), "Hub-only mode must not touch caddy")

    proc, _, _, sys_calls, _ = run_services(hub_only="false")
    require(proc.returncode == 0, f"full mode should reach readiness after reloading Caddy: {proc.stderr}")
    require([line for line in sys_calls if line.endswith(" caddy")] == ["reload caddy"],
            f"full mode must issue exactly one reload and no other Caddy operation: {sys_calls}")

    # A healthy shared VM may need more than the old 15s startup window.
    proc, curls, sleeps, _, _ = run_services(fail_curl_first=20, fake_clock=True)
    require(proc.returncode == 0, f"healthy startup after 20s must be accepted: {proc.stderr}")
    require(curls == 21 and sleeps == 20, f"slow startup did not wait for positive health: curls={curls} sleeps={sleeps}")
    require('{"ok":true,"service":"hub2"}' in proc.stdout, "slow startup did not return positive health")

    # 2. Permanent ECONNREFUSED across all 45 attempts -> loud diagnostic failure
    proc, curls, sleeps, _, _ = run_services(hub_only="true", fail_curl_first=45, fake_clock=True)
    require(proc.returncode != 0, "permanent ECONNREFUSED must fail closed")
    require(curls == 45, f"expected 45 bounded curl attempts, got {curls}")
    require(sleeps == 44, f"expected 44 sleeps across 45 attempts, got {sleeps}")
    require(
        "ERROR: Hub2 local health check http://127.0.0.1:8787/health did not become ready after 45 attempts /" in proc.stderr
        and "(last curl exit=7)" in proc.stderr,
        f"missing bounded readiness diagnostic on stderr: {proc.stderr}",
    )

    # 3. Elapsed wall-clock deadline bounds slow attempts and shrinks --max-time
    proc, curls, sleeps, _, curl_args = run_services(hub_only="true", fail_curl_first=45, deadline_s=2, curl_delay_s=1)
    require(proc.returncode != 0, "elapsed deadline exhaustion must fail closed")
    require(1 <= curls <= 3, f"expected elapsed 2s deadline to stop well before 45 attempts, got {curls}")
    # The deadline may pass after the final sleep, before the next curl begins.
    require(sleeps in (curls - 1, curls), f"expected one sleep per failed curl except possibly the last, got sleeps={sleeps} curls={curls}")
    max_times = [int(m.group(1)) for line in curl_args if (m := re.search(r"--max-time\s+(\d+)", line))]
    require(
        len(max_times) == curls and all(1 <= t <= 2 for t in max_times),
        f"expected --max-time within remaining 2s budget on every attempt: {curl_args}",
    )
    require(
        re.search(
            r"ERROR: Hub2 local health check http://127\.0\.0\.1:8787/health did not become ready after [1-3] attempts / [1-6]s \(last curl exit=7\)",
            proc.stderr,
        )
        is not None,
        f"missing elapsed-deadline readiness diagnostic on stderr: {proc.stderr}",
    )

    # 4. Terminal service crash on attempt 2 -> immediate failure
    proc, curls, sleeps, _, _ = run_services(hub_only="true", fail_curl_first=45, fail_active_at=2)
    require(proc.returncode != 0, "inactive/failed service must fail closed immediately")
    require(curls == 1, f"expected 1 curl before service crash on attempt 2, got {curls}")
    require(sleeps == 1, f"expected 1 sleep before service crash on attempt 2, got {sleeps}")
    require(
        "ERROR: agent-hub-hub2.service entered an inactive/failed state on readiness attempt 2/45." in proc.stderr,
        f"missing terminal service diagnostic on stderr: {proc.stderr}",
    )

print("Hub-only installer guard checks passed.")
PY
