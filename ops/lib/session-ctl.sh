#!/usr/bin/env bash
# Shared control for the two interactive ops sessions.
#   session-ctl.sh <orchestrator|oncall> <start|ensure|check|status|restart|handoff-restart|skills-sync|reconcile-only>
# Watchdog (check) restarts a dead or tick-stalled session and proves every restart by a fresh
# tick (intake 500fd60b); Hub scheduled prompts provide the engine-neutral scheduler.
# Needs: a (aplexer), git, gh, python3. Never prints secrets.
set -uo pipefail

ROLE="${1:-}"; CMD="${2:-status}"
case "$ROLE" in
  orchestrator) TAG=orchestrator-main; REPORTS="$HOME/tmp/agent-reports/orchestrator"; RUNDIR="$HOME/git/agent-hub-wt-orchestrator-run"; SUB=ops/orchestrator; INTAKE=67847fde-a00a-4689-8460-fbad45599f99 ;;
  oncall)       TAG=oncall-engineer;   REPORTS="$HOME/tmp/agent-reports/oncall";        RUNDIR="$HOME/git/agent-hub-wt-oncall-run";       SUB=ops/oncall;        INTAKE=99204fc9-818d-4c2c-8613-4d02d0caa674 ;;  # Hub2 standing role intake (67847fde was legacy Hub and does not resolve in Hub2)
  *) echo "usage: $0 <orchestrator|oncall> <start|ensure|check|status|restart|handoff-restart|skills-sync|reconcile-only>" >&2; exit 64 ;;
esac
INTAKE="${OPS_INTAKE:-$INTAKE}"  # explicit owner-selected intake; default remains the existing role contract
BASE_REPO="${BASE_REPO:-$HOME/git/agent-hub}"           # donor clone for the run worktree
[ -f "$HOME/.local/share/agent-hub-ops/guard-bin/env.sh" ] && . "$HOME/.local/share/agent-hub-ops/guard-bin/env.sh"  # agent rm guard (504d662b): sessions inherit it via --setenv=PATH
SKILLS_REPO="${SKILLS_REPO:-$HOME/git/bots-management-ops}"   # read-only clone of alexeygrigorev/bots-management (bot-skills is archived)
SKILLS_REMOTE="${SKILLS_REMOTE:-alexeygrigorev/bots-management}"
SKILLS_DIR="${SKILLS_DIR:-$SKILLS_REPO/.agents/skills}"   # skills live under .agents/skills
if [ "$ROLE" = oncall ]; then
  # The persistent oncall coordinator prefers the daily Muse model on OpenCode Go,
  # and falls back to another configured non-Claude/non-Astra engine (e.g. Antigravity
  # Hydrogen Medium) when OpenCode Go has no quota headroom.
  ENGINE="${ONCALL_ENGINE:-${ENGINE:-opencode}}"
  FALLBACK_ENGINE="${ONCALL_FALLBACK_ENGINE:-antigravity}"
else
  ENGINE="${ENGINE:-${ORCH_ENGINE:-antigravity}}"
  FALLBACK_ENGINE="${ORCH_FALLBACK_ENGINE:-antigravity}"  # second recovery path prefers Ag; selection excludes the failed route
fi
TICKS="$HOME/tmp/agent-reports/orchestrator-ticks.jsonl"; MAX_TICK_AGE="${MAX_TICK_AGE:-1800}"
BRIEF="$HOME/tmp/briefs/orchestrator-main.md"
MIN_RESTART_GAP="${MIN_RESTART_GAP:-600}"
PROOF_WINDOW="${PROOF_WINDOW:-600}"                      # a restart must produce a fresh tick within 10 min
MAX_ONCALL_INBOX_AGE="${MAX_ONCALL_INBOX_AGE:-1200}"
MAX_SESSION_AGE="${MAX_SESSION_AGE:-6300}"               # proactive graceful rotation before the 2h (7200s) deadline; 0 disables
ENGINE_EXCLUDE=""
ENGINE_SELECTED="${ENGINE_SELECTED:-0}"
STATE="$REPORTS/state"; mkdir -p "$REPORTS/inbox/processed" "$REPORTS/history" "$STATE"
log() { echo "[$(date -u +%FT%TZ)] $ROLE: $*"; }
# fd 9 holds the per-role lock (role_lock). No child may inherit it: a detached aplexer worker,
# git daemon or session would keep the lock for its lifetime and block every later check.
t() { timeout "${T:-60}" "$@" 9>&-; }
a() { command a "$@" 9>&-; }
git() { command git "$@" 9>&-; }
gh() { command gh "$@" 9>&-; }
tick_mtime() { stat -c %Y "$TICKS" 2>/dev/null || echo 0; }
# Proof needs the tick history, not the newest mtime: is any tick line's "ts" in (start, due]?
tick_in_window() {  # $1 = start epoch, $2 = due epoch; prints the first in-window tick epoch
  [ -r "$TICKS" ] || return 1
  tail -n 2000 "$TICKS" | python3 -c '
import json,sys,datetime
lo,hi=int(sys.argv[1]),int(sys.argv[2])
for line in sys.stdin:
    try:
        ts=json.loads(line)["ts"]
        t=datetime.datetime.fromisoformat(ts.replace("Z","+00:00")).timestamp()
    except Exception:
        continue
    if lo < t <= hi:
        print(int(t)); sys.exit(0)
sys.exit(1)' "$1" "$2"
}
failures() {
  local n=0
  if [ -r "$STATE/restart_failures" ]; then read -r n < "$STATE/restart_failures" || n=0; fi
  [[ "$n" =~ ^[0-9]+$ ]] || n=0
  echo "$n"
}

# Hub-side liveness (src/ops-liveness.ts) watches these reports independently of this
# script and of the session; a failed report never changes the local decision.
hub_report() {  # $1 = state
  [ "$ROLE" = orchestrator ] || return 0
  [ "${OPS_HUB_REPORT:-1}" = 1 ] || return 0
  local tk; tk=$(tick_mtime)
  local args=(ops heartbeat --role "$ROLE" --kind watchdog --state "$1" --recovery-failures "$(failures)")
  [ "$tk" -gt 0 ] && args+=(--tick-at "$(date -u -d "@$tk" +%FT%TZ)")
  T=30 t hub "${args[@]}" >/dev/null 2>&1 || log "hub ops report failed (state=$1)"
}

# Exact-time checks: the 10-min timer alone would bound detection at ~41 min. Each transient
# timer runs this role's check directly, not watchdog.sh, so it never waits behind the other
# role or the shared service lock. The per-role lock (role_lock) is held only by one
# orchestrator check at a time, so a deadline waits at most for an in-flight check of the
# same session (seconds; a minute or more only while a restart is already recovering it).
SELF="$(readlink -f "$0")"
LOCK_DIR="${OPS_LOCK_DIR:-${XDG_RUNTIME_DIR:-/run/user/$(id -u)}}"
role_lock() {
  exec 9>"$LOCK_DIR/ops-ctl-$ROLE.lock" || return 1
  flock -w "${ROLE_LOCK_WAIT:-300}" 9 || { log "role lock busy for ${ROLE_LOCK_WAIT:-300}s; next timer retries"; return 1; }
}
arm_timer() {  # $1 = kind (deadline|proof), $2 = seconds from now
  [ "${OPS_TIMERS:-1}" = 1 ] || return 0
  local unit="ops-$1-$ROLE" delay="$2"; [ "$delay" -lt 1 ] && delay=1
  systemctl --user stop "$unit-*.timer" >/dev/null 2>&1 || true
  systemd-run --user --collect -q --on-active="$delay" --timer-property=AccuracySec=1s --unit "$unit-$(date +%s%N)" \
    --setenv=PATH="$PATH" --setenv=HUB_CONFIG_FILE="${HUB_CONFIG_FILE:-}" --setenv=APLEXER_LAUNCH_SYSTEM_SCOPE=system \
    /usr/bin/timeout 900 "$SELF" "$ROLE" check \
    >/dev/null 2>&1 9>&- || log "$1 timer not armed; the 10-min timer will check"
}

# After a restart the new session must append a tick within PROOF_WINDOW of the recorded
# start (last_start is written before launch and prompt readiness, so the wait counts).
arm_proof() {  # $1 = recovery path (1 = restart, 2 = new session on the fallback engine)
  [ "$ROLE" = orchestrator ] || return 0
  local started due engine="${2:-$ENGINE}"
  started=$(cat "$STATE/last_start" 2>/dev/null || date +%s); due=$((started + PROOF_WINDOW))
  echo "$due $1 $engine" > "$STATE/proof_due"
  arm_timer proof "$((due - $(date +%s) + 1))"
  log "recovery path $1 started on $engine; proof due: fresh tick within ${PROOF_WINDOW}s"
}

# List failures are errors, never evidence that no session exists.
matching_sessions() {
  if [ -e "$STATE/managed/current.json" ] || [ -L "$STATE/managed/current.json" ]; then
    managed inspect; return $?
  fi
  # Explicit legacy READ only; this does not adopt a Hub task by friendly tag.
  # live = phase running, worker alive AND workload alive. A worker whose
  # workload pid is gone is a zombie: aplexer may still say phase=running, but
  # `a send` fails with "workload has exited" (29 Nov 2026), so it is not live.
  # zombie = exactly those sessions; all = every matching record.
  t a list --json | python3 -c '
import json,os,sys
w,t,mode=sys.argv[1:4]
prefix=w.rstrip("/")+"/"
def gone(pid):
    # Only a recorded workload pid that no longer runs proves exit; a missing
    # pid is unknown and keeps the conservative live reading.
    if not isinstance(pid,int) or pid<=0:
        return False
    return not alive(pid)
def alive(pid):
    try:
        os.kill(pid,0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        with open("/proc/%d/stat"%pid) as f:
            return f.read().rsplit(")",1)[1].split()[0]!="Z"
    except OSError:
        return True
for s in json.load(sys.stdin):
    ws=s.get("workspace") or ""
    if (ws==w or ws.startswith(prefix)) and s.get("tag")==t:
        running=s.get("phase")=="running" and s.get("worker_alive") is True
        exited=gone(s.get("workload_pid"))
        if mode=="all" or (mode=="live" and running and not exited) or (mode=="zombie" and running and exited):
            print(s["id"])' "$RUNDIR/$SUB" "$TAG" "${1:-live}"
}
find_session() { matching_sessions | head -1; }

# a forget explicitly does NOT stop surviving workloads. Require fresh evidence
# that both recorded processes and any recorded containment have drained first.
forget_dead() {
  t a status "$1" --json | python3 -c '
import json,os,pathlib,sys
s=json.load(sys.stdin)
if s.get("worker_alive") is not False:
    sys.exit(1)
for k in ("worker_pid", "workload_pid"):
    pid=s.get(k)
    if not isinstance(pid,int) or pid <= 0:
        sys.exit(1)
    try:
        os.kill(pid,0)
    except ProcessLookupError:
        continue
    try:
        # A defunct (Z) process awaiting reap by its parent holds no resources.
        with open("/proc/%d/stat"%pid) as f:
            if f.read().rsplit(")",1)[1].split()[0]=="Z":
                continue
    except FileNotFoundError:
        continue
    except OSError:
        pass
    sys.exit(1)
for k in ("worker_cgroup", "workload_cgroup"):
    cg=s.get(k)
    if cg:
        root=pathlib.Path("/sys/fs/cgroup") / cg.lstrip("/")
        if root.exists():
            for f in root.rglob("cgroup.procs"):
                if f.read_text().strip():
                    sys.exit(1)
' || { log "refusing forget $1: processes alive or death unverified"; return 1; }
  t a forget "$1" --force >/dev/null || { log "forget failed: $1"; return 1; }
  log "forgot verified dead session $1"
}

# A zombie worker (alive, workload gone) does no work and blocks recovery.
# `a kill` can report success yet leave it running (seen after ENOSPC history
# errors), so confirm the exact `aplexer worker --id <id>` process exits and
# SIGKILL only that verified pid, then forget the drained record.
reap_zombie() {  # $1 = session id from matching_sessions zombie
  local pid sid="$1"
  pid=$(t a status "$1" --json | python3 -c '
import json,os,sys
s=json.load(sys.stdin)
sid=sys.argv[1]
pid=s.get("worker_pid")
workload=s.get("workload_pid")
if s.get("id")!=sid or not isinstance(pid,int) or pid<=0:
    sys.exit(1)
if not isinstance(workload,int) or workload<=0:
    sys.exit(1)
try:
    os.kill(workload,0)
    with open("/proc/%d/stat"%workload) as f:
        if f.read().rsplit(")",1)[1].split()[0]!="Z":
            sys.exit(1)  # workload alive after all: never reap a working session
except (ProcessLookupError,FileNotFoundError):
    pass
except OSError:
    sys.exit(1)
print(pid)' "$1") || { log "zombie $1: status unverified; not reaped"; return 1; }
  T=30 t a kill "$1" >/dev/null 2>&1 || log "zombie $1: a kill failed; verifying worker $pid directly"
  worker_matches() {
    python3 -c '
import sys
pid,sid=sys.argv[1:3]
try:
    argv=open("/proc/%s/cmdline"%pid,"rb").read().split(b"\0")
except OSError:
    sys.exit(1)
argv=[a.decode("utf-8","replace") for a in argv if a]
sys.exit(0 if len(argv)>=4 and argv[0].rsplit("/",1)[-1] in ("aplexer","a") and argv[1:4]==["worker","--id",sid] else 1)' "$pid" "$sid"
  }
  local waited=0
  while worker_matches && [ "$waited" -lt "${ZOMBIE_KILL_GRACE:-10}" ]; do sleep 1; waited=$((waited+1)); done
  if worker_matches; then
    log "zombie $1: worker $pid survived a kill; sending SIGKILL to the verified worker"
    kill -KILL "$pid" 2>/dev/null || true
    waited=0
    while worker_matches && [ "$waited" -lt 5 ]; do sleep 1; waited=$((waited+1)); done
    worker_matches && { log "zombie $1: worker $pid still alive after SIGKILL"; return 1; }
  fi
  forget_dead "$1" || return 1
  log "reaped zombie session $1 (workload exited, worker $pid stopped)"
}

skills_sync() {
  if [ ! -d "$SKILLS_REPO/.git" ]; then
    T=180 t gh repo clone "$SKILLS_REMOTE" "$SKILLS_REPO" >/dev/null 2>&1 || { log "skills clone FAILED"; return 1; }
  fi
  T=90 t git -C "$SKILLS_REPO" pull --ff-only -q 2>&1 | tail -2 || log "skills pull failed (using last checkout)"
  # link every skill dir into the session's .claude/skills so Claude Code auto-discovers it
  local d="$RUNDIR/.claude/skills" n=0
  [ -d "$RUNDIR" ] || return 0
  mkdir -p "$d"
  for s in "$SKILLS_DIR"/*/; do
    s="${s%/}"; [ -f "$s/SKILL.md" ] || continue
    ln -sfn "$s" "$d/$(basename "$s")"; n=$((n+1))
  done
  grep -qxF '.claude/skills' "$(git -C "$RUNDIR" rev-parse --git-path info/exclude)" 2>/dev/null || \
    echo '.claude/skills' >> "$(git -C "$RUNDIR" rev-parse --git-path info/exclude)"
  log "skills synced: $n linked from $SKILLS_DIR @ $(git -C "$SKILLS_REPO" rev-parse --short HEAD)"
}

# Every scheduled check runs skills-sync first (hourly-check.md step 0). Move an
# existing clean run checkout to origin/main too, so instruction fixes (e.g. the
# DataOps credential routing, intake fc36c32b) reach a session that is already
# running instead of waiting for the next restart. A dirty checkout is kept.
refresh_rundir() {
  [ -e "$RUNDIR/.git" ] || return 0
  T=120 t git -C "$BASE_REPO" fetch -q origin main || log "fetch failed (using local origin/main)"
  local before after
  before=$(git -C "$RUNDIR" rev-parse --short HEAD 2>/dev/null)
  git -C "$RUNDIR" checkout -q --detach origin/main 2>/dev/null || { log "worktree not clean; keeping current checkout"; return 0; }
  after=$(git -C "$RUNDIR" rev-parse --short HEAD 2>/dev/null)
  [ "$before" = "$after" ] || log "run checkout updated $before -> $after"
}

prep_worktree() {
  T=120 t git -C "$BASE_REPO" fetch -q origin main || log "fetch failed (using local origin/main)"
  if [ ! -e "$RUNDIR/.git" ]; then
    # A deleted run directory stays registered (and blocks `worktree add`)
    # until pruned; prune touches only worktrees whose directory is gone.
    git -C "$BASE_REPO" worktree prune >/dev/null 2>&1 || true
    git -C "$BASE_REPO" worktree add --detach "$RUNDIR" origin/main >/dev/null || { log "worktree add failed"; return 1; }
    log "recreated missing run worktree $RUNDIR from origin/main"
  else
    git -C "$RUNDIR" checkout -q --detach origin/main 2>/dev/null || log "worktree not clean; keeping current checkout"
  fi
  skills_sync
}

screen() {
  if [ -e "$STATE/managed/current.json" ] || [ -L "$STATE/managed/current.json" ]; then
    managed capture "$1"; return $?
  fi
  a capture "$1" --screen --plain 2>/dev/null
}

# Prefer a configured route whose Hub quota is fresh and above its provider
# reserve; when Hub quota is unavailable, use the locally configured engine
# list. Oncall has a narrower allowlist and a pinned model so a recovery cannot
# inherit Antigravity's Argon default or pick an unknown high-effort model.
quota_engine() {  # $1 preferred, $2 excluded route, $3 fallback preference
  local quota engines
  quota=$(HUB_CONFIG_FILE="${HUB_CONFIG_FILE:-$HOME/.config/agent-hub/cli.json}" T=30 t hub quota --json 2>/dev/null) || return 2
  engines=$(T=15 t a engines --json 2>/dev/null) || return 2
  printf '%s\n%s\n' "$quota" "$engines" | python3 -c '
import json, math, sys

preferred, excluded, fallback, role = sys.argv[1:5]
raw = sys.stdin.read()
decoder = json.JSONDecoder()
try:
    first = raw.lstrip()
    quota, end = decoder.raw_decode(first)
    engines_doc, _ = decoder.raw_decode(first[end:].lstrip())
except Exception:
    sys.exit(2)
if not isinstance(quota, dict) or "error" in quota or not isinstance(quota.get("pools"), list):
    # A 503 release_bootstrap stub and other unavailable/malformed responses do
    # not prove quota exhaustion. Let select_engine use the local engine list.
    sys.exit(2)

# Hub currently labels the Google quota pool "gemini". That is quota metadata;
# the only Google-family engine this watchdog selects is Antigravity.
allowed = {"antigravity": "gemini", "grok": "grok",
           "opencode": "go", "zcodex": "zai"}
aliases = {"gemini": "antigravity"}
def normalize_engine(value):
    value = value.strip().lower()
    return aliases.get(value, value)

configured = set()
def collect(value):
    if isinstance(value, dict):
        for key in ("name", "id", "engine"):
            item = value.get(key)
            if isinstance(item, str):
                configured.add(normalize_engine(item))
        for child in value.values():
            if isinstance(child, (dict, list)):
                collect(child)
    elif isinstance(value, list):
        for child in value:
            collect(child)
collect(engines_doc)

pools = quota.get("pools", []) if isinstance(quota, dict) else []
routes = {engine: [] for engine in allowed}
for pool in pools if isinstance(pools, list) else []:
    if not isinstance(pool, dict) or pool.get("routing") == "disabled":
        continue
    names = []
    for key in ("harness", "engines"):
        value = pool.get(key)
        if isinstance(value, list):
            names.extend(value)
    for value in names:
        if isinstance(value, str) and normalize_engine(value) in allowed:
            engine = normalize_engine(value)
            provider = pool.get("provider")
            if isinstance(provider, str) and provider.lower() == allowed[engine] and pool not in routes[engine]:
                routes[engine].append(pool)

def has_headroom(engine, pool):
    if pool.get("state") != "fresh" or pool.get("routing") == "disabled":
        return False
    # `depleted` describes burn pace, not exhausted quota. A fresh pool with
    # positive remaining quota is still usable even when usage is ahead of
    # its linear schedule; `limit_reached` and the remaining reserve are the
    # exhaustion signals for recovery routing.
    if pool.get("limit_reached") is True:
        return False
    remaining = pool.get("remaining_percent")
    if remaining is None and (pool.get("burn_status") == "unmetered" or pool.get("source") == "unmetered-engine"):
        return True
    if isinstance(remaining, bool) or not isinstance(remaining, (int, float)) or not math.isfinite(remaining):
        return False
    reserve = 5 if allowed[engine] == "grok" else 0
    return remaining > reserve

order = []
default_order = ("opencode", "antigravity", "grok", "zcodex") if role == "oncall" else ("antigravity", "opencode", "grok", "zcodex")
for candidate in (preferred, fallback, *default_order):
    candidate = normalize_engine(candidate)
    if candidate in allowed and candidate not in order:
        order.append(candidate)
excluded = normalize_engine(excluded)
for candidate in order:
    if candidate == excluded or candidate not in configured:
        continue
    matching = routes.get(candidate, [])
    # Provider families can contain multiple account pools. Any usable pool
    # is sufficient for routing to that engine.
    if matching and any(has_headroom(candidate, pool) for pool in matching):
        print(candidate)
        sys.exit(0)
sys.exit(1)
' "$1" "$2" "$3" "$ROLE"
}

local_engine() {  # $1 preferred, $2 excluded route, $3 fallback preference, $4 exact-only
  local engines
  engines=$(T=15 t a engines --json 2>/dev/null) || return 1
  printf '%s\n' "$engines" | python3 -c '
import json, sys

preferred, excluded, fallback, exact, role = sys.argv[1:6]
allowed = {"antigravity", "grok", "opencode", "zcodex"}
aliases = {"gemini": "antigravity"}
def normalize_engine(value):
    value = value.strip().lower()
    return aliases.get(value, value)

try:
    engines_doc = json.load(sys.stdin)
except Exception:
    sys.exit(1)

configured = set()
def collect(value):
    if isinstance(value, dict):
        for key in ("name", "id", "engine"):
            item = value.get(key)
            if isinstance(item, str):
                configured.add(normalize_engine(item))
        for child in value.values():
            if isinstance(child, (dict, list)):
                collect(child)
    elif isinstance(value, list):
        for child in value:
            collect(child)
collect(engines_doc)

preferred = normalize_engine(preferred)
if exact == "1":
    order = [preferred]
else:
    order = []
    default_order = ("opencode", "antigravity", "grok", "zcodex") if role == "oncall" else ("antigravity", "opencode", "grok", "zcodex")
    for candidate in (preferred, fallback, *default_order):
        candidate = normalize_engine(candidate)
        if candidate in allowed and candidate not in order:
            order.append(candidate)

excluded = normalize_engine(excluded)
# Prefer a different route after a failed recovery proof. If the only local
# engine is the excluded one, still recover instead of holding indefinitely.
for allow_excluded in (False, True):
    for candidate in order:
        if candidate not in allowed or candidate not in configured:
            continue
        if candidate == excluded and not allow_excluded:
            continue
        print(candidate)
        sys.exit(0)
sys.exit(1)
' "$1" "$2" "$3" "$4" "$ROLE"
}

enforce_oncall_route() {
  [ "$ROLE" = oncall ] || return 0
  case "$ENGINE" in
    opencode|antigravity|grok|zcodex) ;;
    *)
      log "oncall route '$ENGINE' is disallowed; using OpenCode Muse Spark"
      ENGINE=opencode
      ENGINE_SELECTED=0
      ;;
  esac
  case "$FALLBACK_ENGINE" in
    opencode|antigravity|grok|zcodex) ;;
    *) FALLBACK_ENGINE=antigravity ;;
  esac
}

select_engine() {
  local selected quota_status
  enforce_oncall_route
  if [ "$ENGINE_SELECTED" = 1 ]; then
    selected=$(local_engine "$ENGINE" "" "" 1) || {
      log "preselected engine is not a configured non-Claude aplexer engine; recovery held"
      return 1
    }
    ENGINE="$selected"
    return 0
  fi
  selected=$(quota_engine "$ENGINE" "$ENGINE_EXCLUDE" "$FALLBACK_ENGINE")
  quota_status=$?
  if [ "$quota_status" -eq 2 ]; then
    selected=$(local_engine "$ENGINE" "$ENGINE_EXCLUDE" "$FALLBACK_ENGINE" 0) || {
      log "Hub quota unavailable and no configured non-Claude aplexer engine is available; recovery held"
      return 1
    }
    log "Hub quota unavailable; using local engine $selected"
  elif [ "$quota_status" -ne 0 ]; then
    log "no configured non-Claude engine has fresh Hub quota headroom; recovery held"
    return 1
  elif [ "$selected" != "$ENGINE" ]; then
    log "engine preference unavailable; Hub quota selected $selected"
  fi
  ENGINE="$selected"
  ENGINE_SELECTED=1
}

# Hub-managed starts pin their route instead of letting the Hub picker draw from
# the general pool (which placed the standing oncall on claude/opus, intake
# ee09a602). Same preference as select_engine (ENGINE, FALLBACK_ENGINE, then the
# role default order, minus ENGINE_EXCLUDE), but mapped to exact Hub policies and
# decided by Hub quota alone, so the managed path never probes or launches a
# native aplexer engine. Grok has no Hub policy (and never codes), so it is not
# a managed route. Prints "<engine> <model> <effort|-> <policy>".
managed_route() {
  HUB_CONFIG_FILE="${HUB_CONFIG_FILE:-$HOME/.config/agent-hub/cli.json}" python3 -c '
import json, math, os, subprocess, sys, time
preferred, fallback, excluded, role, timeout_s = sys.argv[1:6]
deadline = time.monotonic() + float(timeout_s)
def spawn(args):
    try:
        return subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return None
def finish(proc):
    if proc is None:
        return False, ""
    try:
        out, _ = proc.communicate(timeout=max(0.01, deadline - time.monotonic()))
        return proc.returncode == 0, out.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        proc.kill(); proc.communicate()
        return False, ""
q_proc = spawn(["hub", "quota", "--json"])
m_proc = spawn(["hub", "models", "--json"])
quota_ok, raw_quota = finish(q_proc)
models_ok, raw_models = finish(m_proc)
# local engine name -> (Hub quota provider, Hub engine, model, effort, policy id, Hub model family)
routes = {
    "opencode": ("go", "go", "opencode-go/muse-ember-1.1", "-", "go-muse", "muse"),
    "antigravity": ("gemini", "antigravity", "gemini-4-hydrogen-medium", "medium", "antigravity-hydrogen-medium", "hydrogen"),
    "zcodex": ("zai", "zcodex", "glm-5.3-flash", "medium", "glm-flash-zcodex", "glm-flash"),
}
aliases = {"gemini": "antigravity", "go": "opencode"}
norm = lambda v: aliases.get(v.strip().lower(), v.strip().lower())

families = None
if models_ok:
    try:
        models_doc = json.loads(raw_models)
        if isinstance(models_doc, dict) and "error" not in models_doc and isinstance(models_doc.get("families"), list):
            families = [f for f in models_doc["families"] if isinstance(f, dict)]
    except Exception:
        families = None

def family_disabled(c):
    if families is None:
        return False
    _, _, model, _, policy, family_name = routes[c]
    model_l = model.lower()
    for f in families:
        f_aliases = [str(a).lower() for a in (f.get("aliases") or ()) if isinstance(a, str)]
        f_policies = [str(p) for p in (f.get("policy_routes") or ()) if isinstance(p, str)]
        if (str(f.get("family", "")).lower() == family_name
                or str(f.get("latest_model", "")).lower() == model_l
                or model_l in f_aliases
                or policy in f_policies):
            if f.get("status") != "active" or f.get("routable") is False:
                return True
    return False

refused = {norm(x) for x in os.environ.get("OPS_REFUSED_ENGINES", "").split() if x.strip()}
active_routes = {c: r for c, r in routes.items() if c not in refused and not family_disabled(c)}
if not active_routes:
    sys.exit(1)

default = ("opencode", "antigravity", "zcodex") if role == "oncall" else ("antigravity", "opencode", "zcodex")
order = []
for c in (preferred, fallback, *default):
    c = norm(c)
    if c in active_routes and c not in order and c != norm(excluded):
        order.append(c)
if not order:
    order = [c for c in default if c in active_routes]
if not order:
    sys.exit(1)

quota = None
if quota_ok:
    try:
        quota = json.loads(raw_quota)
    except Exception:
        quota = None
pools = quota.get("pools") if isinstance(quota, dict) and "error" not in quota else None
def emit(c):
    _, engine, model, effort, policy, _ = active_routes[c]
    print(engine, model, effort, policy); sys.exit(0)
if not isinstance(pools, list) or not pools:
    # Hub quota unavailable proves nothing about exhaustion: keep the preference.
    emit(order[0])
def pool_state(pool, provider):
    if pool.get("routing") == "disabled" or pool.get("credential_usable") is False:
        return "no"
    account = str(pool.get("account", "")).lower()
    state = pool.get("state")
    # Hub2 routing-pool.ts hard-excludes go-orin unless fresh and > 25% (assistant reserve).
    if account == "go-orin":
        if state != "fresh" or pool.get("limit_reached") is True:
            return "no"
        remaining = pool.get("remaining_percent")
        return "fresh" if not isinstance(remaining, bool) and isinstance(remaining, (int, float)) and math.isfinite(remaining) and remaining > 25 else "no"
    # Stale/unmeasured readings prove nothing about exhaustion: treat as unknown,
    # never as zero quota that skips active routes or holds recovery.
    if state in ("stale", "unknown", "unavailable"):
        return "unknown"
    if state in ("exhausted", "auth_expired") or pool.get("limit_reached") is True:
        return "no"
    if state != "fresh":
        return "unknown"
    remaining = pool.get("remaining_percent")
    if remaining is None and (pool.get("burn_status") == "unmetered" or pool.get("source") == "unmetered-engine"):
        return "fresh"
    # Hub2 routing-pool.ts enforces ENGINE_EXHAUSTED_FLOOR = 2% for gemini/antigravity.
    floor = 2 if provider == "gemini" else 0
    if not isinstance(remaining, bool) and isinstance(remaining, (int, float)) and math.isfinite(remaining):
        return "fresh" if remaining > floor else "no"
    return "unknown"
states = {}
for c in order:
    provider = active_routes[c][0]
    matching = [pool_state(pool, provider) for pool in pools if isinstance(pool, dict) and str(pool.get("provider", "")).lower() == provider]
    states[c] = "fresh" if "fresh" in matching else ("unknown" if "unknown" in matching else "no")
for target in ("fresh", "unknown"):
    for c in order:
        if states[c] == target:
            emit(c)
sys.exit(1)
' "$ENGINE" "$FALLBACK_ENGINE" "$ENGINE_EXCLUDE" "$ROLE" "${T:-30}" 9>&-
}

usage_limit_screen() {
  local captured
  captured=$(screen "$1") || return 1
  grep -qiE 'hit your weekly limit|weekly[[:space:]]+limit|limit to reset|usage limit' <<<"$captured"
}

oldest_oncall_inbox_item() {
  find "$REPORTS/inbox" -mindepth 1 -maxdepth 1 -type f -name '*.md' -printf '%T@\n' 2>/dev/null | sort -n | head -1 | cut -d. -f1
}

oncall_inbox_stalled() {
  [ "$ROLE" = oncall ] || return 1
  [[ "$MAX_ONCALL_INBOX_AGE" =~ ^[0-9]+$ ]] || return 1
  local oldest age now
  oldest=$(oldest_oncall_inbox_item)
  [[ "$oldest" =~ ^[0-9]+$ ]] || return 1
  age=$(session_age_seconds inbox) || age=
  now=$(date +%s)
  if [[ "$age" =~ ^[0-9]+$ ]] && [ "$oldest" -lt $((now-age)) ]; then oldest=$((now-age)); fi
  [ $((now-oldest)) -ge "$MAX_ONCALL_INBOX_AGE" ]
}

session_age_seconds() {
  local started=0 now
  if [ -f "$STATE/managed/current.json" ] && [ ! -L "$STATE/managed/current.json" ]; then
    started=$(python3 -c '
import json,sys
try:
    r=json.load(open(sys.argv[1]))
    if r.get("retired") is True:
        sys.exit(1)
    target=r.get("rebound") if isinstance(r.get("rebound"),dict) else r
    ts=target.get("at",r.get("replayed_at",r.get("started_at",0) if sys.argv[2] != "inbox" else 0))
    if isinstance(ts,int) and ts>0:
        print(ts)
except Exception:
    pass
' "$STATE/managed/current.json" "${1:-}" 2>/dev/null || echo 0)
  fi
  if ! [[ "$started" =~ ^[1-9][0-9]*$ ]]; then
    started=$(cat "$STATE/last_start" 2>/dev/null || echo 0)
  fi
  [[ "$started" =~ ^[1-9][0-9]*$ ]] || return 1
  now=$(date +%s)
  [ "$now" -ge "$started" ] && echo $((now - started)) || echo 0
}

rotate() {  # $1 = reason; graceful pre-deadline rotation (handoff note + inbox retained)
  local reason="${1:-planned pre-deadline rotation}"
  log "graceful rotation starting ($reason)"
  make_handoff "$reason"
  stop_old || return 1
  start
}

run_managed_start() {  # $1 = prompt; re-selects when Hub refuses a route with HTTP 400
  local prompt="$1" route refused="" last_refused rc attempt=0
  while [ "$attempt" -lt 3 ]; do
    attempt=$((attempt + 1))
    # Only a new/unpinned request uses the current route selection; a replay uses its saved route.
    if route=$(OPS_REFUSED_ENGINES="$refused" managed_route); then
      log "Hub-managed route pinned: $route"
    else
      route=""; log "no allowlisted non-Claude Hub route has quota headroom; a new start is held"
    fi
    printf '%s' "$prompt" | OPS_MANAGED_ROUTE="$route" managed start
    rc=$?
    [ "$rc" -eq 14 ] || return "$rc"
    last_refused=$(python3 -c '
import json,os,stat,sys
try:
    fd=os.open(sys.argv[1],os.O_RDONLY|os.O_NOFOLLOW)
    try:
        st=os.fstat(fd)
        if st.st_uid==os.getuid() and stat.S_ISREG(st.st_mode) and st.st_nlink==1 and stat.S_IMODE(st.st_mode)==0o600 and st.st_size<=32768:
            with os.fdopen(fd,"rb") as f:
                fd=-1
                v=json.loads(f.read()).get("last_refused_engine","")
                if v in ("go","antigravity","zcodex"):print(v)
    finally:
        if fd>=0:os.close(fd)
except Exception:
    pass' "$STATE/managed/current.json" 2>/dev/null)
    [ -n "$last_refused" ] || last_refused="${route%% *}"
    [ -n "$last_refused" ] || return 1
    case " $refused " in *" $last_refused "*) return 1 ;; esac
    refused="${refused:+$refused }$last_refused"
    log "Hub refused route on $last_refused with HTTP 400; re-selecting route"
  done
  return 1
}

start() {
  local current prompt
  prompt="Run the $ROLE check now: follow $RUNDIR/$SUB/hourly-check.md, starting with step 0 (skills sync, handoff, inbox). Hub scheduled prompts continue the recurring work for this role."
  [ "$ROLE" = orchestrator ] && prompt="Run the orchestrator tick now: follow $BRIEF (durable brief) and $RUNDIR/$SUB/CLAUDE.md; append one line to $TICKS. Hub scheduled prompts continue the recurring work for this role."
  # Intake 120ee511: the run worktree may have been deleted (disk hygiene)
  # after the ledger was written. A missing --cwd makes Hub reject start
  # with 400 workspace_unavailable, stranding the ledger as
  # submitted-but-unbound. Recreate it before any managed start that may submit.
  if [ ! -e "$RUNDIR/.git" ]; then prep_worktree || return 1; fi
  if [ -e "$STATE/managed/current.json" ] || [ -L "$STATE/managed/current.json" ]; then
    # Reconcile a prior submission. Only an absent, unbound request can replay.
    run_managed_start "$prompt"
    return $?
  fi
  current=$(find_session) || { log "legacy session census unconfirmed; no start"; return 1; }
  [ -z "$current" ] || { log "already running legacy session: $current; owner handoff required for adoption"; return 0; }
  prep_worktree || return 1
  run_managed_start "$prompt" || { log "Hub startup/delivery unconfirmed; request retained"; return 1; }
  echo "$prompt" > "$STATE/loop_command"
  log "Hub-managed startup brief delivered; Hub schedules provide recurring work"
}

stop_old() {
  if [ -e "$STATE/managed/current.json" ] || [ -L "$STATE/managed/current.json" ]; then
    managed stop || { log "owned STOP unconfirmed; no replacement"; return 1; }
    return 0
  fi
  local ids id
  ids=$(matching_sessions zombie) || { log "legacy session census failed"; return 1; }
  for id in $ids; do reap_zombie "$id" || return 1; done
  # Only verified zombies are cleared automatically; every other legacy record
  # (live, dead-but-unowned, starting, unknown) still needs owner retirement.
  ids=$(matching_sessions all) || { log "legacy session census failed"; return 1; }
  [ -z "$ids" ] || { log "unmanaged legacy role requires acknowledged owner retirement; no automatic kill/adoption"; return 1; }
}

make_handoff() {  # $1 = reason; keeps a hand-written handoff.md if it is newer than the last start
  local h="$REPORTS/handoff.md" ls_ts; ls_ts=$(cat "$STATE/last_start" 2>/dev/null || echo 0)
  if [ -f "$h" ] && [ "$(stat -c %Y "$h")" -gt "$ls_ts" ]; then log "using existing fresh handoff.md"; return; fi
  { echo "# Auto handoff ($(date -u +%FT%TZ)) reason: $1"
    echo "A previous $TAG session was restarted by the watchdog. Re-read CLAUDE.md, finish unprocessed inbox items, continue the loop."
    echo; echo "## Previous latest.md"; cat "$REPORTS/latest.md" 2>/dev/null || echo "(none)"
    echo; echo "## Previous NEEDS_ALEXEY.md"; cat "$REPORTS/NEEDS_ALEXEY.md" 2>/dev/null || echo "(none)"
    echo; echo "## Unprocessed inbox"; ls "$REPORTS/inbox" 2>/dev/null | grep -v '^processed$' || true
  } > "$h"
}

restart() {  # $1 = reason
  local now last; now=$(date +%s); last=$(cat "$STATE/last_start" 2>/dev/null || echo 0)
  if [ $((now-last)) -lt "$MIN_RESTART_GAP" ] && [ "${FORCE:-0}" != 1 ]; then log "restart suppressed: last start $((now-last))s ago"; return 1; fi
  make_handoff "${1:-manual}"; stop_old || return 1; start
}

# Hub credential hold (24 Dec 2026 outage). Every managed action goes through
# `hub`, so a rejected operator credential made each watchdog run end in the
# same generic managed_outcome_unconfirmed: 384 "recovery FAILED" runs, one
# inbox alert file per run, and nothing naming the credential. A rejected
# credential is not a recovery failure the watchdog can retry its way out of.
# It is a named hold: logged every run, alerted once per episode (and again
# every HUB_AUTH_REALERT seconds), never counted as a consecutive failure, and
# cleared by the first run whose probe reports a working login.
HUB_AUTH_MARK="$STATE/hub_auth_blocked"   # "<since epoch> <last alert epoch> <credential state>"
HUB_AUTH_HELD=0
HUB_AUTH_PROBE=""
# Prints ok, unavailable:<state> or unknown. Only a login the server rejected
# (revoked or expired) counts as unavailable. A timeout or an unreadable answer
# stays unknown so a slow Hub is never reported as a credential problem, and so
# does never_logged_in: a host that works through a non-human profile has no
# human login to lose. The probe reads the same config the managed calls use
# and prints no identity.
hub_auth_state() {
  # The first probe after a Hub call that timed out is itself unanswered (seen
  # live: 13 s and no verdict, then "expired" in under a second), and the
  # probe always follows such a call. One unanswered probe is therefore not the
  # final word: ask up to HUB_AUTH_PROBE_TRIES times and stop at the first verdict.
  local tries="${HUB_AUTH_PROBE_TRIES:-3}" verdict=unknown
  [[ "$tries" =~ ^[1-9]$ ]] || tries=3
  while [ "$tries" -gt 0 ]; do
    verdict=$(hub_auth_probe_once)
    [ "$verdict" = unknown ] || break
    tries=$((tries - 1))
  done
  echo "$verdict"
}
hub_auth_probe_once() {
  local out
  out=$(T="${HUB_AUTH_PROBE_TIMEOUT:-30}" t hub auth status --json 2>/dev/null) || true
  printf '%s' "$out" | python3 -c '
import json,sys
try:
    doc=json.loads(sys.stdin.read())
except Exception:
    print("unknown");sys.exit(0)
if type(doc) is not dict:
    print("unknown")
elif doc.get("logged_in") is True:
    print("ok")
elif doc.get("logged_in") is False and doc.get("state") in ("revoked","expired"):
    print("unavailable:"+doc["state"])
else:
    print("unknown")' 2>/dev/null || echo unknown
}
hub_auth_clear() {
  [ -e "$HUB_AUTH_MARK" ] || return 0
  local since=0; read -r since _ < "$HUB_AUTH_MARK" 2>/dev/null || true
  [[ "$since" =~ ^[0-9]+$ ]] || since=$(date +%s)
  rm -f "$HUB_AUTH_MARK" "$HOME/tmp/agent-reports/oncall/inbox/watchdog-$ROLE-hub-auth.md"
  log "Hub auth hold cleared after $(( $(date +%s) - since ))s; normal recovery resumes"
}
hub_auth_hold() {  # $1 = credential state
  local now since="" last_alert=0 detail="$1" native="unbound" alert
  now=$(date +%s)
  if [ -r "$HUB_AUTH_MARK" ]; then read -r since last_alert _ < "$HUB_AUTH_MARK" || true; fi
  [[ "$since" =~ ^[0-9]+$ ]] || since=$now
  [[ "$last_alert" =~ ^[0-9]+$ ]] || last_alert=0
  # Local read only: tells the operator whether the bound pane is still alive
  # while Hub cannot be asked. It never starts, stops or adopts anything.
  if [ -f "$STATE/managed/current.json" ] && [ ! -L "$STATE/managed/current.json" ]; then
    native=$(python3 -c '
import json,re,sys
try:
    r=json.load(open(sys.argv[1]))
    b=(r.get("rebound") if isinstance(r.get("rebound"),dict) else r).get("binding") or {}
    n=b.get("native")
    print(n if isinstance(n,str) and re.fullmatch(r"[0-9a-f-]{36}",n) else "unbound")
except Exception:
    print("unbound")' "$STATE/managed/current.json" 2>/dev/null) || native=unbound
    if [ "$native" != unbound ]; then
      if T=15 t a status "$native" --json 2>/dev/null | python3 -c '
import json,sys
s=json.load(sys.stdin)
sys.exit(0 if s.get("phase")=="running" and s.get("worker_alive") is True else 1)' 2>/dev/null; then
        native="$native running locally"
      else
        native="$native not running locally"
      fi
    fi
  fi
  local realert="${HUB_AUTH_REALERT:-21600}"; [[ "$realert" =~ ^[0-9]+$ ]] || realert=21600
  if [ $((now - last_alert)) -ge "$realert" ]; then
    alert="ops-watchdog: $TAG recovery is HELD because the Hub credential in ${HUB_CONFIG_FILE:-$HOME/.config/agent-hub/cli.json} is $detail (held since $(date -u -d "@$since" +%FT%TZ)). The watchdog cannot inspect, stop or start the role without it. Operator action: hub auth login. The hold clears itself on the first watchdog run after login works."
    printf '\n[%s] %s\n' "$(date -u +%FT%TZ)" "$alert" >> "$HOME/tmp/agent-reports/orchestrator/NEEDS_ALEXEY.md"
    # One fixed file per role: rewritten, never one new file per run.
    printf '%s\n' "$alert" > "$HOME/tmp/agent-reports/oncall/inbox/watchdog-$ROLE-hub-auth.md"
    log "ALERT: $alert"
    last_alert=$now
  fi
  printf '%s %s %s\n' "$since" "$last_alert" "$detail" > "$HUB_AUTH_MARK"
  log "HELD hub_auth_unavailable: Hub credential is $detail for $((now - since))s; managed session $native; no recovery attempted and no failure counted; clears itself once \`hub auth status\` reports a login"
  HUB_AUTH_HELD=1
}
# True when this run is (or stays) in the credential hold. Probes at most once
# per run. An inconclusive probe keeps an existing hold but never opens one.
hub_auth_blocked() {
  [ "$HUB_AUTH_HELD" = 1 ] && return 0
  [ -n "$HUB_AUTH_PROBE" ] || HUB_AUTH_PROBE=$(hub_auth_state)
  case "$HUB_AUTH_PROBE" in
    unavailable:*) hub_auth_hold "${HUB_AUTH_PROBE#unavailable:}"; return 0 ;;
    ok) hub_auth_clear; return 1 ;;
    *) if [ -e "$HUB_AUTH_MARK" ]; then hub_auth_hold "unconfirmed (probe inconclusive, last known rejected)"; return 0; fi; return 1 ;;
  esac
}

restart_failed() {  # $1 = Hub report state
  # A rejected Hub credential is a hold, not another consecutive failure.
  if hub_auth_blocked; then return 1; fi
  local n; n=$(( $(failures) + 1 )); echo "$n" > "$STATE/restart_failures"
  log "recovery FAILED ($n consecutive)"
  # Alert on the second failure, then every ALERT_EVERY-th: one new inbox file
  # per 3-minute run buried the oncall inbox under 384 copies of one alert.
  local every="${ALERT_EVERY:-20}"; [[ "$every" =~ ^[1-9][0-9]*$ ]] || every=20
  if [ "$n" -eq 2 ] || { [ "$n" -gt 2 ] && [ $((n % every)) -eq 0 ]; }; then
    local alert="ops-watchdog: $TAG automatic recovery failed $n consecutive times; inspect $STATE and journalctl --user -u ops-watchdog.service"
    # Append: preserve unrelated human requests. Durable inbox works even while
    # both sessions are dead; no unsolicited keystrokes into a busy agent pane.
    printf '\n[%s] %s\n' "$(date -u +%FT%TZ)" "$alert" >> "$HOME/tmp/agent-reports/orchestrator/NEEDS_ALEXEY.md"
    printf '%s\n' "$alert" > "$HOME/tmp/agent-reports/oncall/inbox/watchdog-$ROLE-$(date +%s)-$$.md"
    log "ALERT: $alert"
  fi
  hub_report "${1:-restart_failed}"
  return 1
}

# Start recovery path $1 and arm its proof. Path 2 is a different new session: the
# fallback engine plus a fresh handoff, for a session that starts but never ticks.
recover() {  # $1 = path, $2 = reason, $3 = engine whose proof failed (optional)
  local path="$1" reason="$2" failed_engine="${3:-}" saved="$ENGINE" saved_exclude="$ENGINE_EXCLUDE" saved_selected="$ENGINE_SELECTED" rc=0
  if [ "$path" = 2 ]; then
    ENGINE="$FALLBACK_ENGINE"
    # Older proof records contain only due + path; preserve their preference-based exclusion.
    ENGINE_EXCLUDE="${failed_engine:-$saved}"
  else
    ENGINE_EXCLUDE="$failed_engine"
  fi
  ENGINE_SELECTED=0
  if FORCE=1 restart "$reason (Hub-managed recovery path $path)"; then arm_proof "$path" hub; hub_report recovering
  else rc=1; fi
  ENGINE="$saved"; ENGINE_EXCLUDE="$saved_exclude"; ENGINE_SELECTED="$saved_selected"
  [ "$rc" = 0 ] || restart_failed restart_failed
}

# Returns 0 when no proof is pending or it just passed; 2 while still inside the window;
# 1 after handling a failed proof (next recovery path started).
check_proof() {
  [ -f "$STATE/proof_due" ] || return 0
  local due path failed_engine now ls_ts first; read -r due path failed_engine < "$STATE/proof_due"; now=$(date +%s)
  ls_ts=$(cat "$STATE/last_start" 2>/dev/null || echo 0)
  if first=$(tick_in_window "$ls_ts" "${due:-0}"); then
    rm -f "$STATE/proof_due"; echo 0 > "$STATE/restart_failures"
    log "recovery proven: fresh tick $((first-ls_ts))s after start (path ${path:-1})"; return 0
  fi
  local id; id=$(find_session) || id=""
  if [ "$now" -le "${due:-0}" ] && [ -n "$id" ]; then log "recovery pending proof: session=$id, $((due-now))s left"; hub_report proof_pending; return 2; fi
  # No tick inside the window (none, or only a late one): the recovery failed its proof
  # and the next recovery path starts, as AC2 requires. A credential hold keeps
  # the pending proof and starts nothing: the next path could not run either.
  if hub_auth_blocked; then return 1; fi
  rm -f "$STATE/proof_due"
  log "recovery proof FAILED (path ${path:-1}): no tick within ${PROOF_WINDOW}s after start${id:+ (session $id alive)}"
  restart_failed proof_failed
  local next=2; [ "${path:-1}" = 2 ] && next=1
  recover "$next" "no tick within ${PROOF_WINDOW}s after recovery path ${path:-1}" "$failed_engine" || true
  return 1
}

# Fix-on-failure dedup for oncall (intake ee09a602 AC5): a Hub2 worker token has
# intake:read only for its own/parent intakes, so `hub intake list` returns 403
# inside the session. The watchdog runs with the operator's Hub login and
# publishes the unfinished intakes of OPS_INTAKE_PROJECTS here; the session reads
# the file before filing a new fix intake. Best effort: never changes a check.
intake_snapshot() {
  [ "$ROLE" = oncall ] && [ "${OPS_INTAKE_SNAPSHOT:-1}" = 1 ] || return 0
  local out="$STATE/open-intakes.json" tmp project status
  if [ -f "$out" ] && [ $(( $(date +%s) - $(stat -c %Y "$out" 2>/dev/null || echo 0) )) -lt "${INTAKE_SNAPSHOT_AGE:-600}" ]; then return 0; fi
  tmp=$(mktemp "$STATE/.open-intakes.XXXXXX") || return 0
  for project in ${OPS_INTAKE_PROJECTS:-alexeygrigorev/agent-hub}; do
    for status in open queued running needs_attention failed completed-awaiting-review; do
      T=30 t hub intake list --project "$project" --status "$status" --all >>"$tmp" 2>/dev/null \
        || { log "open-intake snapshot skipped ($project $status unavailable)"; rm -f "$tmp"; return 0; }
      printf '\n' >>"$tmp"
    done
  done
  python3 - "$tmp" <<'PY_SNAPSHOT' || { log "open-intake snapshot skipped (malformed list)"; rm -f "$tmp"; return 0; }
import json,sys,time
path=sys.argv[1];raw=open(path).read();decoder=json.JSONDecoder();items=[];i=0
while True:
    while i<len(raw) and raw[i].isspace():i+=1
    if i>=len(raw):break
    page,i=decoder.raw_decode(raw,i)
    for row in page['items']:
        items.append({k:row.get(k) for k in ('id','project','title','status','priority','session_id','updated_at')})
doc={'generated_at':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()),'source':'ops-watchdog hub intake list','items':items}
open(path,'w').write(json.dumps(doc,indent=1)+'\n')
PY_SNAPSHOT
  chmod 600 "$tmp" && mv -f "$tmp" "$out"
}

check() {
  mkdir -p "$HOME/tmp/agent-reports/orchestrator" "$HOME/tmp/agent-reports/oncall/inbox"
  HUB_AUTH_HELD=0; HUB_AUTH_PROBE=""
  # An open credential hold is re-probed first: while it lasts, the Hub calls
  # below cannot succeed and each one only spends its retry budget.
  if [ -e "$HUB_AUTH_MARK" ] && hub_auth_blocked; then return 0; fi
  local rc=0
  check_role || rc=$?
  # A hold is reported, alerted and self-clearing; it is not a failed unit run.
  [ "$HUB_AUTH_HELD" = 1 ] && return 0
  return "$rc"
}

check_role() {
  intake_snapshot
  local id managed_status=0
  if [ -e "$STATE/managed/current.json" ] || [ -L "$STATE/managed/current.json" ]; then
    # Resume the keyed brief and reconcile Hub's oncall binding without a start.
    managed resume >/dev/null
    managed_status=$?
    if [ "$managed_status" = 10 ]; then
      log "owned terminal Hub session; qualified STOP required before replacement"
      recover 1 "owned terminal Hub session"; return
    fi
    if [ "$managed_status" = 13 ]; then
      log "managed start needs submission; preserving its request key"
      if ! start; then restart_failed start_unconfirmed; return 1; fi
      managed_status=12
    fi
    if [ "$managed_status" = 11 ]; then
      local ls_ts; ls_ts=$(cat "$STATE/last_start" 2>/dev/null || echo 0); [[ "$ls_ts" =~ ^[0-9]+$ ]] || ls_ts=0
      if [ $(( $(date +%s) - ls_ts )) -lt "$PROOF_WINDOW" ]; then
        log "managed start pending in Hub ($(( $(date +%s) - ls_ts ))s since start); not a failure"; return 0
      fi
      log "managed start still pending after ${PROOF_WINDOW}s"; restart_failed start_pending; return 1
    fi
    [ "$managed_status" = 0 ] || [ "$managed_status" = 12 ] || { log "managed reconciliation unconfirmed"; restart_failed census_failed; return 1; }
  fi
  id=$(find_session) || { log "session census failed"; restart_failed census_failed; return 1; }
  if [ -n "$id" ] && usage_limit_screen "$id"; then
    log "STALLED session=$id: provider usage limit screen"
    recover 1 "provider usage limit screen"; return
  fi
  # Give a newly rebound session time to handle the inbox after its kickoff.
  if [ -n "$id" ] && [ "$managed_status" != 12 ] && oncall_inbox_stalled; then
    local oldest; oldest=$(oldest_oncall_inbox_item)
    log "STALLED session=$id: oncall inbox has an unprocessed item aged $(( $(date +%s)-oldest ))s"
    recover 1 "oncall inbox item older than ${MAX_ONCALL_INBOX_AGE}s"; return
  fi
  if [ "$ROLE" = orchestrator ]; then
    check_proof; case $? in 1) return 1 ;; 2) return 0 ;; esac
    id=$(find_session) || { log "session census failed"; restart_failed census_failed; return 1; }
  fi
  if [ -n "$id" ] && [ "$ROLE" = orchestrator ]; then
    # progress check: a live process is not proof of work; the tick log must be fresh
    # (grace = MAX_TICK_AGE after a start)
    local now ls_ts tk; now=$(date +%s); ls_ts=$(cat "$STATE/last_start" 2>/dev/null || echo 0)
    tk=$(tick_mtime); [ "$tk" -lt "$ls_ts" ] && tk=$ls_ts
    if [ $((now-tk)) -ge "$MAX_TICK_AGE" ]; then
      log "STALLED session=$id: no tick for $((now-tk))s"
      recover 1 "no tick for $((now-tk))s (stalled)"; return
    fi
    arm_timer deadline "$((tk + MAX_TICK_AGE - now))"
  fi
  if [ -n "$id" ] && [[ "$MAX_SESSION_AGE" =~ ^[1-9][0-9]*$ ]]; then
    local age
    if age=$(session_age_seconds) && [[ "$age" =~ ^[0-9]+$ ]] && [ "$age" -ge "$MAX_SESSION_AGE" ]; then
      log "ROTATE session=$id: age ${age}s >= ${MAX_SESSION_AGE}s (pre-deadline graceful rotation)"
      if rotate "planned pre-deadline rotation (age ${age}s >= ${MAX_SESSION_AGE}s)"; then
        local new_id; new_id=$(find_session) || new_id=""
        if [ -n "$new_id" ]; then
          echo 0 > "$STATE/restart_failures"
          log "rotated session=$new_id"; hub_report ok; return 0
        fi
      fi
      restart_failed rotate_failed; return 1
    fi
  fi
  if [ -n "$id" ]; then
    echo 0 > "$STATE/restart_failures"
    log "OK session=$id"; hub_report ok; return 0
  fi
  log "DEAD (no live worker)"
  if [ "$ROLE" = orchestrator ]; then recover 1 "session process dead/missing"; return; fi
  if restart "session process dead/missing"; then
    id=$(find_session) || id=""
    if [ -n "$id" ]; then
      echo 0 > "$STATE/restart_failures"
      log "restarted session=$id"; return 0
    fi
  fi
  restart_failed
}

# One lifecycle implementation shared by startup, watchdog and inbox delivery.
# Absence of this ledger permits legacy READ/status only, never implicit adoption.
managed() {
  python3 - "$ROLE" "$STATE" "$RUNDIR/$SUB" "$INTAKE" "$TAG" "$@" 3<&0 9>&- <<'PY_MANAGED'
import hashlib,json,os,pathlib,re,stat,subprocess,sys,time,uuid,select
role,state,requested,intake,name,action,*arguments=sys.argv[1:]
root=pathlib.Path(state)/'managed'; current=root/'current.json'; project='alexeygrigorev/agent-hub'
deadline=time.monotonic()+({'stop':60,'queue-send':7}.get(action,150))
REBOUND_INBOX_GRACE=600
# Hub2 records a clean native exit as completed-awaiting-review. The review
# status does not keep the worker alive or replace our qualified STOP check.
TERMINAL_STATES=('failed','stopped','completed','completed-awaiting-review','expired')
# Hub2's public session row stays pending through native bind and first activity.
PENDING_START_STATES=('pending','queued','offered','claimed','starting')
class Unknown(Exception):pass
class SessionMissing(Unknown):pass
class StartReplay(Unknown):pass
class AckUnconfirmed(Unknown):pass
class IntakeAlreadyAssigned(Unknown):pass
class StartRefused400(Unknown):pass
class DispatchRefused(Unknown):
    # The standing intake's dispatch names a session this run could not confirm.
    # The detail names the failed check so the journal does not hide it.
    def __init__(self,detail):super().__init__(detail);self.detail=detail
class StopRefused(Unknown):
    # Hub answered the STOP with an explicit 409 session_not_running: the
    # session is already terminal on the Hub side and can take no fresh STOP.
    pass
def require(value):
    if not value:raise Unknown()
def uid(value):
    require(type(value) is str and re.fullmatch(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}',value));return value
def stable_id(prefix,key):
    h=hashlib.sha256(json.dumps([prefix,project,intake,key],separators=(',',':')).encode()).hexdigest()
    return h[:8]+'-'+h[8:12]+'-5'+h[13:16]+'-a'+h[17:20]+'-'+h[20:32]
def trusted_parents():
    fd=os.open('/',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        for part in pathlib.Path(state).parts[1:]:
            child=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd);os.close(fd);fd=child
            st=os.fstat(fd);require(st.st_uid in (0,os.getuid()) and not st.st_mode&0o022)
    finally:os.close(fd)
def private(path,directory=False):
    s=path.lstat();require(not stat.S_ISLNK(s.st_mode) and s.st_uid==os.getuid())
    require(stat.S_ISDIR(s.st_mode) if directory else stat.S_ISREG(s.st_mode) and s.st_nlink==1)
    require(stat.S_IMODE(s.st_mode)==(0o700 if directory else 0o600))
def syncdir():
    fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:os.fsync(fd)
    finally:os.close(fd)
def exclusive(path,raw):
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    try:
        with os.fdopen(fd,'wb') as stream:stream.write(raw);stream.flush();os.fsync(stream.fileno())
    except BaseException:raise
    syncdir()
def save(record):
    temporary=root/('.write-'+uuid.uuid4().hex)
    exclusive(temporary,(json.dumps(record,sort_keys=True)+'\n').encode())
    if os.path.lexists(current):private(current)
    os.replace(temporary,current);syncdir()
def load():
    private(root,True);private(current);require(current.stat().st_size<=32768)
    r=json.loads(current.read_bytes());require(type(r) is dict and r.get('v')==1)
    require((r.get('role'),r.get('intake'),r.get('requested'),r.get('project'))==(role,intake,requested,project))
    require(type(r.get('key')) is str and re.fullmatch(r'ops-[a-z]+-[0-9a-f]{32}',r['key']))
    require(r.get('id')==stable_id('hub2-start-session-v1',r['key']))
    require(r.get('operation')==stable_id('hub2-start-operation-v1',r['key']))
    return r
def call(argv,timeout=20):
    remaining=deadline-time.monotonic();require(remaining>0)
    try:p=subprocess.run(['hub',*argv],capture_output=True,timeout=min(timeout,remaining),check=False)
    except (OSError,subprocess.TimeoutExpired):raise Unknown() from None
    if p.returncode!=0:
        # A generic/transport STOP failure retains custody (no replacement).
        # Only Hub's explicit 409 session_not_running refusal proves the
        # session is already terminal and authorizes retiring the ledger
        # (intake 120ee511). The CLI prints that code to stderr, e.g.
        # "Session HTTP request failed with status 409 (session_not_running)".
        try:err=p.stderr.decode('utf8','replace')
        except Exception:err=''
        # Ignore CLI notices, but never combine contradictory HTTP outcomes.
        prefix='Session HTTP request failed with status '
        lines=[line for line in err.splitlines() if line.startswith(prefix)]
        line=lines[0] if len(lines)==1 else ''
        if argv[:2] in (['sessions','start'],['sessions','stop']):
            key=argv[argv.index('--key')+1]
            line=line.removesuffix(f' (reconcile with --key {key} via show/commands)')
        if argv[:2]==['sessions','start']:
            refusal=re.match(r'Session HTTP request failed with status ([45][0-9]{2})(?: \(([a-z0-9_]{1,80})\))?',line)
            if refusal:print(refusal.group(),file=sys.stderr)
            if line.startswith(prefix+'409 (intake_already_assigned)'):raise IntakeAlreadyAssigned()
            if any(item.startswith(prefix+'400') for item in lines):
                # eligibleCandidates rejects an inactive family before commitDraw
                # or a dispatch saga. No other 400 proves a pre-draw rejection.
                if 'reconcile with --key' not in line and re.fullmatch(r'Session HTTP request failed with status 400 \(model_family_not_active\)(?:; stage: start)?(?:; detail: [^\r\n]{1,300})?',line):
                    raise StartRefused400()
                print('unverified start 400; retaining key and route for reconciliation',file=sys.stderr)
        if argv[:2]==['sessions','stop'] and line==prefix+'409 (session_not_running)':
            raise StopRefused()
        # Intake 120ee511 live shape is 404 (route_not_found); also accept the
        # bare not_found / session_not_found variants so a renamed Hub code
        # still rebinds instead of deadlocking on managed_outcome_unconfirmed.
        if argv[:2]==['sessions','show'] and re.fullmatch(
            r'Session HTTP request failed with status 404 \((?:route_not_found|session_not_found|not_found)\)(?:; cause: Hub has no session with this id visible to this credential\..*)?',line
        ):raise SessionMissing()
        raise Unknown() from None
    require(len(p.stdout)<=65536)
    try:
        result=json.loads(p.stdout);require(type(result) is dict);return result
    except (ValueError,UnicodeError):raise Unknown() from None
def managed_target(r):
    return r.get('rebound',r)
def session_identity(r,session_id,operation_pattern,extra_requested=None):
    result=call(['sessions','show',uid(session_id)]);s=result.get('session',result)
    require(type(s) is dict and s.get('id')==session_id and s.get('intake_id')==intake and s.get('project_id')==r['project'])
    operation=s.get('operation_id');require(type(operation) is str and re.fullmatch(operation_pattern,operation))
    require(s.get('managed') is True and type(s.get('epoch')) is int and s['epoch']>=1)
    machine=s.get('machine_id');require(machine==r.get('target_machine'));require(type(machine) is str and re.fullmatch(r'[A-Za-z0-9_.-]{1,80}',machine))
    resolved=s.get('workspace');require(type(resolved) is str and len(resolved)<=1024 and resolved.startswith('/') and not any(ord(c)<32 for c in resolved))
    digest=hashlib.sha256(json.dumps({'intake_id':intake,'project_id':r['project']},sort_keys=True).encode()).hexdigest()
    require(resolved==requested or re.fullmatch(r'/[^\0]*?/\.local/hub-worktrees/'+digest,resolved))
    require(not any(x in ('.','..') for x in resolved.split('/')))
    # A watchdog start pins --cwd to `requested` (the run workspace). Hub's
    # dispatcher instead launches the standing intake from the enrolled
    # checkout and binds it to this intake's hub-worktrees/<digest> worktree
    # beneath that checkout (requested_workspace=/home/alexey/work/agent-hub
    # for the live continuations). Requiring requested_workspace==requested
    # there made every rebind refuse with "does not match the intake
    # dispatch" while the dispatcher session ran, deadlocking recovery.
    # Accept the dispatcher's own requested workspace (passed only from the
    # canonical dispatch in rebind, and carried in the rebound record), or
    # any requested workspace whose bound worktree is exactly this intake's
    # digest worktree beneath it. The operation/intake/project checks above
    # and the dispatch machine/epoch/native match in rebind are the custody
    # proof; a foreign requested workspace fails all three forms.
    req_ws=s.get('requested_workspace')
    require(req_ws==requested or (extra_requested is not None and req_ws==extra_requested)
            or (type(req_ws) is str and len(req_ws)<=1024 and resolved==req_ws+'/.local/hub-worktrees/'+digest))
    native=s.get('native_id');require(native is None or uid(native))
    return s,{'machine':machine,'epoch':s['epoch'],'native':native,'resolved':resolved}
def intake_clear_for_start(task,r):
    # A 404 can hide a session. The standing intake may still name the
    # previous worker, but must never name this request or a live dispatch.
    if task.get('status') not in ('open','failed') or 'session_id' not in task:return False
    dispatch=task.get('dispatch')
    if dispatch is None:return task['session_id'] is None
    return (type(dispatch) is dict and dispatch.get('state') in ('failed','stopped','completed','expired')
            and uid(dispatch.get('id'))==task['session_id'] and dispatch['id']!=r['id'])
def rebind(r,allow_replay):
    require(role=='oncall' and r.get('submitted') is True and r.get('stop_requested') is False)
    # The standing intake's current dispatch identifies its successor even
    # when the watchdog's separate start never materialized in Hub.
    task=call(['intake','show',intake]).get('intake')
    require(type(task) is dict and task.get('id')==intake and task.get('project')==project)
    dispatch=task.get('dispatch')
    if allow_replay and r.get('rebound') is None and r.get('binding') is None and r.get('assignment') is None:
        if intake_clear_for_start(task,r):raise StartReplay()
    require(type(dispatch) is dict and dispatch.get('state')=='running')
    session_id=uid(dispatch.get('id'))
    require(task.get('session_id')==session_id and session_id!=managed_target(r)['id'])
    operation=dispatch.get('attempt_operation_id')
    require(type(operation) is str and re.fullmatch(r'[0-9a-f-]{36}:(0|[1-9][0-9]{0,3})',operation))
    uid(operation.split(':')[0])
    extra_requested=dispatch.get('requested_workspace')
    if not (type(extra_requested) is str and len(extra_requested)<=1024 and extra_requested.startswith('/')):extra_requested=None
    try:s,binding=session_identity(r,session_id,re.escape(operation),extra_requested)
    except SessionMissing:raise DispatchRefused(f'dispatch session {session_id} is not visible to this credential') from None
    except Unknown:raise DispatchRefused(f'dispatch session {session_id} does not match the intake dispatch') from None
    # Hub's dispatcher may run the standing intake as a headless task session
    # (its bounded continuation of an unfinished role). The canonical intake's
    # dispatch already proves this is the role's live session; interactivity is
    # not custody, and refusing it paged every tick for a session that ran.
    if s.get('state')!='running':raise DispatchRefused(f'dispatch session {session_id} is {s.get("state")}, not running')
    uid(binding['native'])
    if (dispatch.get('machine_id'),dispatch.get('epoch'),dispatch.get('native_id'))!=(binding['machine'],binding['epoch'],binding['native']):
        raise DispatchRefused(f'dispatch session {session_id} does not match the intake dispatch') from None
    r['rebound']={'id':session_id,'operation':operation,'binding':binding,'at':int(time.time()),'requested_workspace':s.get('requested_workspace')}
    # Hub refuses send to a headless session (409 headless_send_refused): the
    # dispatcher's own prompt drives it, so the watchdog brief is not retried.
    r['brief_sent']=s.get('interactive') is not True
    save(r)
    print(f"rebound missing managed oncall request {r['id']} to {session_id}",file=sys.stderr)
    print(f"dispatch session {session_id} read by this credential: state={s['state']} operation={operation} native={binding['native']} interactive={s.get('interactive') is True}",file=sys.stderr)
    return s
def view(r,allow_rebind=False,allow_replay=False):
    chosen=managed_target(r)
    operation_pattern=re.escape(chosen['operation'])
    if chosen is r:
        # A watchdog start owns the base operation and any decimal attempt.
        operation_pattern+=r'(:(0|[1-9][0-9]{0,3}))?'
    extra_requested=chosen.get('requested_workspace') if chosen is not r else None
    try:s,candidate=session_identity(r,chosen['id'],operation_pattern,extra_requested)
    except SessionMissing:
        if not allow_rebind:raise
        return rebind(r,allow_replay)
    bound=chosen.get('binding')
    if chosen is not r:
        require(bound==candidate)
        return s
    machine=candidate['machine'];native=candidate['native']
    assignment={'machine':machine,'epoch':s['epoch']}
    if r.get('assignment') is not None:require(r['assignment']==assignment)
    else:r['assignment']=assignment;save(r)
    if bound is not None:require(bound==candidate)
    # A worker can exit between assignment and our first running poll.
    # Pin its verified native identity before STOP, even on a terminal row.
    # This never proves retirement or permits replacing an existing binding.
    elif s.get('state')=='running' or (native and s.get('state') in (*TERMINAL_STATES,'lost')):
        uid(native);r['binding']=candidate;save(r)
    return s
def read_body():
    mode=os.fstat(3).st_mode;require(stat.S_ISFIFO(mode) or stat.S_ISREG(mode))
    body=bytearray()
    while True:
        remaining=deadline-time.monotonic();require(remaining>0)
        ready,_,_=select.select([3],[],[],remaining);require(ready)
        part=os.read(3,min(4096,16385-len(body)))
        if not part:break
        body.extend(part);require(len(body)<=16384)
    require(body);bytes(body).decode('utf8');return bytes(body)
def brief(r):
    f=root/(r['key']+'.brief');private(f);raw=f.read_bytes();require(len(raw)<=16384 and hashlib.sha256(raw).hexdigest()==r['brief_sha256']);return raw
def deliver_brief(r):
    # The host can wait for an interactive turn to settle, submit the prompt,
    # and verify it cleared the composer. That took 42s in an oncall recovery.
    deliver(r,brief(r),r['key']+'-brief',ack_timeout=90 if role=='oncall' else 30)
    r['brief_sent']=True
    save(r)
def deliver(r,body,key,wait=True,*,ack_timeout=30):
    s=view(r);require(s.get('state')=='running' and managed_target(r).get('binding') is not None)
    require(type(key) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{1,120}',key))
    # Body is private stdin, not a command argument or a log field.
    argv=['sessions','send',managed_target(r)['id'],'--body-file','-','--key',key]
    if not wait:
        receipt=call_with_body(argv,body)
        require(type(receipt.get('command_id')) is str and receipt['command_id'])
        return
    remaining=deadline-time.monotonic();require(remaining>0)
    try:
        result=call_with_body([*argv,'--wait','--timeout',str(min(ack_timeout,remaining))],body,timeout=ack_timeout+5)
    except Unknown:
        raise AckUnconfirmed() from None
    receipt=result.get('command_wait') or {}
    # Hub2 acks a delivered prompt as {'delivery':'native_acknowledged'} (host wake_send);
    # the older {'outcome':'delivered'} shape stays accepted. Same rule as hub2/public/index.html.
    ack=receipt.get('ack') or {}
    if not (receipt.get('state')=='acked' and type(ack) is dict and (ack.get('outcome')=='delivered' or ack.get('delivery')=='native_acknowledged')):
        raise AckUnconfirmed()
    view(r)
def call_with_body(argv,body,*,timeout=35):
    remaining=deadline-time.monotonic();require(remaining>0)
    try:p=subprocess.run(['hub',*argv],input=body,capture_output=True,timeout=min(timeout,remaining))
    except (OSError,subprocess.TimeoutExpired):raise Unknown() from None
    require(p.returncode==0 and len(p.stdout)<=65536)
    result=json.loads(p.stdout);require(type(result) is dict);return result
def submit_start(r):
    route=r['route']
    engine,model,effort,policy=(route[field] for field in ('engine','model','effort','policy'))
    require(engine in ('go','antigravity','zcodex') and effort in (None,'low','medium'))
    require(re.fullmatch(r'[A-Za-z0-9_./-]{1,128}',model) and not re.search(r'opus|sonnet|fable|haiku|claude|argon|astra|high|max',model,re.I))
    require(re.fullmatch(r'[a-z0-9-]{1,80}',policy))
    if r['submitted']:r['replayed_at']=int(time.time())
    r['submitted']=True
    r.pop('last_refused_engine',None)
    save(r) # record the attempt before any possible submission
    # The exact request key, route and workspace make replay idempotent.
    argv=['sessions','start','--repo',project,'--cwd',requested,'--name',name,'--machine',r['target_machine'],'--interactive','--purpose','implement','--intake-task-id',intake,'--key',r['key'],
          '--engine',engine,'--model',model,*(['--effort',effort] if effort else []),'--reason','ops-watchdog '+role+' pinned route '+policy+' (non-Claude, non-Astra, no high effort)','--no-wait']
    try:call(argv)
    except IntakeAlreadyAssigned:
        # Hub's dispatcher already runs this standing intake. No new session is
        # needed: the view below binds this ledger to that live dispatch instead
        # of failing the recovery for a session that is running.
        print(f'intake_already_assigned: the dispatcher owns the {role} session; binding to its live dispatch',file=sys.stderr)
    except StartRefused400:
        # A refusal on replay cannot rule out an earlier accepted start.
        # A hidden session also looks missing, so require a clear intake too.
        try:
            require(all(r.get(k) is None for k in ('binding','assignment','rebound')))
            require(not r['stop_requested'])
            try:call(['sessions','show',uid(r['id'])])
            except SessionMissing:pass
            else:raise Unknown()
            task=call(['intake','show',intake]).get('intake')
            require(type(task) is dict and task.get('id')==intake and task.get('project')==project)
            require(intake_clear_for_start(task,r))
        except Unknown:
            print('route refusal without confirmed absence; retaining key and route',file=sys.stderr)
            raise
        else:
            old_key=r['key']
            raw_brief=brief(r)
            new_key='ops-'+role+'-'+uuid.uuid4().hex
            exclusive(root/(new_key+'.brief'),raw_brief)
            r['key']=new_key
            r['id']=stable_id('hub2-start-session-v1',new_key)
            r['operation']=stable_id('hub2-start-operation-v1',new_key)
            r['submitted']=False
            r.pop('route',None)
            r.pop('replayed_at',None)
            r['last_refused_engine']=engine
            save(r)
            try:(root/(old_key+'.brief')).unlink();syncdir()
            except OSError:pass
        raise
    except Unknown:pass # The receipt may have been lost. Reconcile through Hub.
try:
    trusted_parents()
    if action=='start':
        prompt=read_body()
        if not root.exists():root.mkdir(mode=0o700)
        private(root,True)
        if os.path.lexists(current):
            r=load()
            if r.get('retired') is True:
                exclusive(root/(r['key']+'.retired.json'),(json.dumps(r,sort_keys=True)+'\n').encode())
                current.unlink();syncdir()
            else:require(r.get('retired') is False)
        if not os.path.lexists(current):
            target=os.environ.get('OPS_HUB_MACHINE','hetzner-aplexer');require(type(target) is str and re.fullmatch(r'[A-Za-z0-9_.-]{1,80}',target))
            key='ops-'+role+'-'+uuid.uuid4().hex
            exclusive(root/(key+'.brief'),prompt)
            r={'target_machine':target,'started_at':int(time.time()),'v':1,'role':role,'intake':intake,'requested':requested,'project':project,'key':key,'id':stable_id('hub2-start-session-v1',key),'operation':stable_id('hub2-start-operation-v1',key),'submitted':False,'retired':False,'binding':None,'assignment':None,'brief_sha256':hashlib.sha256(prompt).hexdigest(),'brief_sent':False,'stop_requested':False}
            save(r)
            marker=pathlib.Path(state)/('.last_start-'+key)
            fd=os.open(marker,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
            with os.fdopen(fd,'w') as stream:stream.write(str(r['started_at'])+'\n');stream.flush();os.fsync(stream.fileno())
            os.replace(marker,pathlib.Path(state)/'last_start')
            parent=os.open(state,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
            try:os.fsync(parent)
            finally:os.close(parent)
        r=load()
        if r['submitted'] is False:
            # Pinned non-Claude route (session-ctl managed_route): the general
            # picker pool may draw claude/opus, Argon, Astra or high effort.
            route=os.environ.get('OPS_MANAGED_ROUTE','').split()
            require(len(route)==4)
            engine,model,effort,policy=route
            r['route']={'engine':engine,'model':model,'effort':None if effort=='-' else effort,'policy':policy}
            submit_start(r)
        allow_replay=role=='oncall'
        while True:
            try:s=view(r,allow_rebind=True,allow_replay=allow_replay)
            except StartReplay:
                submit_start(r)
                allow_replay=False
                continue
            if s.get('state')=='running':break
            require(s.get('state') in PENDING_START_STATES and deadline-time.monotonic()>1)
            time.sleep(min(1,deadline-time.monotonic()))
        if not r['brief_sent']:
            deliver_brief(r)
        print(managed_target(r)['binding']['native'])
    elif action in ('inspect','reconcile','resume'):
        r=load()
        if r['retired']:sys.exit(0)
        if action=='resume' and r.get('submitted') is False:sys.exit(13)
        try:s=view(r,allow_rebind=action in ('reconcile','resume'),allow_replay=action=='resume')
        except StartReplay:sys.exit(13)
        if action=='resume' and s.get('state') in (*TERMINAL_STATES,'lost'):
            # Typed control result only: a terminal row is NOT retirement proof.
            # The watchdog must still obtain a fresh owned qualified Hub STOP.
            sys.exit(10)
        if action=='resume' and s.get('state') in PENDING_START_STATES:
            # Hub has not launched it yet: not a reconciliation failure (the
            # watchdog bounds how long a start may stay pending).
            print(s.get('state'));sys.exit(11)
        require(s.get('state')=='running' and managed_target(r).get('binding') is not None)
        if action=='resume' and not r['brief_sent']:
            try:deliver_brief(r)
            except AckUnconfirmed:
                # Session is already running and bound; an unconfirmed brief ack
                # (e.g. a prior terminal failed send on the same key) must not
                # trip managed_outcome_unconfirmed on watchdog check.
                print('brief_ack_unconfirmed; session running and bound',file=sys.stderr)
        print(managed_target(r)['binding']['native'])
        if action=='resume' and 'rebound' in r and time.time()-managed_target(r)['at']<REBOUND_INBOX_GRACE:sys.exit(12)
    elif action in ('send','queue-send'):
        body=read_body()
        wait=action=='send'
        bind_wait=int(os.environ.get('OPS_SEND_BIND_WAIT','60' if wait else '0'))
        bind_deadline=min(deadline,time.monotonic()+max(0,bind_wait))
        while True:
            r=load();require(not r['retired'])
            s=view(r,allow_rebind=wait)
            if s.get('state')=='running' and managed_target(r).get('binding') is not None:break
            require(wait and s.get('state') in PENDING_START_STATES and bind_deadline-time.monotonic()>0.5)
            time.sleep(min(1,bind_deadline-time.monotonic()))
        if not wait:
            deliver(r,body,arguments[0],wait=False);print('queued')
        else:
            try:
                deliver(r,body,arguments[0],wait=True);print('delivered')
            except AckUnconfirmed:
                # Session is bound & running, but immediate ACK did not arrive in time;
                # enqueue durably with the same idempotency key so Hub delivers once ready.
                deliver(r,body,arguments[0],wait=False);print('queued');sys.exit(10)
    elif action=='capture':
        r=load();s=view(r);binding=managed_target(r).get('binding')
        require(s.get('state')=='running' and binding is not None and binding['native']==arguments[0])
        result=call(['sessions','capture',managed_target(r)['id'],'--screen','--max-bytes','16384','--timeout','20'],25)
        receipt=result.get('command_wait') or {};ack=receipt.get('ack') or {};require(receipt.get('state')=='acked' and type(ack) is dict and ack.get('outcome') in (None,'delivered')) # Hub2 capture acks carry the text only
        text=ack.get('capture');require(type(text) is str and len(text.encode())<=16384);print(text)
    elif action=='stop':
        r=load()
        if r['retired']:sys.exit(0)
        s=view(r);session_id=managed_target(r)['id'];require(managed_target(r).get('binding') is not None or s.get('native_id') is None)
        already_terminal=s.get('state') in TERMINAL_STATES or s.get('stop_confirmed') is True
        # Once the session is terminal, an earlier unconfirmed <key>-stop would be
        # replayed by Hub forever instead of evaluating 409 session_not_running.
        stop_key=r['key']+'-stop-'+uuid.uuid4().hex if already_terminal else r['key']+'-stop'
        r['stop_requested']=True;save(r)
        # Hub2 refuses to stop a session with activity in the last 10 minutes unless a reason is
        # given (409 stop_reason_required); a role recovery stop always states one.
        # Already-terminal sessions cannot take a fresh STOP: Hub refuses with
        # 409 session_not_running (intake 120ee511). Retire only on exactly
        # that explicit refusal; any other failure (transport, unknown, or a
        # different 409 such as stop_reason_required) retains custody for
        # reconcile, so a natural exit never authorizes a restart as a
        # confirmed stop.
        try:result=call(['sessions','stop',session_id,'--key',stop_key,'--reason','ops role recovery: '+name+' restart by session-ctl','--wait','--timeout',str(max(0.01,deadline-time.monotonic()))],60)
        except StopRefused:
            if not already_terminal:raise
            try:after=view(r)
            except Unknown:raise
            if after.get('state') in TERMINAL_STATES or after.get('stop_confirmed') is True:
                r['retired']=True;r['stopped_native']=after.get('native_id');save(r);sys.exit(0)
            raise
        except Unknown:raise
        stopped=result.get('stop_wait') or {};require(stopped.get('id')==session_id and (stopped.get('state')=='stopped' or stopped.get('stop_confirmed') is True))
        after=view(r);require((after.get('state')=='stopped' or after.get('stop_confirmed') is True) and after.get('state') in (*TERMINAL_STATES,'lost'))
        r['retired']=True;r['stopped_native']=after.get('native_id');save(r)
    else:raise Unknown()
except StartRefused400:
    print('managed_route_refused_400; cleared saved route for re-selection, no native fallback',file=sys.stderr);sys.exit(14)
except (Unknown,OSError,ValueError,TypeError,KeyError) as caught:
    if isinstance(caught,DispatchRefused):print('managed refusal: '+caught.detail,file=sys.stderr)
    print('managed_outcome_unconfirmed; retain owned request and reconcile, no native fallback',file=sys.stderr);sys.exit(1)
PY_MANAGED
}

case "$CMD" in
  start) role_lock || exit 75; start ;;
  ensure|check) role_lock || exit 75; check ;;
  status) role_lock || exit 75; id=$(find_session); [ -n "$id" ] && { log "running $id"; echo "attach: a attach $id   (or: a open $TAG --workspace $RUNDIR)"; } || { log "not running"; exit 1; } ;;
  restart) role_lock || exit 75; FORCE=1 restart "manual" ;;
  rotate) role_lock || exit 75; rotate "manual graceful rotation" ;;
  handoff-restart)  # called BY the session itself after writing handoff.md; detaches so it survives the kill
    FORCE=1 setsid nohup bash -c "sleep 5; '$0' $ROLE restart" >>"$STATE/restart.log" 2>&1 < /dev/null 9>&- & log "restart scheduled in 5s" ;;
  reconcile-only) role_lock || exit 75; managed reconcile ;;
  managed-send) role_lock || exit 75; managed send "${3:-}" ;;
  managed-queue-send) ROLE_LOCK_WAIT=1 role_lock || exit 75; managed queue-send "${3:-}" ;;
  skills-sync) refresh_rundir; skills_sync ;;
  *) echo "unknown command $CMD" >&2; exit 64 ;;
esac
