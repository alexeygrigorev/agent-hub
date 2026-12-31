"""GitHub merge evidence for the Hub2 merge gate (``hub intake merge-check``).

Hub2 validates and journals the evidence; it never calls GitHub itself. This
collector reads GitHub only through ``gh`` (the repo's default branch, the PR,
exact-head checks, the default-branch head and the compare API for ancestry),
so it needs no local checkout of the intake's repository and works for any
project the caller's ``gh`` can read, whether its default branch is ``main``,
``master`` or a custom name. A failed observation is still evidence: Hub shows
its problems and keeps the gate shut.
"""
from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime, timezone
from typing import Callable, Iterable, Optional

SHA = re.compile(r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$', re.I)
REPO = re.compile(r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$')
PR_URL = re.compile(r'https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]{0,9})\b')
BRANCH = re.compile(r'^[A-Za-z0-9._/-]{1,200}$')
GH_TIMEOUT = 90
COMMIT_MESSAGE_LIMIT = 1000
# A line that ties a commit to its intake: the required trailer, the Closes
# form, or a bare intake UUID. Long commit messages are truncated for the
# journal, but these lines are always kept so reconciliation keeps working.
TRAILER_LINE = re.compile(r'(?i)(hub-task\s*:|closes\s+hub\s*:|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})')


def commit_message_for_evidence(message: str) -> str:
    """Bounded commit message with intake trailers preserved: truncation drops
    the middle, never a trailer line, so a long message keeps citing its
    intake for commit-based reconciliation."""
    text = message.strip()
    if len(text) <= COMMIT_MESSAGE_LIMIT:
        return text
    trailers = [line for line in text.splitlines() if TRAILER_LINE.search(line)]
    tail = '\n' + '\n'.join(trailers) if trailers else ''
    head = text[:max(0, COMMIT_MESSAGE_LIMIT - len(tail) - 2)] + '\n…'
    return (head + tail)[:COMMIT_MESSAGE_LIMIT]


def default_branch(repository: str, runner: Callable = subprocess.run,
                   pr_base: Optional[str] = None) -> tuple:
    """Resolve the repository's default branch (e.g. main, master, or a custom name).

    Order: GitHub repository metadata (the registry equivalent for any repo
    the caller's ``gh`` can read) → a readable ``branches/main`` or
    ``branches/master`` → the PR's base ref → ``'main'``. The PR base is only
    a last resort: trusting it before the live probes would make the gate
    tautological (``base_ref == default_branch`` by construction) for work
    merged to a non-default branch. The final fallback keeps old callers
    working; the observation then records which branch it could not determine
    so Hub fails closed instead of checking the wrong one.
    """
    failures: list[str] = []
    repo = _gh(runner, ['api', f'repos/{repository}'], failures)
    if isinstance(repo, dict):
        name = repo.get('default_branch')
        if isinstance(name, str) and BRANCH.fullmatch(name):
            return name, None
    if repo is not None:
        failures.append('repository metadata has no valid default_branch')
    for candidate in ('main', 'master'):
        branch = _gh(runner, ['api', f'repos/{repository}/branches/{candidate}'])
        if isinstance(branch, dict):
            return candidate, None
    if isinstance(pr_base, str) and BRANCH.fullmatch(pr_base):
        return pr_base, None
    return 'main', _with_gh_failure(f'default branch of {repository} could not be determined', failures)


def _with_gh_failure(message: str, failures: list[str]) -> str:
    return f'{message} ({failures[0]})' if failures else message


def _gh_failure(proc) -> str:
    # Journal only fixed diagnostics and numeric codes, since gh output can
    # contain private paths, URLs, credentials or arbitrary API text.
    stderr = proc.stderr or ''
    status = re.search(r'\bHTTP ([45][0-9]{2})\b', stderr)
    if status:
        return f'GitHub HTTP {status[1]}'
    if 'gh auth login' in stderr:
        return 'gh authentication is unavailable'
    for marker, reason in (
        ('no such host', 'DNS lookup failed'),
        ('connection refused', 'connection refused'),
        ('i/o timeout', 'network timeout'),
        ('x509:', 'TLS certificate verification failed'),
    ):
        if marker in stderr.lower():
            return f'gh {reason}'
    return f'gh exited with code {proc.returncode}'


def _gh(runner: Callable, argv: list, failures: Optional[list[str]] = None):
    executable = 'gh'
    try:
        extra = {}
        if runner is subprocess.run:
            from .git_noninteractive import find_gh, noninteractive_env
            executable = find_gh() or executable
            extra.update(env=noninteractive_env(gh_bin=executable), stdin=subprocess.DEVNULL)
        # gh writes UTF-8 JSON; never decode it with the Windows ANSI code page
        # (cp1252 fails on commit messages and patches and reads as "missing").
        proc = runner([executable, *argv], capture_output=True, text=True, encoding='utf-8', errors='replace',
                      timeout=GH_TIMEOUT, check=False, **extra)
    except (OSError, subprocess.SubprocessError) as exc:
        if failures is not None:
            if isinstance(exc, FileNotFoundError):
                failures.append('gh executable not found')
            elif isinstance(exc, subprocess.TimeoutExpired):
                failures.append(f'gh timed out after {GH_TIMEOUT} seconds')
            elif isinstance(exc, OSError):
                failures.append(f'could not launch gh (OS error {exc.errno})')
            else:
                failures.append('gh subprocess failed')
        return None
    if proc is None or proc.returncode != 0:
        if failures is not None:
            failures.append(_gh_failure(proc) if proc is not None else 'gh returned no result')
        return None
    try:
        return json.loads(proc.stdout or '')
    except (TypeError, ValueError):
        if failures is not None:
            failures.append('gh returned invalid JSON')
        return None


def _read_branch_head(repository: str, branch: str, runner: Callable) -> tuple:
    failures: list[str] = []
    result = _gh(runner, ['api', f'repos/{repository}/branches/{branch}'], failures)
    commit = result.get('commit') if isinstance(result, dict) else None
    sha = str(commit.get('sha') or '').lower() if isinstance(commit, dict) else ''
    if SHA.fullmatch(sha):
        return result, sha, None
    return result, '', _with_gh_failure(f'{branch} of {repository} could not be read',
                                        failures or ['branch response has no valid commit SHA'])


def _texts(value) -> Iterable[str]:
    """Every string inside a JSON value (bounded by the Hub history page size)."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item)


def cited_prs(repository: str, events: list) -> list:
    """PR URLs of ``repository`` cited in the intake journal, newest first."""
    found = []
    for event in reversed(events or []):
        for text in _texts(event.get('body') if isinstance(event, dict) else None):
            for match in PR_URL.finditer(text):
                if match.group(1).lower() == repository.lower():
                    url = f'https://github.com/{match.group(1)}/pull/{match.group(2)}'
                    if url not in found:
                        found.append(url)
    return found


def salvage_branches(events: list) -> list:
    """Branches the host pushed for this intake's sessions, newest first."""
    found = []
    for event in reversed(events or []):
        body = event.get('body') if isinstance(event, dict) else None
        salvage = ((body or {}).get('evidence') or {}).get('git_salvage') if isinstance(body, dict) else None
        branch = salvage.get('branch') if isinstance(salvage, dict) else None
        if isinstance(branch, str) and BRANCH.fullmatch(branch) and branch not in found:
            found.append(branch)
    return found


def recorded_direct_main(events: list) -> Optional[tuple]:
    """``(repository, sha)`` of the newest recorded direct-to-main observation,
    when it is newer than any recorded PR observation; else None. A re-check
    without ``--pr``/``--sha`` (the acceptance verifier's) then re-observes that
    exact SHA instead of recording a "no PR" observation over it."""
    for event in reversed(events or []):
        body = event.get('body') if isinstance(event, dict) else None
        evidence = body.get('evidence') if isinstance(body, dict) else None
        if not isinstance(evidence, dict) or evidence.get('kind') != 'merge_gate':
            continue
        if isinstance(evidence.get('pr_url'), str) and PR_URL.match(evidence['pr_url']):
            return None
        sha, repository = str(evidence.get('head_sha') or '').lower(), evidence.get('repository')
        if evidence.get('merge_path') == 'direct_main' and SHA.fullmatch(sha) and isinstance(repository, str) and REPO.fullmatch(repository):
            return repository, sha
    return None


FULL_SHA = re.compile(r'\b(?:[0-9a-f]{64}|[0-9a-f]{40})\b', re.I)
INTAKE_ID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', re.I)
MAX_DISCOVERY_CANDIDATES = 20
TRAILER_SEARCH_PAGE = 30


def observed_shas(events: list) -> set:
    """Full SHAs a recorded merge-gate observation already covers."""
    found = set()
    for event in reversed(events or []):
        body = event.get('body') if isinstance(event, dict) else None
        evidence = body.get('evidence') if isinstance(body, dict) else None
        if not isinstance(evidence, dict) or evidence.get('kind') != 'merge_gate':
            continue
        for key in ('head_sha', 'merge_commit_sha'):
            sha = evidence.get(key)
            if isinstance(sha, str) and SHA.fullmatch(sha):
                found.add(sha.lower())
    return found


def cited_commits(events: list) -> list:
    """Full commit SHAs cited in worker-written records (notes, DONE records,
    completion proofs), newest first. Merge-gate observations are skipped: their
    SHAs were already collected, and Hub's own refusal/alert records quote SHAs
    that must never count as worker citations."""
    seen, found = set(), []
    for event in reversed(events or []):
        body = event.get('body') if isinstance(event, dict) else None
        if not isinstance(body, dict):
            continue
        evidence = body.get('evidence')
        if isinstance(evidence, dict) and evidence.get('kind') == 'merge_gate':
            continue
        for text in _texts(body):
            for match in FULL_SHA.finditer(text):
                sha = match.group(0).lower()
                if sha not in seen:
                    seen.add(sha)
                    found.append(sha)
    return found


def find_landed_commit(repository: str, shas: list, runner: Callable = subprocess.run) -> Optional[str]:
    """First SHA (newest first) that has already landed in the repository's
    default branch, else None. Only ancestry is checked here; the caller
    collects full evidence for the landed SHA."""
    candidates = [sha for sha in (shas or []) if isinstance(sha, str) and SHA.fullmatch(sha)][:MAX_DISCOVERY_CANDIDATES]
    if not candidates:
        return None
    default, _ = default_branch(repository, runner)
    _, main_sha, branch_error = _read_branch_head(repository, default, runner)
    if branch_error:
        return None
    for sha in candidates:
        compare = _gh(runner, ['api', f'repos/{repository}/compare/{sha.lower()}...{main_sha}'])
        if isinstance(compare, dict) and compare.get('status') in {'ahead', 'identical'}:
            return sha.lower()
    return None


def discover_landed_commit(repository: str, events: list, runner: Callable = subprocess.run,
                            intake_id: Optional[str] = None) -> Optional[str]:
    """A journal-cited commit the worker never evidenced, now landed in the
    repository's default branch. Bare ``merge-check`` discovery: the routine
    re-check (which every verifier runs) collects the cited commit once it is
    in main, so Hub's auto-close fires without an explicit ``--sha``.

    When no cited SHA has landed (a worker that pushed straight to main with a
    ``Hub-Task: <intake-id>`` trailer but never wrote the SHA into the
    journal), the intake ID itself is the citation: the newest default-branch
    commit whose message cites it is returned instead. ``intake_id`` must be
    the intake under re-check; without it only SHA citations are discovered.
    """
    if not isinstance(repository, str) or not REPO.fullmatch(repository):
        return None
    already = observed_shas(events or [])
    candidates = [sha for sha in cited_commits(events or []) if sha not in already]
    landed = find_landed_commit(repository, candidates, runner)
    if landed:
        return landed
    if isinstance(intake_id, str) and INTAKE_ID.fullmatch(intake_id.strip()):
        return trailer_landed_commit(repository, intake_id.strip(), runner)
    return None


def trailer_landed_commit(repository: str, intake_id: str, runner: Callable = subprocess.run,
                           per_page: int = TRAILER_SEARCH_PAGE) -> Optional[str]:
    """Newest default-branch commit whose message cites this intake ID.

    Trailer-based discovery for direct-to-main work: the commit carries
    ``Hub-Task: <intake-id>``, ``Closes hub:<intake-id>`` or the bare UUID in
    its message, so the intake links itself without any journal SHA. Caller
    collects full evidence for the returned SHA (ancestry in the default
    branch and green exact-SHA checks still gate); a commit that never landed
    or never turns green never closes anything.
    """
    if (not isinstance(repository, str) or not REPO.fullmatch(repository)
            or not isinstance(intake_id, str) or not INTAKE_ID.fullmatch(intake_id.strip())):
        return None
    try:
        page = max(1, min(100, int(per_page)))
    except (TypeError, ValueError):
        return None
    default, _ = default_branch(repository, runner)
    commits = _gh(runner, ['api', f'repos/{repository}/commits?sha={default}&per_page={page}'])
    if not isinstance(commits, list):
        return None
    needle = intake_id.strip().lower()
    for item in commits:
        if not isinstance(item, dict):
            continue
        sha = str(item.get('sha') or '').lower()
        message = item.get('commit') if isinstance(item.get('commit'), dict) else None
        message = message.get('message') if isinstance(message, dict) else None
        if SHA.fullmatch(sha) and isinstance(message, str) and needle in message.lower():
            return sha
    return None


def find_pr(repository: str, events: list, runner: Callable = subprocess.run) -> Optional[str]:
    """The intake's PR: the newest cited one, else a PR from a salvaged branch."""
    cited = cited_prs(repository, events)
    if cited:
        return cited[0]
    for branch in salvage_branches(events):
        pulls = _gh(runner, ['pr', 'list', '--repo', repository, '--head', branch, '--state', 'all',
                             '--json', 'url,mergedAt', '--limit', '5'])
        if isinstance(pulls, list):
            merged = [p for p in pulls if isinstance(p, dict) and p.get('mergedAt') and isinstance(p.get('url'), str)]
            pick = merged or [p for p in pulls if isinstance(p, dict) and isinstance(p.get('url'), str)]
            if pick:
                return pick[0]['url']
    return None


def _id(value) -> Optional[int]:
    """A GitHub numeric id; anything else (including a bool) is not one."""
    return value if type(value) is int else None


def _pages(items: list, key: str) -> list:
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
    comparison but never identifies the check: a later green execution on the
    same head SHA supersedes an older red one whatever event (push,
    workflow_dispatch, ...) produced either of them."""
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
    """Whether two job definitions show the same execution. The run title names
    the trigger (a push shows the commit message, a dispatch shows the workflow
    name), so across different trigger events only the job name, runner labels
    and step names are compared; within one event the title must match too, so
    a ``run-name`` that shows dispatch inputs keeps those dispatches apart."""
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
    the check: a later-completed execution on the same head SHA supersedes an
    older one whatever event (push, workflow_dispatch, ...) produced either of
    them.

    An execution is left out only when another one demonstrably replaces it: it
    has completed, and a completed execution of the same check from a different
    workflow run began strictly after that (its ``started_at``, or the start of its
    run when it has none) and ran the same thing. The same thing is what GitHub
    recorded for both: the job name, the runner labels and the step names of each
    job record (``read_jobs(run id)`` returns a run's jobs listing), plus the
    run's title within one trigger event (a ``run-name`` showing dispatch inputs
    keeps those dispatches apart; across events the title names the trigger
    itself, so it is not compared). The inputs of a ``workflow_dispatch`` are not
    recorded, so a dispatch that picks another runner or steps is another check,
    and an unreadable or incomplete job record supersedes nothing. Run ids are no
    execution order: a run re-run after a newer run is the latest execution
    whatever its state, so it counts and supersedes. Nothing else is left out: a
    pending execution, one replaced only by a pending execution, executions that
    overlap each other, same-second or missing timestamps, other producers,
    other branches and workflows, a check suite with no matching Actions run on
    this exact SHA, and a check name that occurs more than once in one workflow
    run (distinct jobs of it: which a later run re-executed is not tellable, so
    the whole group counts).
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


def _checks(repository: str, sha: str, runner: Callable) -> dict:
    pages = _gh(runner, ['api', '--paginate', '--slurp', f'repos/{repository}/commits/{sha}/check-runs'])
    status = _gh(runner, ['api', f'repos/{repository}/commits/{sha}/status'])
    if not isinstance(pages, list) or not isinstance(status, dict):
        return {'checks_head_sha': sha, 'checks_state': 'unknown', 'checks_total': 0, 'checks_successful': 0,
                'checks_pending': 0, 'checks_failed': 0, 'checks_superseded': 0,
                'observation_error': 'GitHub exact-head checks could not be read'}
    # Unreadable: no execution is superseded and every check run counts.
    workflow_pages = _gh(runner, ['api', '--paginate', '--slurp', f'repos/{repository}/actions/runs?head_sha={sha}&per_page=100'])
    # One jobs listing per workflow run whose execution may be superseded; unreadable supersedes nothing.
    runs, superseded = _current_runs(sha, pages, workflow_pages, lambda run_id: _gh(
        runner, ['api', '--paginate', '--slurp', f'repos/{repository}/actions/runs/{run_id}/jobs?filter=all&per_page=100']))
    statuses = [item for item in (status.get('statuses') or []) if isinstance(item, dict)]
    succeeded = sum(1 for r in runs if r.get('status') == 'completed' and r.get('conclusion') == 'success')
    successful = sum(1 for r in runs if r.get('status') == 'completed' and r.get('conclusion') in {'success', 'skipped', 'neutral'})
    pending = sum(1 for r in runs if r.get('status') != 'completed')
    failed = len(runs) - successful - pending
    status_ok = sum(1 for s in statuses if s.get('state') == 'success')
    succeeded += status_ok
    successful += status_ok
    pending += sum(1 for s in statuses if s.get('state') == 'pending')
    failed += sum(1 for s in statuses if s.get('state') not in {'success', 'pending'})
    total = len(runs) + len(statuses)
    # GitHub reports combined state 'pending' when there are no legacy statuses at all.
    combined_ok = not statuses or status.get('state') == 'success'
    state = ('success' if total and succeeded and successful == total and combined_ok
             else 'pending' if pending or (statuses and status.get('state') == 'pending') else 'failure')
    return {'checks_head_sha': sha, 'checks_state': state, 'checks_total': total, 'checks_successful': successful,
            'checks_pending': pending, 'checks_failed': failed, 'checks_superseded': superseded}


def collect(repository: str, pr: Optional[str], runner: Callable = subprocess.run,
            now: Callable = lambda: datetime.now(timezone.utc)) -> dict:
    checked_at = now().isoformat().replace('+00:00', 'Z')
    if not isinstance(repository, str) or not REPO.fullmatch(repository):
        return {'kind': 'merge_gate', 'repository': 'unknown/unknown', 'checked_at': checked_at,
                'observation_error': 'the intake project is not a GitHub owner/name repository'}
    evidence = {'kind': 'merge_gate', 'repository': repository, 'checked_at': checked_at, 'base_ref': '',
                'default_branch': '', 'merged_at': None, 'head_sha': '', 'checks_head_sha': '', 'checks_state': 'unknown',
                'checks_total': 0, 'checks_successful': 0, 'checks_pending': 0, 'checks_failed': 0, 'checks_superseded': 0,
                'merge_commit_sha': '', 'main_head_sha': '', 'default_head_sha': '', 'merge_commit_in_main': False}
    errors = []
    pull = None
    if not pr:
        errors.append(f'no pull request of {repository} is cited in the intake; merge the work through a PR and pass --pr <PR URL>')
    else:
        pull = _gh(runner, ['pr', 'view', pr, '--repo', repository, '--json', 'url,baseRefName,headRefOid,mergedAt,mergeCommit'])
        if not isinstance(pull, dict):
            errors.append(f'GitHub pull request {pr} of {repository} could not be read')
            pull = None
    pr_base = pull.get('baseRefName') if isinstance(pull, dict) and isinstance(pull.get('baseRefName'), str) else ''
    default, default_error = default_branch(repository, runner, pr_base or None)
    evidence['default_branch'] = default
    if default_error:
        errors.append(default_error)
    if pull:
        evidence['pr_url'] = pull.get('url') if isinstance(pull.get('url'), str) else ''
        evidence['base_ref'] = pull.get('baseRefName') if isinstance(pull.get('baseRefName'), str) else ''
        evidence['merged_at'] = pull.get('mergedAt') if isinstance(pull.get('mergedAt'), str) and pull.get('mergedAt') else None
        evidence['head_sha'] = str(pull.get('headRefOid') or '').lower()
        merge = pull.get('mergeCommit')
        evidence['merge_commit_sha'] = str((merge or {}).get('oid') or '').lower() if isinstance(merge, dict) else ''
        if SHA.fullmatch(evidence['head_sha']):
            checks = _checks(repository, evidence['head_sha'], runner)
            if checks.get('observation_error'):
                errors.append(checks.pop('observation_error'))
            elif checks['checks_total'] == 0 and evidence['merged_at']:
                # A merged PR whose exact head has no check run or status at all, in a
                # repository without any Actions workflow: it runs no CI. Recorded as
                # such, never as green. A repo with workflows (skipped CI, merged
                # before checks registered) stays blocked.
                workflows = _gh(runner, ['api', f'repos/{repository}/actions/workflows'])
                if isinstance(workflows, dict) and workflows.get('total_count') == 0:
                    checks['checks_state'] = 'none'
                elif not isinstance(workflows, dict):
                    errors.append('GitHub Actions workflows of the repository could not be read')
            evidence.update(checks)
        else:
            errors.append('GitHub pull request head SHA is missing or invalid')
    _, main_sha, branch_error = _read_branch_head(repository, default, runner)
    if branch_error:
        errors.append(branch_error)
    else:
        evidence['main_head_sha'] = main_sha
        evidence['default_head_sha'] = main_sha
        merge_sha = evidence['merge_commit_sha']
        if SHA.fullmatch(merge_sha):
            compare = _gh(runner, ['api', f'repos/{repository}/compare/{merge_sha}...{main_sha}'])
            if isinstance(compare, dict) and compare.get('status') in {'ahead', 'identical'}:
                evidence['merge_commit_in_main'] = True
            elif not isinstance(compare, dict):
                errors.append(f'ancestry of the merge commit in {default} could not be read')
    if errors:
        evidence['observation_error'] = '; '.join(errors)[:1000]
    return evidence


def collect_direct(repository: str, sha: str, runner: Callable = subprocess.run,
                   now: Callable = lambda: datetime.now(timezone.utc)) -> dict:
    """Evidence for work pushed straight to main (no PR exists, none is invented).

    Everything is read from GitHub for the exact SHA: the commit (including its
    message, so Hub's commit-based reconciliation can match the required
    'Hub-Task: <intake-id>' trailer), its own check runs and statuses,
    ancestry in main, and main's GitHub ``protected`` flag (``main_protected``,
    informational: a protected branch can still admit our push, and the SHA in
    main proves it did). Direct-to-main is the default; only an intake that
    explicitly requests a PR must go through one. ``sha`` may be a full SHA or
    a short (7+ hex chars) prefix, resolved to the full SHA against the
    repository.
    """
    checked_at = now().isoformat().replace('+00:00', 'Z')
    if not isinstance(repository, str) or not REPO.fullmatch(repository):
        return {'kind': 'merge_gate', 'repository': 'unknown/unknown', 'checked_at': checked_at,
                'observation_error': 'the intake project is not a GitHub owner/name repository'}
    raw = str(sha or '').lower().strip()
    sha = raw
    errors = []
    if not SHA.fullmatch(sha):
        # Short-SHA convenience: resolve 7+ hex chars via the GitHub commits API.
        if re.fullmatch(r'[0-9a-f]{7,39}', sha):
            resolved = _gh(runner, ['api', f'repos/{repository}/commits/{sha}'])
            got = str(resolved.get('sha') or '').lower() if isinstance(resolved, dict) else ''
            if SHA.fullmatch(got):
                sha = got
            else:
                errors.append(f'commit {raw} of {repository} could not be resolved to a full SHA')
        else:
            errors.append('--sha must be a full commit SHA (or a 7+ char prefix) for direct-to-main evidence')
    evidence = {'kind': 'merge_gate', 'merge_path': 'direct_main', 'repository': repository, 'checked_at': checked_at,
                'base_ref': '', 'default_branch': '', 'merged_at': None, 'head_sha': sha if SHA.fullmatch(sha) else '', 'checks_head_sha': '', 'checks_state': 'unknown',
                'checks_total': 0, 'checks_successful': 0, 'checks_pending': 0, 'checks_failed': 0, 'checks_superseded': 0,
                'merge_commit_sha': '', 'main_head_sha': '', 'default_head_sha': '', 'merge_commit_in_main': False, 'main_protected': True}
    default, default_error = default_branch(repository, runner)
    evidence['default_branch'] = default
    evidence['base_ref'] = default
    if default_error:
        errors.append(default_error)
    if not SHA.fullmatch(sha):
        # Unresolvable input: resolution already recorded the error above.
        evidence['head_sha'] = ''
    else:
        commit = _gh(runner, ['api', f'repos/{repository}/commits/{sha}'])
        got = str(commit.get('sha') or '').lower() if isinstance(commit, dict) else ''
        if got != sha:
            errors.append(f'commit {sha} of {repository} could not be read')
        else:
            evidence['merge_commit_sha'] = got
            date = (((commit.get('commit') or {}).get('committer') or {}).get('date'))
            evidence['merged_at'] = date if isinstance(date, str) and date else None
            message = ((commit.get('commit') or {}).get('message'))
            if isinstance(message, str) and message.strip():
                evidence['commit_message'] = commit_message_for_evidence(message)
            checks = _checks(repository, sha, runner)
            if checks.get('observation_error'):
                errors.append(checks.pop('observation_error'))
            evidence.update(checks)
    branch, main_sha, branch_error = _read_branch_head(repository, default, runner)
    if branch_error:
        errors.append(branch_error)
    else:
        evidence['main_head_sha'] = main_sha
        evidence['default_head_sha'] = main_sha
        evidence['main_protected'] = branch.get('protected') is not False
        if SHA.fullmatch(sha) and evidence['merge_commit_sha']:
            compare = _gh(runner, ['api', f'repos/{repository}/compare/{sha}...{main_sha}'])
            if isinstance(compare, dict) and compare.get('status') in {'ahead', 'identical'}:
                evidence['merge_commit_in_main'] = True
            elif not isinstance(compare, dict):
                errors.append(f'ancestry of the commit in {default} could not be read')
    if errors:
        evidence['observation_error'] = '; '.join(errors)[:1000]
    return evidence
