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
            extra.update(env=noninteractive_env(), stdin=subprocess.DEVNULL)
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


def _checks(repo: str, sha: str, cwd: str, runner: Callable) -> dict:
    runs_proc = _run(runner, ['gh', 'api', '--paginate', '--slurp',
                              f'repos/{repo}/commits/{sha}/check-runs'], cwd, 90)
    status_proc = _run(runner, ['gh', 'api', f'repos/{repo}/commits/{sha}/status'], cwd, 90)
    runs_page = _json(runs_proc)
    status_doc = _json(status_proc)
    if not isinstance(runs_page, list) or not isinstance(status_doc, dict):
        return {'checks_head_sha': sha, 'checks_state': 'unknown', 'checks_total': 0,
                'checks_successful': 0, 'checks_pending': 0, 'checks_failed': 0,
                'observation_error': 'GitHub exact-head checks could not be read'}
    runs = []
    for page in runs_page:
        if isinstance(page, dict) and isinstance(page.get('check_runs'), list):
            runs.extend(item for item in page['check_runs'] if isinstance(item, dict))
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
            'checks_successful': successful, 'checks_pending': pending, 'checks_failed': failed}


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
                'checks_pending': 0, 'checks_failed': 0, 'merge_commit_sha': '',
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
