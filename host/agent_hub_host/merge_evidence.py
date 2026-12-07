"""Merge evidence for the Hub merge gate (intake 2e00e01f, docs/MERGE-GATE.md).

``hub intake merge-check <intake>`` runs git (ancestry against the freshly
fetched origin default branch) and ``gh`` (Deploy workflow runs for the exact
commits) locally and posts the result to Hub. Hub never runs git itself. The
default branch (``main``, ``master`` or a custom name) is resolved from
``git remote HEAD`` (``refs/remotes/origin/HEAD``, ``ls-remote --symref``) with
a ``main``/``master`` probe as fallback, never assumed. Anything that
cannot be determined stays unknown; ancestry errors never read as merged and a
missing deploy run never reads as green.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

SHA = re.compile(r'^[0-9a-f]{7,40}$', re.I)
BRANCH = re.compile(r'^[A-Za-z0-9._/-]{1,200}$')
DEPLOY_WORKFLOW = 'deploy.yml'
GIT_TIMEOUT = 30
FETCH_TIMEOUT = 90
MAX_COMMITS = 64
SKIP_CI = re.compile(r'\[(?:skip ci|ci skip|no ci)\]', re.I)


def _run(runner: Callable, argv: list, cwd: str, timeout: int = GIT_TIMEOUT):
    try:
        extra = {}
        if runner is subprocess.run:
            from .git_noninteractive import noninteractive_env
            extra['env'] = noninteractive_env()
            extra['stdin'] = subprocess.DEVNULL
        # git and gh write UTF-8; the Windows ANSI code page would fail on commit titles.
        return runner(argv, cwd=cwd, capture_output=True, text=True, encoding='utf-8', errors='replace',
                      timeout=timeout, check=False, **extra)
    except (OSError, subprocess.SubprocessError):
        return None


UUID = re.compile(r'\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b', re.I)
DEFAULT_REMOTE = 'git@github.com:alexeygrigorev/agent-hub.git'


def shas_from_text(text: str, exclude: tuple = ()) -> list:
    """Commit-*candidate* tokens (7-40 hex with a letter and a digit). Only candidates:
    callers must verify them with ``existing_commits``. Uuids (and fragments of ids in
    ``exclude``) are intake/session ids, never commits."""
    text = UUID.sub(' ', text or '')
    skip = {frag.lower() for ident in exclude for frag in re.split(r'[-\s]+', str(ident or '')) if frag}
    found = []
    for token in re.findall(r'\b[0-9a-f]{7,40}\b', text, re.I):
        low = token.lower()
        if re.search(r'[a-f]', low) and re.search(r'\d', low) and low not in found and low not in skip:
            found.append(low)
    return found[:MAX_COMMITS]


def existing_commits(repo: str, candidates: list, runner: Callable = subprocess.run) -> list:
    """Candidates that are real commits in ``repo`` (git cat-file -e <sha>^{commit})."""
    return [c for c in candidates
            if (p := _run(runner, ['git', 'cat-file', '-e', c + '^{commit}'], repo)) is not None and p.returncode == 0]


def explicit_commit_refs(history: list) -> list:
    """Return the latest report head plus every explicit commit event SHA.

    A ``report`` reference records a branch-head checkpoint. Rebase replaces
    that checkpoint, so older report references are audit history, not commits
    that must also become reachable from main. A ``commit`` event is an
    immutable deliverable reference and remains required cumulatively. Note
    text, intake/session/launch ids and uuid fragments never count here;
    free-text candidates go through ``shas_from_text`` + ``existing_commits``.
    """
    active: list[tuple[int, str]] = []
    latest_report: tuple[int, str] | None = None
    for index, entry in enumerate(history if isinstance(history, list) else []):
        if not isinstance(entry, dict) or entry.get('kind') not in ('report', 'commit'):
            continue
        ref = str(entry.get('reference') or '').strip()
        if not SHA.fullmatch(ref):
            continue
        normalized = ref.lower()
        if entry.get('kind') == 'report':
            latest_report = (index, normalized)
        else:
            active.append((index, normalized))

    if latest_report is not None:
        active.append(latest_report)
    refs = []
    for _, ref in sorted(active):
        if ref not in refs:
            refs.append(ref)
    return refs


def hub_recorded_shas(merge_state: Any) -> list:
    """Commit SHAs Hub already tracks for the worktree (branch head from host status plus
    earlier evidence). Without these a merged worktree whose intake carries no report/DONE
    sha yields no commits, hence no deploy evidence (intake 3f2011c2)."""
    state = merge_state if isinstance(merge_state, dict) else {}
    recorded_commits = state.get('commits')
    entries = recorded_commits if isinstance(recorded_commits, (list, tuple)) else []
    refs = [state.get('head')] + [c.get('sha') for c in entries if isinstance(c, dict)]
    out = []
    for ref in refs:
        ref = str(ref or '').strip().lower()
        if SHA.match(ref) and ref not in out:
            out.append(ref)
    return out


def own_clone(runner: Callable = subprocess.run, remote: Optional[str] = None) -> str:
    """Private checkout of the project repo (never the caller's cwd)."""
    remote = remote or os.environ.get('AGENT_HUB_MERGE_CHECK_REMOTE') or DEFAULT_REMOTE
    base = Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache') / 'agent-hub' / 'merge-check-repo'
    if not (base / '.git').exists() and not (base / 'HEAD').exists():
        base.parent.mkdir(parents=True, exist_ok=True)
        proc = _run(runner, ['git', 'clone', '--quiet', '--no-checkout', remote, str(base)], str(base.parent), 300)
        if proc is None or proc.returncode != 0:
            raise RuntimeError('could not clone the project repository for merge-check; pass --repo DIR')
    return str(base)


def _is_ancestor(runner, repo, sha, ref):
    proc = _run(runner, ['git', 'merge-base', '--is-ancestor', sha, ref], repo)
    if proc is None or proc.returncode not in (0, 1):
        return None
    return proc.returncode == 0


def resolve_default_branch(repo: str, runner: Callable = subprocess.run) -> str:
    """Default branch of origin (e.g. main, master, or a custom name).

    Order: ``refs/remotes/origin/HEAD`` → a locally known ``origin/main`` or
    ``origin/master`` → live ``ls-remote --symref`` → live ``--heads`` probes
    → ``'main'``. Local sources come before any network so offline checkouts
    resolve without one; the final fallback preserves the old behaviour when
    the remote cannot be inspected at all, and the subsequent fetch then fails
    closed.
    """
    proc = _run(runner, ['git', 'symbolic-ref', 'refs/remotes/origin/HEAD'], repo)
    if proc is not None and proc.returncode == 0:
        ref = (proc.stdout or '').strip()
        prefix = 'refs/remotes/origin/'
        if ref.startswith(prefix) and BRANCH.fullmatch(ref[len(prefix):]):
            return ref[len(prefix):]
    for candidate in ('main', 'master'):
        proc = _run(runner, ['git', 'rev-parse', '--verify', 'refs/remotes/origin/' + candidate], repo)
        if proc is not None and proc.returncode == 0:
            return candidate
    proc = _run(runner, ['git', 'ls-remote', '--symref', 'origin', 'HEAD'], repo)
    if proc is not None and proc.returncode == 0:
        for line in (proc.stdout or '').splitlines():
            if line.startswith('ref: refs/heads/') and line.rstrip().endswith('\tHEAD'):
                name = line[len('ref: refs/heads/'):].split('\t')[0]
                if BRANCH.fullmatch(name):
                    return name
    for candidate in ('main', 'master'):
        proc = _run(runner, ['git', 'ls-remote', '--heads', 'origin', 'refs/heads/' + candidate], repo)
        if proc is not None and proc.returncode == 0 and (proc.stdout or '').strip():
            return candidate
    return 'main'


def deploy_state(repo: str, sha: str, runner: Callable = subprocess.run, branch: str = 'main') -> dict:
    """Deploy outcome for ``sha`` on the default branch: the earliest-or-any Deploy run whose
    head contains it. [skip ci] commits never deploy on their own, but a later
    Deploy run for a descendant default-branch SHA can still prove they were deployed."""
    subject = _run(runner, ['git', 'log', '-1', '--format=%B', sha], repo)
    skip_ci = subject is not None and subject.returncode == 0 and SKIP_CI.search(subject.stdout or '')
    proc = _run(runner, ['gh', 'run', 'list', '--workflow', DEPLOY_WORKFLOW, '--branch', branch, '--limit', '40',
                         '--json', 'databaseId,headSha,conclusion,status,url'], repo, FETCH_TIMEOUT)
    if proc is None or proc.returncode != 0:
        return {'state': 'unknown', 'sha': sha}
    import json
    try:
        runs = json.loads(proc.stdout or '[]')
    except ValueError:
        return {'state': 'unknown', 'sha': sha}
    containing = []
    for run in runs if isinstance(runs, list) else []:
        head = run.get('headSha') if isinstance(run, dict) else None
        if isinstance(head, str) and SHA.match(head) and _is_ancestor(runner, repo, sha, head):
            containing.append(run)

    def run_evidence(state: str, run: dict) -> dict:
        head = run.get('headSha')
        run_id = run.get('databaseId')
        if isinstance(run_id, int) and not isinstance(run_id, bool):
            run_id = str(run_id)
        elif not isinstance(run_id, str):
            run_id = ''
        result = {'state': state, 'sha': sha}
        if run_id.strip():
            result['run_id'] = run_id.strip()[:32]
        if isinstance(run.get('conclusion'), str) and run['conclusion'].strip():
            result['conclusion'] = run['conclusion'].strip()[:32]
        if isinstance(head, str) and SHA.match(head):
            result['deployed_sha'] = head.lower()
        if isinstance(run.get('url'), str) and run['url'].strip():
            result['run'] = run['url'].strip()[:300]
        return result

    for run in containing:
        if run.get('conclusion') == 'success':
            return run_evidence('success', run)
    for run in containing:
        if run.get('status') in ('queued', 'in_progress', 'waiting', 'requested', 'pending'):
            return run_evidence('pending', run)
    if containing:
        return run_evidence('failure', containing[0])
    if skip_ci:
        return {'state': 'skipped', 'sha': sha}
    return {'state': 'missing', 'sha': sha}


def fetch_origin(repo: str, runner: Callable = subprocess.run, branch: str = 'main') -> None:
    proc = _run(runner, ['git', 'fetch', '--quiet', 'origin', branch], repo, FETCH_TIMEOUT)
    if proc is None or proc.returncode != 0:
        raise RuntimeError(f'git fetch origin {branch} failed; merge state cannot be verified')


def collect(repo: str, shas: Optional[list] = None, runner: Callable = subprocess.run, fetch: bool = True,
            deploy: bool = True, include_head: bool = True, preferred_deploy_sha: Optional[str] = None,
            default_branch: Optional[str] = None) -> dict:
    """Evidence body for POST /api/intake/tasks/<id>/merge-evidence."""
    out: dict[str, Any] = {}
    branch = default_branch if isinstance(default_branch, str) and BRANCH.fullmatch(default_branch) \
        else resolve_default_branch(repo, runner)
    out['default_branch'] = branch
    if fetch:
        fetch_origin(repo, runner, branch)
    head = _run(runner, ['git', 'rev-parse', 'HEAD'], repo) if include_head else None
    head_sha = (head.stdout or '').strip() if head is not None and head.returncode == 0 else ''
    if SHA.match(head_sha):
        out['head'] = head_sha
    branch_proc = _run(runner, ['git', 'rev-parse', '--abbrev-ref', 'HEAD'], repo) if include_head else None
    if branch_proc is not None and branch_proc.returncode == 0 and (branch_proc.stdout or '').strip() not in ('', 'HEAD'):
        out['branch'] = branch_proc.stdout.strip()[:255]
    cherry = _run(runner, ['git', 'cherry', 'origin/' + branch, 'HEAD'], repo) if include_head else None
    if cherry is not None and cherry.returncode == 0:
        out['unmerged'] = sum(1 for line in (cherry.stdout or '').splitlines() if line.startswith('+'))
    wanted = []
    preferred = preferred_deploy_sha.lower() if SHA.match(preferred_deploy_sha or '') else ''
    for sha in ([preferred] if preferred else []) + (shas or []) + ([head_sha] if head_sha else []):
        if SHA.match(sha or '') and sha.lower() not in wanted:
            wanted.append(sha.lower())
    commits = []
    for sha in wanted[:MAX_COMMITS]:
        full = _run(runner, ['git', 'rev-parse', '--verify', '--quiet', sha + '^{commit}'], repo)
        resolved = (full.stdout or '').strip() if full is not None and full.returncode == 0 else ''
        if not SHA.match(resolved):
            commits.append({'sha': sha, 'in_main': False, 'subject': 'not found in this repository'})
            continue
        if any(c['sha'] == resolved for c in commits):
            continue
        in_main = _is_ancestor(runner, repo, resolved, 'origin/' + branch)
        subject = _run(runner, ['git', 'log', '-1', '--format=%s', resolved], repo)
        commits.append({'sha': resolved, 'in_main': in_main is True,
                        **({'subject': subject.stdout.strip()[:160]} if subject is not None and subject.returncode == 0 else {})})
    if commits:
        out['commits'] = commits
        if not deploy:
            return out
        merged = [c for c in commits if c['in_main']]
        # The deploy that matters is the newest merged commit named in the evidence.
        if merged and len(merged) == len(commits):
            # For the private clone, the Hub-recorded worktree head is the intended
            # target; when an explicit repo is supplied, its observed HEAD takes
            # precedence. A green deploy for an older report SHA must not prove a
            # newer worktree head that only has a pending or failed deploy.
            local_head = head_sha if include_head else ''
            merged_shas = {c['sha'] for c in merged}
            target = local_head if local_head in merged_shas else preferred if preferred in merged_shas else merged[0]['sha']
            out['deploy'] = deploy_state(repo, target, runner, branch)
        elif merged:
            out['deploy'] = {'state': 'pending', 'sha': merged[0]['sha']}
        else:
            out['deploy'] = {'state': 'missing'}
    return out
