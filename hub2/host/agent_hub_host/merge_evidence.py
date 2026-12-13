"""Collect GitHub PR, exact-head check and default-branch evidence for Hub2.

Hub never shells out to git or gh. This command runs locally and posts even a
failed observation so the Hub can keep the task open and explain the gap. The
default branch (``main``, ``master`` or a custom name) is resolved from the
local ``git remote HEAD`` and refs first, then live ``ls-remote`` probes,
with the PR base as a last resort, never assumed.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse

SHA = re.compile(r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$', re.I)
REPO = re.compile(r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$')
BRANCH = re.compile(r'^[A-Za-z0-9._/-]{1,200}$')
ORIGIN_HEAD = 'refs/remotes/origin/'


def _run(runner: Callable, argv: list[str], cwd: str, timeout: int = 30):
    try:
        extra = {}
        if runner is subprocess.run:
            from .git_noninteractive import noninteractive_env
            from . import isolated_process
            extra.update(env=noninteractive_env(), stdin=subprocess.DEVNULL)
            runner = isolated_process.run  # never ^C the host on Windows (intake 6fef31d5)
        return runner(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                      check=False, **extra)
    except (OSError, subprocess.SubprocessError):
        return None


def _repo_from_remote(remote: str) -> Optional[str]:
    value = (remote or '').strip()
    match = re.fullmatch(r'(?:git@|ssh://git@)github\.com[:/]([^/]+/[^/]+?)(?:\.git)?', value)
    if match:
        candidate = match.group(1)
    else:
        parsed = urlparse(value)
        if parsed.hostname not in {'github.com', 'www.github.com'}:
            return None
        candidate = parsed.path.strip('/').removesuffix('.git')
    return candidate if REPO.fullmatch(candidate) else None


def _json(proc):
    if proc is None or proc.returncode != 0:
        return None
    try:
        return json.loads(proc.stdout or '')
    except (TypeError, ValueError):
        return None


def _symref_target(stdout: str) -> Optional[str]:
    for line in (stdout or '').splitlines():
        if line.startswith('ref: refs/heads/') and line.rstrip().endswith('\tHEAD'):
            name = line[len('ref: refs/heads/'):].split('\t')[0]
            if BRANCH.fullmatch(name):
                return name
    return None


def default_branch(cwd: str, runner: Callable, pr_base: Optional[str] = None) -> tuple:
    """Resolve the default branch of origin (e.g. main, master, or a custom name).

    Order: local ``refs/remotes/origin/HEAD`` → a locally known
    ``origin/main`` or ``origin/master`` → live ``ls-remote --symref`` →
    live ``--heads`` probes → the PR base → ``'main'``. Local sources come
    before any network so offline checkouts and fixture repositories resolve
    without one; the PR base is only a last resort because trusting it before
    the live probes would make the gate tautological (``base_ref ==
    default_branch`` by construction) for work merged to a non-default branch.
    The final fallback keeps old callers working and is reported so Hub fails
    closed instead of checking the wrong branch.
    """
    proc = _run(runner, ['git', 'symbolic-ref', 'refs/remotes/origin/HEAD'], cwd)
    if proc is not None and proc.returncode == 0:
        ref = (proc.stdout or '').strip()
        if ref.startswith(ORIGIN_HEAD) and BRANCH.fullmatch(ref[len(ORIGIN_HEAD):]):
            return ref[len(ORIGIN_HEAD):], None
    for candidate in ('main', 'master'):
        proc = _run(runner, ['git', 'rev-parse', '--verify', f'refs/remotes/origin/{candidate}'], cwd)
        if proc is not None and proc.returncode == 0:
            return candidate, None
    proc = _run(runner, ['git', 'ls-remote', '--symref', 'origin', 'HEAD'], cwd, 120)
    if proc is not None and proc.returncode == 0 and _symref_target(proc.stdout or ''):
        return _symref_target(proc.stdout or ''), None
    for candidate in ('main', 'master'):
        proc = _run(runner, ['git', 'ls-remote', '--heads', 'origin', f'refs/heads/{candidate}'], cwd, 120)
        if proc is not None and proc.returncode == 0 and (proc.stdout or '').strip():
            return candidate, None
    if isinstance(pr_base, str) and BRANCH.fullmatch(pr_base):
        return pr_base, None
    return 'main', 'default branch of origin could not be determined'


def _id(value) -> Optional[int]:
    """A GitHub numeric id; anything else (including a bool) is not one."""
    return value if type(value) is int else None


def _pages(items, key: str) -> list:
    """The dicts under ``key`` of every ``gh api --paginate --slurp`` page."""
    if not isinstance(items, list):
        return []
    return [item for page in items if isinstance(page, dict) and isinstance(page.get(key), list)
            for item in page[key] if isinstance(item, dict)]


def _time(value) -> Optional[datetime]:
    """A GitHub timestamp (``2026-12-12T00:03:49Z``); None when absent or unreadable."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _suite_owners(sha: str, workflow_pages) -> dict:
    """``check suite id -> (workflow run id, (workflow id, head branch), created_at, display title, trigger event)``
    of the Actions runs of this exact SHA. A suite shared by several runs maps to
    None: which of them a check run of that suite executed cannot be told. So does
    a run without the identity fields or without a readable ``created_at``: it
    leaves its suite to no run. The trigger event is carried for the same-thing
    comparison but never identifies the check."""
    owners, seen = {}, set()
    for run in _pages(workflow_pages, 'workflow_runs'):
        run_id, suite = _id(run.get('id')), _id(run.get('check_suite_id'))
        if run_id is None or run_id in seen or suite is None or str(run.get('head_sha') or '').lower() != sha:
            continue
        seen.add(run_id)
        workflow, created = _id(run.get('workflow_id')), _time(run.get('created_at'))
        event, branch = run.get('event'), run.get('head_branch')
        identified = (None if workflow is None or created is None or not isinstance(branch, str)
                      else (run_id, (workflow, branch), created, run.get('display_title'), event))
        owners[suite] = identified if suite not in owners else None
    return owners


CHECK_RUN_URL = re.compile(r'/check-runs/([0-9]+)$')


def _job_records(sha: str, job_pages) -> Optional[dict]:
    """``check run id -> job`` of one workflow run's jobs listing (every attempt), or None when
    it could not be read. A check run claimed by two jobs maps to None."""
    if not isinstance(job_pages, list):
        return None
    records: dict = {}
    for job in _pages(job_pages, 'jobs'):
        url = job.get('check_run_url')
        match = CHECK_RUN_URL.search(url) if isinstance(url, str) else None
        if match and str(job.get('head_sha') or '').lower() == sha:
            check = int(match.group(1))
            records[check] = job if check not in records else None
    return records


def _definition(owner: tuple, run: dict, records: Optional[dict]) -> Optional[tuple]:
    """What GitHub recorded that an execution ran: the title of its run, the job name, the
    runner labels and the names of the steps, from the job record of exactly this check run.
    None when that record is missing or incomplete, or shows no step (a job that failed before
    its first step, or one skipped by its ``if:``): nothing then shows what it ran."""
    job = (records or {}).get(_id(run.get('id')))
    if not isinstance(job, dict) or _id(job.get('run_id')) != owner[0] or job.get('name') != run.get('name'):
        return None
    title, labels, steps = owner[3], job.get('labels'), job.get('steps')
    if (not isinstance(title, str) or not isinstance(labels, list) or not all(isinstance(label, str) for label in labels)
            or not isinstance(steps, list) or not steps
            or not all(isinstance(step, dict) and isinstance(step.get('name'), str) for step in steps)):
        return None
    return title, run['name'], tuple(sorted(labels)), tuple(step['name'] for step in steps)


def _same_execution(ran: Optional[tuple], other: Optional[tuple], event: object, other_event: object) -> bool:
    """Whether two job definitions show the same execution. Across different
    trigger events only the job name, runner labels and step names are compared;
    within one event the run title must match too."""
    if ran is None or other is None:
        return False
    if event != other_event:
        return ran[1:] == other[1:]
    return ran == other


def _current_runs(sha: str, pages: list, workflow_pages, read_jobs: Optional[Callable] = None) -> tuple:
    """``(current check runs, number superseded)``: the executions that still count.

    GitHub keeps every check run of every workflow run on a commit, so a workflow
    dispatched again on the same head (a retried content sync, say) leaves the older
    attempt red next to the newer success. A workflow check is identified by
    (producer app id, workflow id, head branch, check name): the workflow and
    branch are those of the Actions run that owns the check run's check suite,
    never a guess from the check name or URL. The trigger event never identifies
    the check.

    An execution is left out only when another one demonstrably replaces it: it
    has completed, and a completed execution of the same check from a different
    workflow run began strictly after that (its ``started_at``, or the start of its
    run when it has none) and ran the same thing. The same thing is what GitHub
    recorded for both: the job name, the runner labels and the step names of each
    job record (``read_jobs(run id)`` returns a run's jobs listing), plus the run's
    title within one trigger event. The inputs of a ``workflow_dispatch`` are not
    recorded, so a dispatch that picks another runner or steps is another check,
    and an unreadable or incomplete job record supersedes nothing. Run ids are no
    execution order: a run re-run after a newer run is the latest execution
    whatever its state, so it counts and supersedes. Nothing else is left out: a
    pending execution, one replaced only by a pending execution, executions that
    overlap each other, same-second or missing timestamps, other producers, other
    branches and workflows, a check suite with no matching Actions run on this
    exact SHA, and a check name that occurs more than once in one workflow run
    (distinct jobs of it: which a later run re-executed is not tellable, so the
    whole group counts).
    The same rule serves the zipapp CLI (``host/agent_hub_host/hub2_merge_evidence.py``).
    """
    owners = _suite_owners(sha, workflow_pages)
    groups: dict = {}
    for run in _pages(pages, 'check_runs'):
        app = _id(run.get('app').get('id')) if isinstance(run.get('app'), dict) else None
        suite = _id(run.get('check_suite').get('id')) if isinstance(run.get('check_suite'), dict) else None
        owner = owners.get(suite) if app is not None and suite is not None and isinstance(run.get('name'), str) else None
        groups.setdefault((app, *owner[1], run['name']) if owner else None, []).append((owner, run))
    jobs: dict = {}

    def definition(owner: tuple, run: dict) -> Optional[tuple]:
        if owner[0] not in jobs:  # one jobs listing per workflow run, read only when needed
            jobs[owner[0]] = _job_records(sha, read_jobs(owner[0])) if read_jobs else None
        return _definition(owner, run, jobs[owner[0]])

    current, superseded = [], 0
    for identity, group in groups.items():
        if identity is None or len({owner[0] for owner, _ in group}) != len(group):
            current.extend(run for _, run in group)
            continue
        for owner, run in group:
            finished = _time(run.get('completed_at')) if run.get('status') == 'completed' else None
            # Completed executions of the other runs that began after this one completed: the start
            # of the check run, or of its run.
            later = [] if finished is None else [
                (other_owner, other) for other_owner, other in group
                if other_owner[0] != owner[0] and other.get('status') == 'completed'
                and (_time(other.get('started_at')) or other_owner[2]) is not None
                and (_time(other.get('started_at')) or other_owner[2]) > finished]
            ran = definition(owner, run) if later else None
            if ran is not None and any(_same_execution(ran, definition(other_owner, other), owner[4], other_owner[4])
                                       for other_owner, other in later):
                superseded += 1
            else:
                current.append(run)
    return current, superseded


def _checks(repo: str, sha: str, cwd: str, runner: Callable) -> dict:
    runs_proc = _run(runner, ['gh', 'api', '--paginate', '--slurp',
                              f'repos/{repo}/commits/{sha}/check-runs'], cwd, 90)
    status_proc = _run(runner, ['gh', 'api', f'repos/{repo}/commits/{sha}/status'], cwd, 90)
    runs_page = _json(runs_proc)
    status_doc = _json(status_proc)
    if not isinstance(runs_page, list) or not isinstance(status_doc, dict):
        return {'checks_head_sha': sha, 'checks_state': 'unknown', 'checks_total': 0,
                'checks_successful': 0, 'checks_pending': 0, 'checks_failed': 0, 'checks_superseded': 0,
                'observation_error': 'GitHub exact-head checks could not be read'}
    # Unreadable: no execution is superseded and every check run counts.
    workflow_pages = _json(_run(runner, ['gh', 'api', '--paginate', '--slurp',
                                         f'repos/{repo}/actions/runs?head_sha={sha}&per_page=100'], cwd, 90))
    # One jobs listing per workflow run whose execution may be superseded; unreadable supersedes nothing.
    runs, superseded = _current_runs(sha, runs_page, workflow_pages, lambda run_id: _json(_run(
        runner, ['gh', 'api', '--paginate', '--slurp', f'repos/{repo}/actions/runs/{run_id}/jobs?filter=all&per_page=100'], cwd, 90)))
    statuses = status_doc.get('statuses')
    statuses = statuses if isinstance(statuses, list) else []
    combined_state = status_doc.get('state')
    total = len(runs) + len(statuses)
    actually_succeeded = sum(1 for run in runs if run.get('status') == 'completed' and run.get('conclusion') == 'success')
    successful = sum(1 for run in runs if run.get('status') == 'completed'
                     and run.get('conclusion') in {'success', 'skipped', 'neutral'})
    pending = sum(1 for run in runs if run.get('status') != 'completed')
    failed = len(runs) - successful - pending
    status_success = sum(1 for item in statuses if isinstance(item, dict) and item.get('state') == 'success')
    actually_succeeded += status_success
    successful += status_success
    pending += sum(1 for item in statuses if isinstance(item, dict) and item.get('state') == 'pending')
    failed += sum(1 for item in statuses if isinstance(item, dict) and item.get('state') not in {'success', 'pending'})
    # GitHub returns combined_state='pending' when there are 0 legacy commit statuses.
    has_statuses = len(statuses) > 0
    state = 'none' if total == 0 else \
        'success' if actually_succeeded > 0 and successful == total and (not has_statuses or combined_state == 'success') else \
        'pending' if pending or (has_statuses and combined_state == 'pending') else 'failure'
    return {'checks_head_sha': sha, 'checks_state': state, 'checks_total': total,
            'checks_successful': successful, 'checks_pending': pending, 'checks_failed': failed,
            'checks_superseded': superseded}


def collect(repo_path: Optional[str] = None, pr: Optional[str] = None,
            runner: Callable = subprocess.run, now: Callable = lambda: datetime.now(timezone.utc)) -> dict:
    cwd = os.path.abspath(repo_path or os.getcwd())
    checked_at = now().isoformat().replace('+00:00', 'Z')
    root_proc = _run(runner, ['git', 'rev-parse', '--show-toplevel'], cwd)
    if root_proc is None or root_proc.returncode != 0:
        return {'kind': 'merge_gate', 'repository': 'unknown/unknown', 'checked_at': checked_at,
                'observation_error': 'current directory is not a git repository'}
    cwd = (root_proc.stdout or '').strip()
    remote_proc = _run(runner, ['git', 'remote', 'get-url', 'origin'], cwd)
    repository = _repo_from_remote((remote_proc.stdout or '') if remote_proc and remote_proc.returncode == 0 else '')
    if not repository:
        return {'kind': 'merge_gate', 'repository': 'unknown/unknown', 'checked_at': checked_at,
                'observation_error': 'origin is not a GitHub repository'}
    evidence = {'kind': 'merge_gate', 'repository': repository, 'checked_at': checked_at,
                'base_ref': '', 'default_branch': '', 'merged_at': None, 'head_sha': '', 'checks_head_sha': '',
                'checks_state': 'unknown', 'checks_total': 0, 'checks_successful': 0,
                'checks_pending': 0, 'checks_failed': 0, 'checks_superseded': 0, 'merge_commit_sha': '',
                'main_head_sha': '', 'default_head_sha': '', 'merge_commit_in_main': False}
    command = ['gh', 'pr', 'view']
    if pr:
        command.append(pr)
    command.extend(['--repo', repository, '--json', 'url,state,baseRefName,headRefOid,mergedAt,mergeCommit'])
    pull = _json(_run(runner, command, cwd, 90))
    if not isinstance(pull, dict):
        evidence['observation_error'] = 'GitHub pull request could not be read; specify --pr if the current branch has no PR'
    else:
        evidence['pr_url'] = pull.get('url') if isinstance(pull.get('url'), str) else ''
        evidence['base_ref'] = pull.get('baseRefName') if isinstance(pull.get('baseRefName'), str) else ''
        evidence['merged_at'] = pull.get('mergedAt') if isinstance(pull.get('mergedAt'), str) else None
        evidence['head_sha'] = str(pull.get('headRefOid') or '').lower()
        merge_commit = pull.get('mergeCommit')
        merge_sha = merge_commit.get('oid') if isinstance(merge_commit, dict) else None
        evidence['merge_commit_sha'] = str(merge_sha or '').lower()
        if SHA.fullmatch(evidence['head_sha']):
            evidence.update(_checks(repository, evidence['head_sha'], cwd, runner))
        else:
            evidence['observation_error'] = 'GitHub pull request head SHA is missing or invalid'
    target_branch, default_error = default_branch(cwd, runner, evidence['base_ref'] or None)
    evidence['default_branch'] = target_branch
    if default_error and not evidence.get('observation_error'):
        evidence['observation_error'] = default_error
    target_ref = f'refs/remotes/origin/{target_branch}'
    fetch = _run(runner, ['git', 'fetch', '--quiet', 'origin', target_branch], cwd, 120)
    main = _run(runner, ['git', 'rev-parse', '--verify', f'{target_ref}^{{commit}}'], cwd)
    if fetch is None or fetch.returncode != 0 or main is None or main.returncode != 0:
        evidence['observation_error'] = f'origin/{target_branch} could not be fetched and verified'
    else:
        evidence['main_head_sha'] = (main.stdout or '').strip().lower()
        evidence['default_head_sha'] = evidence['main_head_sha']
        if SHA.fullmatch(str(evidence.get('merge_commit_sha') or '')):
            ancestor = _run(runner, ['git', 'merge-base', '--is-ancestor', evidence['merge_commit_sha'], target_ref], cwd)
            evidence['merge_commit_in_main'] = ancestor is not None and ancestor.returncode == 0
    return evidence


def collect_direct(repo_path: Optional[str] = None, sha: Optional[str] = None,
                   runner: Callable = subprocess.run, now: Callable = lambda: datetime.now(timezone.utc)) -> dict:
    """Evidence for work pushed straight to main: no PR exists, none is invented.

    Direct pushes are allowed by default (standing no-PR policy): the exact SHA
    must be present in origin/<default branch> with green checks on that same
    SHA. ``sha`` may be a full SHA or a short (7+ hex chars) prefix, resolved
    to the full SHA with ``git rev-parse`` against the checkout.
    """
    cwd = os.path.abspath(repo_path or os.getcwd())
    checked_at = now().isoformat().replace('+00:00', 'Z')
    root_proc = _run(runner, ['git', 'rev-parse', '--show-toplevel'], cwd)
    if root_proc is None or root_proc.returncode != 0:
        return {'kind': 'merge_gate', 'repository': 'unknown/unknown', 'checked_at': checked_at,
                'observation_error': 'current directory is not a git repository'}
    cwd = (root_proc.stdout or '').strip()
    remote_proc = _run(runner, ['git', 'remote', 'get-url', 'origin'], cwd)
    repository = _repo_from_remote((remote_proc.stdout or '') if remote_proc and remote_proc.returncode == 0 else '')
    if not repository:
        return {'kind': 'merge_gate', 'repository': 'unknown/unknown', 'checked_at': checked_at,
                'observation_error': 'origin is not a GitHub repository'}
    raw = str(sha or '').strip().lower()
    full = raw
    if not SHA.fullmatch(full) and re.fullmatch(r'[0-9a-f]{7,39}', full):
        resolved = _run(runner, ['git', 'rev-parse', '--verify', full + '^{commit}'], cwd)
        candidate = (resolved.stdout or '').strip().lower() if resolved and resolved.returncode == 0 else ''
        if SHA.fullmatch(candidate):
            full = candidate
    evidence = {'kind': 'merge_gate', 'merge_path': 'direct_main', 'repository': repository, 'checked_at': checked_at,
                'base_ref': '', 'default_branch': '', 'merged_at': None, 'head_sha': full if SHA.fullmatch(full) else '',
                'checks_head_sha': '', 'checks_state': 'unknown', 'checks_total': 0, 'checks_successful': 0,
                'checks_pending': 0, 'checks_failed': 0, 'checks_superseded': 0, 'merge_commit_sha': '',
                'main_head_sha': '', 'default_head_sha': '', 'merge_commit_in_main': False}
    errors = []
    if not SHA.fullmatch(full):
        errors.append('--sha must be a full commit SHA (or a 7+ char prefix) for direct-to-main evidence')
    target_branch, default_error = default_branch(cwd, runner)
    evidence['default_branch'] = target_branch
    evidence['base_ref'] = target_branch
    if default_error:
        errors.append(default_error)
    if SHA.fullmatch(full):
        evidence['merge_commit_sha'] = full
        dated = _run(runner, ['git', 'show', '-s', '--format=%cI', full], cwd)
        if dated is not None and dated.returncode == 0 and (dated.stdout or '').strip():
            try:
                evidence['merged_at'] = datetime.strptime((dated.stdout or '').strip()[:19], '%Y-%m-%dT%H:%M:%S').replace(tzinfo=timezone.utc).isoformat().replace('+00:00', 'Z')
            except ValueError:
                evidence['merged_at'] = None
        checks = _checks(repository, full, cwd, runner)
        if checks.get('observation_error'):
            errors.append(checks.pop('observation_error'))
        evidence.update(checks)
    target_ref = f'refs/remotes/origin/{target_branch}'
    fetch = _run(runner, ['git', 'fetch', '--quiet', 'origin', target_branch], cwd, 120)
    main = _run(runner, ['git', 'rev-parse', '--verify', f'{target_ref}^{{commit}}'], cwd)
    if fetch is None or fetch.returncode != 0 or main is None or main.returncode != 0:
        errors.append(f'origin/{target_branch} could not be fetched and verified')
    elif SHA.fullmatch(full):
        evidence['main_head_sha'] = (main.stdout or '').strip().lower()
        evidence['default_head_sha'] = evidence['main_head_sha']
        ancestor = _run(runner, ['git', 'merge-base', '--is-ancestor', full, target_ref], cwd)
        evidence['merge_commit_in_main'] = ancestor is not None and ancestor.returncode == 0
        if not evidence['merge_commit_in_main']:
            errors.append(f'the pushed SHA is not present in origin/{target_branch}')
    if errors:
        evidence['observation_error'] = '; '.join(errors)[:1000]
    return evidence
