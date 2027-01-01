#!/usr/bin/env python3
"""Hub2 host session hygiene: safely stop stale idle unmanaged aplexer sessions.

Replaces the legacy Hub1-dependent agent-orphan-sweeper (which failed closed
with HTTP 401 / hub_unreadable after Hub1 retirement and missed `waiting`
sessions). Runs standalone with stdlib only.

Safety invariants:
- Dry-run by default; pass `--apply` to stop sessions.
- Hub2-managed sessions (tag `task-hub2-*`/`hub2-*`, labels `hub.managed=true`
  or `hub.session`, or active in the local Hub2 host journal) are NEVER stopped.
- Explicit keep-open markers (`~/.config/agent-hub/keep-open-sessions`:
  `tag:<glob>` or >=8-char native id prefix) are NEVER stopped. A marker names
  a session; `workspace:<path>` is ignored, because one shared directory once
  protected every session ever started in it.
- Only sessions in `reported_state` in (`idle`, `waiting`) whose idle duration
  (conservatively measured from both `reported_state_at_ms` and
  `last_activity_ms`) exceeds `--idle-hours` (default 6h) AND whose git
  workspace is positively proven clean (no uncommitted files excluding
  `.aplexer-tasks/`, remote present, 0 unpushed commits) are stopped.
- A workspace outside any git repository has no commits to lose, and a stop
  leaves its files in place. Such a session is stopped after `--idle-hours`
  when another session started it, and after `--no-repo-idle-hours` (default
  24h) when a person may have.
- Sessions with uncommitted/unpushed work, or whose git state cannot be read,
  are report-only (unless their workspace is missing past `--grace-hours`).
- Stops always use `aplexer kill <id> --keep-record --grace-ms 10000`; records,
  history, worktrees and branches are never deleted.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any, Callable

DEFAULT_IDLE_HOURS = 6.0
DEFAULT_NO_REPO_IDLE_HOURS = 24.0
DEFAULT_GRACE_HOURS = 2.0
DEFAULT_MAX_STOPS = 25
DEFAULT_KEEP_OPEN_PATH = "~/.config/agent-hub/keep-open-sessions"
DEFAULT_STATE_PATH = "~/.local/state/agent-hub/session-hygiene.json"
STATE_VERSION = 1

SESSION_ID_RE = re.compile(r"^[0-9a-fA-F-]{8,64}$")
IDLE_REPORTED_STATES = frozenset({"idle", "waiting"})
TOOL_EVIDENCE_DIRS = (".aplexer-tasks/",)
ACTIVE_JOURNAL_STATES = ("launching", "running", "aborting", "deadline_stopping")


def _ms(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return float(value)
    return None


def load_keep_open(path: str | None) -> list[str]:
    """Explicit keep-open markers, one per line: native id (>=8-char prefix)
    or `tag:<glob>`. `#` starts a comment."""
    if not path:
        return []
    try:
        with open(os.path.expanduser(path), "r", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return []
    return [line.split("#", 1)[0].strip() for line in lines if line.split("#", 1)[0].strip()]


def keep_open(row: dict[str, Any], markers: list[str]) -> bool:
    sid = row.get("id") if isinstance(row.get("id"), str) else ""
    tag = row.get("tag") if isinstance(row.get("tag"), str) else ""
    for marker in markers:
        if marker.startswith("tag:"):
            if tag and fnmatch.fnmatchcase(tag, marker[4:]):
                return True
        elif sid and len(marker) >= 8 and sid.startswith(marker):
            return True
    return False


def load_active_journal_native_ids(journal_path: str | None) -> set[str]:
    """Read active native_ids from a Hub2 host journal SQLite DB (read-only)."""
    if not journal_path:
        return set()
    expanded = os.path.expanduser(journal_path)
    if not os.path.isfile(expanded):
        return set()
    con = None
    try:
        con = sqlite3.connect(f"file:{expanded}?mode=ro", uri=True, timeout=2.0)
        placeholders = ",".join("?" for _ in ACTIVE_JOURNAL_STATES)
        rows = con.execute(
            f"SELECT native_id FROM launches WHERE state IN ({placeholders}) AND native_id IS NOT NULL",
            ACTIVE_JOURNAL_STATES,
        ).fetchall()
        return {str(r[0]).strip().lower() for r in rows if isinstance(r[0], str) and r[0].strip()}
    except sqlite3.Error:
        return set()
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass


def is_hub2_managed(row: dict[str, Any], active_journal_ids: set[str] | None = None) -> bool:
    """True when a native session is owned by Hub2 and must not be reaped here."""
    sid = row.get("id")
    if isinstance(sid, str) and active_journal_ids and sid.strip().lower() in active_journal_ids:
        return True
    tag = row.get("tag")
    if isinstance(tag, str) and (tag.startswith("task-hub2-") or tag.startswith("hub2-")):
        return True
    labels = row.get("labels")
    if isinstance(labels, dict):
        if str(labels.get("hub.managed", "")).lower() == "true":
            return True
        if labels.get("hub.session") or labels.get("hub_session_id"):
            return True
    return False


def workspace_missing(path: Any) -> bool:
    """True when workspace/cwd is positively absent. Unknown -> False."""
    if not isinstance(path, str) or not path:
        return False
    if path.endswith(" (deleted)"):
        try:
            return not os.path.exists(path)
        except OSError:
            return True
    try:
        return not os.path.isdir(path)
    except OSError:
        return True


def native_missing(row: dict[str, Any]) -> bool:
    ws = row.get("workspace")
    cwd = row.get("cwd")
    if isinstance(ws, str) and ws and workspace_missing(ws):
        return True
    if isinstance(cwd, str) and cwd.endswith(" (deleted)") and not os.path.exists(cwd):
        return True
    return False


def idle_seconds(row: dict[str, Any], now: float) -> float | None:
    """Conservative idle seconds for `idle` or `waiting` sessions.

    Uses the most recent (smallest idle duration) of `reported_state_at_ms`
    and `last_activity_ms` so active I/O prevents premature reaping even if
    the engine's reported state timestamp is older.
    """
    if row.get("reported_state") not in IDLE_REPORTED_STATES:
        return None
    candidates: list[float] = []
    for key in ("reported_state_at_ms", "last_activity_ms"):
        ts = _ms(row.get(key))
        if ts is not None:
            candidates.append(max(0.0, now - ts / 1000.0))
    if not candidates:
        return None
    return min(candidates)


def recently_working(row: dict[str, Any], now: float, window_s: float) -> bool:
    if row.get("reported_state") != "working":
        return False
    ts = _ms(row.get("reported_state_at_ms")) or _ms(row.get("last_activity_ms"))
    return ts is None or (now - ts / 1000.0) < window_s


def git_work_state(
    path: Any,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Check whether a workspace is a clean, fully pushed git worktree.

    `clean` is True only on positive proof; False lists uncommitted/unpushed
    work; None means unknown (not git, no remote, or git error).
    """
    run = runner or (
        lambda argv: subprocess.run(argv, capture_output=True, text=True, timeout=15, check=False)
    )
    if not isinstance(path, str) or not path or not os.path.isdir(path):
        return {"clean": None, "why": "workspace_missing"}

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return run(["git", "-C", path, *args])

    try:
        inside = git("rev-parse", "--is-inside-work-tree")
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            return {"clean": None, "why": "not_git"}
        branch_p = git("rev-parse", "--abbrev-ref", "HEAD")
        branch = branch_p.stdout.strip() if branch_p.returncode == 0 else "?"
        status = git("status", "--porcelain=v1", "--untracked-files=normal")
        if status.returncode != 0:
            return {"clean": None, "why": "git_status_failed", "branch": branch}
        dirty = [
            line[3:]
            for line in status.stdout.splitlines()
            if line.strip() and not line[3:].startswith(TOOL_EVIDENCE_DIRS)
        ]
        remotes = git("remote")
        if remotes.returncode != 0 or not remotes.stdout.strip():
            return {
                "clean": False if dirty else None,
                "why": "no_remote",
                "branch": branch,
                "uncommitted": len(dirty),
                "uncommitted_paths": dirty[:5],
            }
        ahead_p = git("rev-list", "--count", "HEAD", "--not", "--remotes")
        if ahead_p.returncode != 0:
            return {"clean": None, "why": "git_rev_list_failed", "branch": branch}
        ahead = int(ahead_p.stdout.strip() or "0")
        state: dict[str, Any] = {
            "branch": branch,
            "uncommitted": len(dirty),
            "uncommitted_paths": dirty[:5],
            "unpushed_commits": ahead,
        }
        state["clean"] = not dirty and ahead == 0
        state["why"] = "clean" if state["clean"] else "unsaved_work"
        return state
    except Exception:
        return {"clean": None, "why": "git_error"}


def _work_detail(state: dict[str, Any]) -> str:
    parts = [f"branch={state.get('branch', '?')}", f"git={state.get('why')}"]
    if state.get("uncommitted"):
        parts.append(f"uncommitted={state['uncommitted']}")
    if state.get("unpushed_commits"):
        parts.append(f"unpushed={state['unpushed_commits']}")
    return " ".join(parts)


def load_state(path: str | None) -> dict[str, float]:
    if not path:
        return {}
    try:
        with open(os.path.expanduser(path), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("first_missing_at"), dict):
            return {
                k: float(v)
                for k, v in data["first_missing_at"].items()
                if isinstance(k, str) and isinstance(v, (int, float))
            }
    except (OSError, ValueError):
        pass
    return {}


def save_state(path: str | None, first_missing: dict[str, float]) -> None:
    if not path:
        return
    expanded = os.path.expanduser(path)
    try:
        parent = os.path.dirname(expanded)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = expanded + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"version": STATE_VERSION, "first_missing_at": first_missing}, fh)
        os.replace(tmp, expanded)
    except OSError:
        pass


def plan_session(
    row: dict[str, Any],
    *,
    now: float,
    first_missing_at: float | None,
    grace_s: float,
    idle_s: float,
    markers: list[str],
    active_journal_ids: set[str],
    git_fn: Callable[[Any], dict[str, Any]],
    no_repo_idle_s: float = DEFAULT_NO_REPO_IDLE_HOURS * 3600.0,
) -> tuple[str, str, str]:
    """Return `(action, reason, detail)` where action is `ok|wait|report|stop`."""
    if is_hub2_managed(row, active_journal_ids):
        return "ok", "hub2_managed", ""
    if keep_open(row, markers):
        return "report", "keep_open", ""
    if native_missing(row):
        if first_missing_at is None or (now - first_missing_at) < grace_s:
            return "wait", "worktree_missing", f"grace_h={grace_s / 3600:g}"
        if recently_working(row, now, grace_s):
            return "wait", "worktree_missing", "working"
        return "stop", "worktree_missing", ""
    idle = idle_seconds(row, now)
    if idle is None or idle < idle_s:
        return "ok", "active", ""
    ws = row.get("workspace") or row.get("cwd")
    state = git_fn(ws)
    if state.get("clean") is True:
        return "stop", "idle_finished", f"idle_h={idle / 3600:.1f} {_work_detail(state)}"
    if state.get("clean") is False:
        return "report", "idle_unsaved_work", f"idle_h={idle / 3600:.1f} {_work_detail(state)}"
    if state.get("why") == "not_git" and (row.get("parent_session") or idle >= no_repo_idle_s):
        return "stop", "idle_no_repository", f"idle_h={idle / 3600:.1f} git=not_git"
    return "report", "idle_work_state_unknown", f"idle_h={idle / 3600:.1f} git={state.get('why')}"


def keep_record_kill(row: dict[str, Any], aplexer_bin: str = "aplexer") -> bool:
    """Stop one native session cleanly while keeping its record and history."""
    proc = subprocess.run(
        [aplexer_bin, "kill", str(row.get("id")), "--keep-record", "--grace-ms", "10000"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return proc.returncode == 0


def read_memory_pressure_pct(meminfo_path: str = "/proc/meminfo") -> tuple[float | None, float | None]:
    """Return `(ram_used_pct, swap_used_pct)` from `/proc/meminfo` (Linux)."""
    try:
        with open(meminfo_path, "r", encoding="ascii") as fh:
            text = fh.read(65536)
    except OSError:
        return None, None
    vals: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in ("MemTotal:", "MemAvailable:", "SwapTotal:", "SwapFree:"):
            try:
                vals[parts[0]] = int(parts[1])
            except ValueError:
                pass
    ram_pct = None
    if vals.get("MemTotal:", 0) > 0 and "MemAvailable:" in vals:
        ram_pct = max(0.0, min(100.0, (vals["MemTotal:"] - vals["MemAvailable:"]) * 100.0 / vals["MemTotal:"]))
    swap_pct = None
    if vals.get("SwapTotal:", 0) > 0 and "SwapFree:" in vals:
        swap_pct = max(0.0, min(100.0, (vals["SwapTotal:"] - vals["SwapFree:"]) * 100.0 / vals["SwapTotal:"]))
    return ram_pct, swap_pct


def sweep_sessions(
    *,
    sessions: list[dict[str, Any]],
    now: float | None = None,
    grace_hours: float = DEFAULT_GRACE_HOURS,
    idle_hours: float = DEFAULT_IDLE_HOURS,
    no_repo_idle_hours: float = DEFAULT_NO_REPO_IDLE_HOURS,
    state_path: str | None = None,
    markers: list[str] | None = None,
    active_journal_ids: set[str] | None = None,
    apply: bool = False,
    stop_fn: Callable[[dict[str, Any]], bool] | None = None,
    git_fn: Callable[[Any], dict[str, Any]] | None = None,
    max_stops: int = DEFAULT_MAX_STOPS,
    out: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Bounded hygiene pass over running native aplexer sessions."""
    emit = out or (lambda msg: print(msg, flush=True))
    now_v = now if isinstance(now, (int, float)) else time.time()
    grace_s = max(0.0, float(grace_hours) * 3600.0)
    idle_s = max(0.0, float(idle_hours) * 3600.0)
    first_missing = load_state(state_path)
    journal_ids = set(active_journal_ids or ())
    marker_list = list(markers or ())

    running = [
        r for r in sessions
        if isinstance(r, dict)
        and isinstance(r.get("id"), str)
        and SESSION_ID_RE.match(r["id"])
        and (r.get("phase") == "running" or r.get("state") == "running")
    ]
    # Sort oldest-idle first so pressure relief reaps the stalest sessions first.
    running.sort(key=lambda r: _ms(r.get("last_activity_ms")) or _ms(r.get("reported_state_at_ms")) or 0.0)

    git_cache: dict[str, dict[str, Any]] = {}
    base_git_fn = git_fn or git_work_state

    def cached_git(ws: Any) -> dict[str, Any]:
        if isinstance(ws, str) and ws:
            if ws not in git_cache:
                git_cache[ws] = base_git_fn(ws)
            return git_cache[ws]
        return base_git_fn(ws)

    counts: dict[str, Any] = {
        "running": len(running),
        "ok": 0,
        "hub2_managed": 0,
        "wait": 0,
        "report": 0,
        "stop": 0,
        "would_stop": 0,
        "stopped": 0,
        "failed": 0,
        "deferred": 0,
    }
    seen: set[str] = set()
    stops = 0
    for row in running:
        sid = row["id"]
        seen.add(sid)
        if native_missing(row):
            first_missing.setdefault(sid, now_v)
        else:
            first_missing.pop(sid, None)
        try:
            action, reason, detail = plan_session(
                row,
                now=now_v,
                first_missing_at=first_missing.get(sid),
                grace_s=grace_s,
                idle_s=idle_s,
                markers=marker_list,
                active_journal_ids=journal_ids,
                git_fn=cached_git,
                no_repo_idle_s=max(idle_s, float(no_repo_idle_hours) * 3600.0),
            )
        except Exception:
            action, reason, detail = "report", "plan_error", ""
        if action == "ok":
            counts["ok"] += 1
            if reason == "hub2_managed":
                counts["hub2_managed"] += 1
            continue
        line = f"session_hygiene session={sid} tag={row.get('tag')} reason={reason}"
        if detail:
            line += f" {detail}"
        if action in ("wait", "report"):
            counts[action] += 1
            emit(f"{line} action={'wait' if action == 'wait' else 'report-only'}")
            continue
        counts["stop"] += 1
        if not apply:
            counts["would_stop"] += 1
            emit(f"{line} action=would-stop dry_run=true")
            continue
        if stops >= max_stops:
            counts["deferred"] += 1
            emit(f"{line} action=deferred max_stops={max_stops}")
            continue
        stops += 1
        try:
            ok = bool((stop_fn or keep_record_kill)(row))
        except Exception:
            ok = False
        counts["stopped" if ok else "failed"] += 1
        emit(f"{line} action={'stopped' if ok else 'stop-failed'}")

    for sid in list(first_missing):
        if sid not in seen:
            del first_missing[sid]
    save_state(state_path, first_missing)
    return counts


def run_hygiene(
    *,
    apply: bool = False,
    idle_hours: float = DEFAULT_IDLE_HOURS,
    no_repo_idle_hours: float = DEFAULT_NO_REPO_IDLE_HOURS,
    grace_hours: float = DEFAULT_GRACE_HOURS,
    max_stops: int = DEFAULT_MAX_STOPS,
    keep_open_file: str = DEFAULT_KEEP_OPEN_PATH,
    state_path: str | None = DEFAULT_STATE_PATH,
    journal_path: str | None = None,
    aplexer_bin: str = "aplexer",
    min_ram_used_pct: float | None = None,
    min_swap_used_pct: float | None = None,
    sessions: list[dict[str, Any]] | None = None,
    out: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Entry point for CLI, systemd timer, and RAM-admission trigger."""
    if min_ram_used_pct is not None or min_swap_used_pct is not None:
        ram_pct, swap_pct = read_memory_pressure_pct()
        ram_trigger = min_ram_used_pct is not None and ram_pct is not None and ram_pct >= min_ram_used_pct
        swap_trigger = min_swap_used_pct is not None and swap_pct is not None and swap_pct >= min_swap_used_pct
        if not (ram_trigger or swap_trigger):
            return {
                "skipped": True,
                "reason": "below_pressure_threshold",
                "ram_used_pct": round(ram_pct, 1) if ram_pct is not None else None,
                "swap_used_pct": round(swap_pct, 1) if swap_pct is not None else None,
            }
    if sessions is None:
        proc = subprocess.run(
            [aplexer_bin, "list", "--json"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"aplexer list failed (rc={proc.returncode})")
        data = json.loads(proc.stdout)
        sessions = data.get("sessions", []) if isinstance(data, dict) else data
        if not isinstance(sessions, list):
            raise RuntimeError("aplexer list returned non-list payload")
    return sweep_sessions(
        sessions=sessions,
        grace_hours=grace_hours,
        idle_hours=idle_hours,
        no_repo_idle_hours=no_repo_idle_hours,
        state_path=state_path,
        markers=load_keep_open(keep_open_file),
        active_journal_ids=load_active_journal_native_ids(journal_path),
        apply=apply,
        stop_fn=lambda row: keep_record_kill(row, aplexer_bin),
        max_stops=max(0, max_stops),
        out=out,
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Hub2 host session hygiene for idle unmanaged aplexer sessions.")
    p.add_argument("--idle-hours", type=float, default=float(os.environ.get("HUB2_SESSION_IDLE_HOURS", DEFAULT_IDLE_HOURS)))
    p.add_argument("--no-repo-idle-hours", type=float, default=DEFAULT_NO_REPO_IDLE_HOURS)
    p.add_argument("--grace-hours", type=float, default=float(os.environ.get("HUB2_SESSION_GRACE_HOURS", DEFAULT_GRACE_HOURS)))
    p.add_argument("--max-stops", type=int, default=int(os.environ.get("HUB2_SESSION_MAX_STOPS", DEFAULT_MAX_STOPS)))
    p.add_argument("--keep-open-file", default=os.environ.get("ORPHAN_KEEP_OPEN_FILE", DEFAULT_KEEP_OPEN_PATH))
    p.add_argument("--state-path", default=os.environ.get("HUB2_SESSION_HYGIENE_STATE", DEFAULT_STATE_PATH))
    p.add_argument("--journal-path", default=os.environ.get("HUB2_HOST_JOURNAL_PATH"))
    p.add_argument("--aplexer-bin", default=os.environ.get("APLEXER_BIN", "aplexer"))
    p.add_argument("--min-ram-used-pct", type=float, default=None)
    p.add_argument("--min-swap-used-pct", type=float, default=None)
    p.add_argument("--sessions-json", default=None, help="Prepared aplexer list JSON file (or - for stdin).")
    p.add_argument("--apply", action="store_true", help="Stop eligible sessions (default is dry-run).")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    sessions = None
    if args.sessions_json == "-":
        sessions = json.load(sys.stdin)
    elif args.sessions_json:
        with open(args.sessions_json, "r", encoding="utf-8") as fh:
            sessions = json.load(fh)
    if isinstance(sessions, dict):
        sessions = sessions.get("sessions", [])
    result = run_hygiene(
        apply=args.apply,
        idle_hours=args.idle_hours,
        no_repo_idle_hours=args.no_repo_idle_hours,
        grace_hours=args.grace_hours,
        max_stops=args.max_stops,
        keep_open_file=args.keep_open_file,
        state_path=args.state_path,
        journal_path=args.journal_path,
        aplexer_bin=args.aplexer_bin,
        min_ram_used_pct=args.min_ram_used_pct,
        min_swap_used_pct=args.min_swap_used_pct,
        sessions=sessions,
    )
    try:
        from agent_hub_host._release import HOST_VERSION
        result["host_version"] = HOST_VERSION
    except ImportError:  # A source checkout has no stamped release.
        pass
    print(json.dumps(result, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
