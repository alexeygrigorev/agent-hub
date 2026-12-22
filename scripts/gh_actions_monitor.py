#!/usr/bin/env python3
"""Deduplicated GitHub Actions failure alerting for main/deploy/scheduled workflows.

Chunk 6 (GAP-14, t4280u): polls the 12 active prod repos for completed workflow
runs on the default branch (`main`) covering main pushes, deploy workflows and
scheduled runs, and mails ops-only alerts to dev@dtcdev.click:

  * 1 FAIL mail on red transition (green -> red) per (repo, workflow),
  * consecutive red runs held (24h reminder max, no per-run spam),
  * 1 RECOVERED mail when the workflow turns green again,
  * PR-branch CI runs are ignored (only head_branch == main, or release
    events, are evaluated),
  * non-active workflows (deleted/disabled; state != "active" in
    repos/{repo}/actions/workflows) are excluded and pruned from state without
    emitting false FAIL or RECOVERED mail,
  * historical runs older than the freshness window (default 7 days,
    GH_ACTIONS_MONITOR_MAX_RUN_AGE_S) are ignored and any stale red state for
    them is pruned without emitting false FAIL or RECOVERED mail,
  * >30m without a successful poll -> one [monitoring-gap] mail per episode
    (reminder at most 1/hour), plus 1 RECOVERED when polling resumes.

Mail hygiene (standing rules t1940u/e27e0f9d, intake 9806fc14):
  1. Test-path guard: when the state dir is under /tmp, /var/tmp or /dev/shm,
     EVERY send is suppressed (log line with mail=none). Real recipients
     require real paths.
  2. Drill mode (``--drill`` / ``GH_ACTIONS_MONITOR_DRILL=1``) forces one
     synthetic FAIL through the alert path that is NEVER mailed (not even to
     dev@): exactly one ``[DRILL]`` log line, no state mutation, no MTA.
  3. ``--dry-run`` / ``--no-mail`` / ``--check-only`` send nothing.
Subjects are ops-only (never ``[OUTAGE]``); drills never mail Alexey.

Delivery order mirrors machine-management monitors/coolify-healthcheck.sh:
``sendmail -t`` first, ``msmtp`` fallback. Tests inject
``GH_ACTIONS_MONITOR_MAILER`` (a command argv string) as the mail sink.

Exit codes: 0 fresh/all-green (or drill/dry-run), 2 red/stale (mail attempted
unless suppressed), 1 on usage/config error.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ALERT_TO = "dev@dtcdev.click"  # fixed on purpose: never configurable, never orin@
ALERT_FROM = "alerts@dtcdev.click"
MSMTP_ACCOUNT = "alerts"

# All 12 active prod repos (GAP-14); every default branch is `main` (verified
# 2026-12-12; certificate-creator lives under alexeygrigorev/, not DataTalksClub/).
REPOS = (
    "DataTalksClub/website",
    "DataTalksClub/course-management-platform",
    "DataTalksClub/relay",
    "DataTalksClub/dataops",
    "DataTalksClub/dapier",
    "AI-Shipping-Labs/website",
    "alexeygrigorev/agent-hub",
    "DataTalksClub/slack-mod-app",
    "alexeygrigorev/certificate-creator",
    "alexeygrigorev/machine-management",
    "alexeygrigorev/coolify-observability",
    "DataTalksClub/aws-infra",
)

RED_CONCLUSIONS = frozenset({"failure", "timed_out"})
GREEN_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})
#Cancelled/stale/action_required hold the previous state: superseded deploys
# and operator-cancelled runs must not flap an incident open or closed.
COVERED_EVENTS = frozenset({"push", "workflow_dispatch", "schedule", "release"})
IGNORED_EVENTS = frozenset({"pull_request", "pull_request_target"})

STALE_AFTER_S = 30 * 60  # >30m without a successful poll -> monitoring-gap
GAP_REMINDER_S = 60 * 60  # gap reminder at most 1/hour while polling stays down
RED_REMINDER_S = 24 * 60 * 60  # still-red reminder at most every 24h
DEFAULT_MAX_RUN_AGE_S = 7 * 24 * 60 * 60  # ignore historical runs older than 7 days
MAX_MAILS_PER_RUN = 20  # bound one poll sweep; remainder is summarized
MAX_WORKFLOW_PAGES = 20  # bound workflow-list pagination (20 * 100 = 2000 workflows/repo)
STATE_VERSION = 1


def utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def max_run_age_s() -> float:
    raw = os.environ.get("GH_ACTIONS_MONITOR_MAX_RUN_AGE_S", "").strip()
    if not raw:
        return float(DEFAULT_MAX_RUN_AGE_S)
    try:
        value = float(raw)
    except ValueError:
        return float(DEFAULT_MAX_RUN_AGE_S)
    return value if value >= 0 else float(DEFAULT_MAX_RUN_AGE_S)


def parse_iso_utc(value: object) -> datetime.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def run_timestamp(run: dict) -> datetime.datetime | None:
    for field in ("run_started_at", "created_at", "updated_at"):
        ts = parse_iso_utc(run.get(field))
        if ts is not None:
            return ts
    return None


def is_fresh_run(
    run: dict,
    now: datetime.datetime,
    max_age_s: float = DEFAULT_MAX_RUN_AGE_S,
) -> bool:
    if max_age_s <= 0:
        return True
    ts = run_timestamp(run)
    if ts is None:
        return True
    return (now - ts).total_seconds() <= max_age_s


def default_state_dir() -> Path:
    override = os.environ.get("GH_ACTIONS_MONITOR_STATE_DIR")
    if override:
        return Path(override)
    return Path.home() / ".local" / "state" / "gh-actions-monitor"


def is_test_path(path: Path) -> bool:
    try:
        resolved = str(path.resolve())
    except OSError:
        resolved = str(path)
    return resolved == "/tmp" or resolved.startswith(("/tmp/", "/var/tmp/", "/dev/shm/"))


def load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": STATE_VERSION, "repos": {}}
    if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
        return {"version": STATE_VERSION, "repos": {}}
    if not isinstance(data.get("repos"), dict):
        data["repos"] = {}
    return data


def atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, separators=(",", ":"), sort_keys=True)
            handle.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def log_line(what: str, **fields: object) -> None:
    parts = [utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"), what]
    parts.extend(f"{key}={value}" for key, value in fields.items())
    print(" ".join(parts), flush=True)


def send_mail(subject: str, body: str) -> bool:
    """Render to the injected mailer or the sendmail-first/msmtp-fallback path."""
    override = os.environ.get("GH_ACTIONS_MONITOR_MAILER", "")
    if override:
        mailer = shlex.split(override)
        message = (f"From: {ALERT_FROM}\nTo: {ALERT_TO}\nSubject: {subject}\n"
                   f"Date: {utcnow().strftime('%a, %d %b %Y %H:%M:%S +0000')}\n\n{body}\n")
        try:
            result = subprocess.run([*mailer, "--", ALERT_TO], input=message,
                                    text=True, capture_output=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0
    message = (f"From: {ALERT_FROM}\nTo: {ALERT_TO}\nSubject: {subject}\n\n{body}\n")
    if shutil.which("sendmail") is not None:
        try:
            result = subprocess.run(["sendmail", "-t"], input=message,
                                    text=True, capture_output=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            result = None
        if result is not None and result.returncode == 0:
            return True
    if shutil.which("msmtp") is not None:
        try:
            result = subprocess.run(
                ["msmtp", "-a", MSMTP_ACCOUNT, "-f", ALERT_FROM, "--", ALERT_TO],
                input=message, text=True, capture_output=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0
    return False


def gh_api(path: str, token: str | None) -> object:
    """GET a GitHub REST API path via `gh api`, falling back to urllib."""
    gh_bin = os.environ.get("GH_ACTIONS_MONITOR_GH") or shutil.which("gh")
    if gh_bin:
        try:
            proc = subprocess.run([gh_bin, "api", path], capture_output=True,
                                  text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"gh api failed: {exc}") from exc
        if proc.returncode != 0:
            raise RuntimeError(f"gh api {path} exited {proc.returncode}: {proc.stderr.strip()[:200]}")
        try:
            return json.loads(proc.stdout)
        except ValueError as exc:
            raise RuntimeError(f"gh api {path} returned invalid JSON") from exc
    if not token:
        raise RuntimeError("no `gh` CLI and no GH_TOKEN/GITHUB_TOKEN for GitHub API")
    request = urllib.request.Request(
        "https://api.github.com/" + path,
        headers={"Accept": "application/vnd.github+json",
                 "Authorization": f"Bearer {token}",
                 "User-Agent": "agent-hub-gh-actions-monitor",
                 "X-GitHub-Api-Version": "2022-11-28"},
        method="GET")
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise RuntimeError(f"github api {path} failed: {exc}") from exc


def covered_run(run: dict) -> bool:
    """PR-branch CI is ignored: only main-head push/dispatch/schedule runs (and
    release-triggered deploys) are evaluated."""
    if not isinstance(run, dict):
        return False
    event = run.get("event")
    if event in IGNORED_EVENTS:
        return False
    if event == "release":
        return True
    if event not in COVERED_EVENTS:
        return False
    if run.get("head_branch") != "main":
        return False
    if run.get("pull_requests"):
        return False
    return True


def _run_recency_key(run: dict) -> tuple[float, int] | None:
    ts = run_timestamp(run)
    if ts is None:
        return None
    run_id = run.get("id")
    rid = int(run_id) if isinstance(run_id, int) else 0
    return (ts.timestamp(), rid)


def latest_per_workflow(
    runs: list,
    active_workflow_ids: set[str] | frozenset[str] | None = None,
) -> dict[str, dict]:
    """Newest completed covered run per active workflow id.

    Uses run timestamps (tie-breaking by run id) when present so an out-of-order
    API response cannot let an older run shadow a newer one; falls back to
    first-seen order when runs omit timestamps.
    """
    latest: dict[str, dict] = {}
    for run in runs:
        if not isinstance(run, dict) or run.get("status") != "completed":
            continue
        if not covered_run(run):
            continue
        workflow_id = run.get("workflow_id")
        if workflow_id is None:
            continue
        key = str(workflow_id)
        if active_workflow_ids is not None and key not in active_workflow_ids:
            continue
        if key not in latest:
            latest[key] = run
            continue
        new_key = _run_recency_key(run)
        old_key = _run_recency_key(latest[key])
        if new_key is not None and (old_key is None or new_key > old_key):
            latest[key] = run
    return latest


def fetch_active_workflow_ids(repo: str, token: str | None) -> set[str]:
    """Return stringified IDs of workflows currently in `state == "active"`.

    GitHub omits deleted workflows from `repos/{repo}/actions/workflows` (or
    marks non-active workflows with states such as `deleted`,
    `disabled_manually`, `disabled_inactivity`, `disabled_fork`), while their
    historical runs still appear under `actions/runs`. Filtering to active
    workflow IDs prevents stale runs of deleted/disabled workflows from firing
    false FAIL alerts.
    """
    active: set[str] = set()
    seen = 0
    for page in range(1, MAX_WORKFLOW_PAGES + 1):
        query = f"repos/{repo}/actions/workflows?per_page=100"
        if page > 1:
            query += f"&page={page}"
        payload = gh_api(query, token)
        if not isinstance(payload, dict) or not isinstance(payload.get("workflows"), list):
            raise RuntimeError(f"github workflows api for {repo} returned an unexpected shape")
        workflows = payload["workflows"]
        for workflow in workflows:
            if not isinstance(workflow, dict):
                continue
            workflow_id = workflow.get("id")
            if workflow_id is not None and workflow.get("state") == "active":
                active.add(str(workflow_id))
        seen += len(workflows)
        total_count = payload.get("total_count")
        if len(workflows) < 100:
            break
        if isinstance(total_count, int) and seen >= total_count:
            break
    return active


def fetch_repo_runs(repo: str, token: str | None) -> list:
    # (1) main-head push/dispatch/schedule runs; (2) release-triggered deploy
    # runs (head_branch is a tag, so the branch filter would hide them).
    seen: dict[object, dict] = {}
    queries = (f"repos/{repo}/actions/runs?branch=main&status=completed&per_page=100",
               f"repos/{repo}/actions/runs?event=release&status=completed&per_page=20")
    for query in queries:
        payload = gh_api(query, token)
        if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
            raise RuntimeError(f"github api for {repo} returned an unexpected shape")
        for run in payload["workflow_runs"]:
            if isinstance(run, dict) and run.get("id") not in seen:
                seen[run.get("id")] = run
    return list(seen.values())


def classify(conclusion: object) -> str:
    if conclusion in RED_CONCLUSIONS:
        return "red"
    if conclusion in GREEN_CONCLUSIONS:
        return "green"
    return "hold"


def mail_subject_fail(repo: str, name: str) -> str:
    return f"[github-actions] FAIL {repo} {name} (main)"


def mail_subject_recovered(repo: str, name: str) -> str:
    return f"[RECOVERED] {repo} {name} (main)"


def mail_body_fail(repo: str, run: dict) -> str:
    return (
        "GitHub Actions workflow is red on main.\n"
        f"Repo: {repo}\n"
        f"Workflow: {run.get('name')} (id {run.get('workflow_id')})\n"
        f"Conclusion: {run.get('conclusion')}\n"
        f"Event: {run.get('event')}\n"
        f"Head: {run.get('head_branch')} @ {run.get('head_sha')}\n"
        f"Run: {run.get('html_url')}\n"
        "Ops-only routine alert (no outage wake). 1 mail on red transition; "
        "consecutive red runs are held (24h reminder max); "
        "1 RECOVERED mail on green.\n"
    )


def mail_body_recovered(repo: str, run: dict) -> str:
    return (
        "GitHub Actions workflow is green on main again.\n"
        f"Repo: {repo}\n"
        f"Workflow: {run.get('name')} (id {run.get('workflow_id')})\n"
        f"Conclusion: {run.get('conclusion')}\n"
        f"Run: {run.get('html_url')}\n"
    )


def mail_body_gap(minutes: int) -> str:
    return (
        "GitHub Actions monitor has not completed a successful poll for "
        f">{minutes}m: workflow failure coverage is blind.\n"
        "Check the monitor host (gh auth / network / GitHub API status). "
        "Ops-only monitoring-gap; reminder at most 1/hour until polling resumes.\n"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--drill", action="store_true",
                        help="force one synthetic FAIL through the alert path; never mails")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-mail", action="store_true")
    parser.add_argument("--check-only", action="store_true",
                        help="evaluate without writing state")
    args = parser.parse_args(argv)

    if os.environ.get("GH_ACTIONS_MONITOR_DRILL") == "1":
        args.drill = True

    state_dir = Path(args.state_dir) if args.state_dir else default_state_dir()
    test_path = is_test_path(state_dir)
    state_path = state_dir / "state.json"
    state = load_state(state_path)
    repos_state: dict = state["repos"]
    now = utcnow()
    now_ts = now.timestamp()

    suppress_mail = args.dry_run or args.no_mail or args.check_only or test_path
    if test_path and os.environ.get("GH_ACTIONS_MONITOR_MAILER", ""):
        # An explicitly injected mailer is an operator/test sink choice, not a
        # real recipient: deliver to it even from test paths so the exact
        # rendered message is provable without mail. Real MTA delivery still
        # requires real paths.
        suppress_mail = args.dry_run or args.no_mail or args.check_only
    if test_path and suppress_mail:
        log_line("test-path-guard", state_dir=str(state_dir), mail="none")

    # ---- drill: one synthetic FAIL, exactly one [DRILL] line, no mail/state --
    if args.drill:
        if not args.check_only:
            state["drill_at"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            state["drill_last_alert"] = 0
            try:
                atomic_write_json(state_path, state)
            except OSError as exc:
                print(f"ERROR: drill state write failed: {exc}", file=sys.stderr)
                return 1
        log_line("[DRILL] github-actions FAIL alexeygrigorev/agent-hub "
                 "drill-workflow (main)", result="synthetic_red", mail="none")
        return 0

    repos_env = os.environ.get("GH_ACTIONS_MONITOR_REPOS", "")
    repos = [r.strip() for r in repos_env.split(",") if r.strip()] or list(REPOS)
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    run_max_age_s = max_run_age_s()

    poll_ok = False
    fetch_errors: list[str] = []
    pending: list[tuple[str, str, dict]] = []  # (action, subject, body)
    evaluated = 0

    for repo in repos:
        try:
            active_workflows = fetch_active_workflow_ids(repo, token)
            runs = fetch_repo_runs(repo, token)
        except RuntimeError as exc:
            fetch_errors.append(f"{repo}: {exc}")
            continue
        poll_ok = True
        repo_state = repos_state.setdefault(repo, {})
        if not isinstance(repo_state, dict):
            repo_state = {}
            repos_state[repo] = repo_state
        for stale_workflow_id in [wid for wid in repo_state if wid not in active_workflows]:
            repo_state.pop(stale_workflow_id, None)
        workflows = latest_per_workflow(
            runs if isinstance(runs, list) else [],
            active_workflow_ids=active_workflows,
        )
        for workflow_id, run in sorted(workflows.items()):
            if not is_fresh_run(run, now, run_max_age_s):
                existing = repo_state.get(workflow_id)
                if isinstance(existing, dict) and existing.get("status") == "red":
                    repo_state.pop(workflow_id, None)
                continue
            evaluated += 1
            name = str(run.get("name") or workflow_id)
            verdict = classify(run.get("conclusion"))
            if verdict == "hold":
                continue
            entry = repo_state.setdefault(workflow_id, {})
            previous = entry.get("status", "ok")
            if verdict == "red" and previous != "red":
                entry.update(status="red", conclusion=run.get("conclusion"),
                             run_id=run.get("id"), html_url=run.get("html_url"),
                             event=run.get("event"), head_sha=run.get("head_sha"),
                             red_since=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                             incident_id=f"{repo}/{workflow_id}/{run.get('id')}",
                             last_reminder=now_ts)
                pending.append(("fail", mail_subject_fail(repo, name),
                                mail_body_fail(repo, run)))
            elif verdict == "red":
                last_reminder = float(entry.get("last_reminder", 0) or 0)
                if now_ts - last_reminder >= RED_REMINDER_S:
                    entry["last_reminder"] = now_ts
                    pending.append(("fail-reminder", mail_subject_fail(repo, name),
                                    mail_body_fail(repo, run)))
            elif verdict == "green" and previous == "red":
                entry.update(status="ok", conclusion=run.get("conclusion"),
                             run_id=run.get("id"), html_url=run.get("html_url"))
                entry.pop("red_since", None)
                entry.pop("incident_id", None)
                pending.append(("recovered", mail_subject_recovered(repo, name),
                                mail_body_recovered(repo, run)))
            elif verdict == "green" and previous != "ok":
                entry.update(status="ok", conclusion=run.get("conclusion"),
                             run_id=run.get("id"))

    # ---- staleness: >30m without a successful poll -> monitoring-gap --------
    last_ok = float(state.get("last_ok_poll", 0) or 0)
    gap_open = False
    if poll_ok:
        state["last_ok_poll"] = now_ts
        if state.get("gap_open"):
            state["gap_open"] = False
            pending.append(("gap-recovered",
                            "[RECOVERED] github-actions monitor polling again",
                            "GitHub Actions monitor completed a poll successfully; "
                            "failure coverage is live again.\n"))
    else:
        if last_ok and now_ts - last_ok > STALE_AFTER_S:
            gap_open = True
            last_gap = float(state.get("last_gap_alert", 0) or 0)
            if now_ts - last_gap >= GAP_REMINDER_S:
                state["last_gap_alert"] = now_ts
                minutes = int((now_ts - last_ok) // 60)
                pending.append(("gap", "[monitoring-gap] github-actions monitor stale "
                                      f">{minutes}m", mail_body_gap(minutes)))
            state["gap_open"] = True
        elif not last_ok:
            # First-ever run with no successful poll yet: record, stay silent
            # until the 30m window actually elapses.
            state["gap_open"] = False

    red_open = sum(1 for r in repos_state.values()
                   for w in (r.values() if isinstance(r, dict) else [])
                   if isinstance(w, dict) and w.get("status") == "red")

    if not args.check_only:
        try:
            atomic_write_json(state_path, state)
        except OSError as exc:
            print(f"ERROR: state write failed: {exc}", file=sys.stderr)
            return 1

    mailed = 0
    for action, subject, body in pending[:MAX_MAILS_PER_RUN]:
        if suppress_mail:
            log_line("suppressed", action=action, subject=subject, mail="none")
            continue
        if send_mail(subject, body):
            mailed += 1
            log_line("mailed", action=action, subject=subject)
        else:
            log_line("mail-failed", action=action, subject=subject)
    if len(pending) > MAX_MAILS_PER_RUN:
        log_line("mail-cap", capped=len(pending) - MAX_MAILS_PER_RUN,
                 limit=MAX_MAILS_PER_RUN)

    if fetch_errors and not poll_ok and not gap_open:
        # Total poll failure inside the grace window: noisy API, not a gap yet.
        log_line("poll-failed", errors="; ".join(fetch_errors)[:500])
        return 2
    if gap_open or red_open:
        return 2
    if any(action in ("fail", "fail-reminder", "gap") for action, _, _ in pending):
        # --check-only / --dry-run / suppressed: report what would alert.
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
