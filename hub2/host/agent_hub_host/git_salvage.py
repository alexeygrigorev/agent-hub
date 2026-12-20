"""Best-effort, non-forcing preservation of committed work after verified exit."""
import os
import re
import subprocess
import time
from pathlib import Path

from . import isolated_process

DEFAULT_NO_BRANCH_REPOS = frozenset({'alexeygrigorev/bots-management'})


def project_slug(url):
    """Lower-cased `owner/name` of a Git remote URL (https, ssh or scp form), else None."""
    match = re.fullmatch(r'(?:[a-z][a-z0-9+.-]*://(?:[^/@]*@)?[^/]+/|[^/@:\s]+@[^/:\s]+:|[^/:\s]+:)'
                         r'([^/\s]+)/([^/\s]+?)(?:\.git)?/?', url.strip(), re.IGNORECASE)
    return f'{match.group(1)}/{match.group(2)}'.lower() if match else None


def no_branch_repo(destination, no_branch_projects=None):
    """True when `destination` belongs to a no-branch / direct-to-main repo."""
    slug = project_slug(destination) if isinstance(destination, str) else None
    if slug is None:
        return False
    if slug in DEFAULT_NO_BRANCH_REPOS:
        return True
    for item in (no_branch_projects or ()):
        if isinstance(item, str) and slug == item.strip().lower():
            return True
        if isinstance(item, dict):
            names = [item.get('project', ''), *(item.get('aliases') or [])]
            if any(isinstance(name, str) and slug == name.strip().lower() for name in names):
                return True
    return False


def push_held(holds, destination):
    """True when a hold covers the destination. `holds` is None when unknown (fail closed)."""
    if holds is None:
        return True
    slug = project_slug(destination)
    if slug is None:
        return bool(holds)  # cannot identify the project: refuse while any hold exists
    return any(slug == name.lower() for item in holds
               for name in [item.get('project', ''), *item.get('aliases', [])])


def salvage_branch(workspace, timeout=30, holds_fn=None, no_branch_fn=None):
    """Push only the pinned current branch tip. Never commit or change checkout.

    Discover the destination's default branch live, failing closed when it is
    unknown. Do not put remote URLs, Git stderr or credentials in receipts.
    The total command budget also bounds authentication/network failures.

    `holds_fn` returns the Hub push-hold list (or None when it cannot be read).
    A held (or unknown-while-checking) project is never pushed: the tip is kept
    locally under refs/hub-salvage/ and the receipt says `held_local`.
    """
    deadline = time.monotonic() + timeout
    evidence = None
    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GCM_INTERACTIVE': 'never'}

    def git(*args):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired('git', timeout)
        # Own process group + hidden console on Windows, whole tree killed on
        # timeout: a slow child can no longer ^C the host (intake 6fef31d5).
        return isolated_process.run(['git', '-C', str(workspace), *args], env=env,
                              stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, encoding='utf-8', errors='replace', timeout=remaining)

    try:
        root = git('rev-parse', '--show-toplevel')
        if root.returncode or not Path(root.stdout.strip()).samefile(workspace):
            # A non-repository workspace nested beneath some other checkout
            # must never cause that parent checkout's branch to be published.
            return None
        remotes = git('remote')
        names = remotes.stdout.splitlines()
        if remotes.returncode or not names:
            return None
        # Prefer the repository's ordinary origin. Ambiguous destinations are
        # not guessed, and branch tracking an upstream default is not followed.
        remote = 'origin' if 'origin' in names else names[0] if len(names) == 1 else None
        if remote is None or remote.startswith('-'):
            return None
        branch = git('symbolic-ref', '--quiet', 'HEAD')
        head = git('rev-parse', '--verify', 'HEAD^{commit}')
        if branch.returncode or head.returncode:
            return None
        ref, sha = branch.stdout.strip(), head.stdout.strip()
        if not ref.startswith('refs/heads/'):
            return None
        branch = ref[len('refs/heads/'):]
        if not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', sha):
            return None
        evidence = {'repo': root.stdout.strip(), 'remote': remote, 'branch': branch,
                    'head_sha': sha, 'status': 'failed'}
        # Query the push destination, which may differ from the fetch URL.
        urls = git('remote', 'get-url', '--push', '--all', remote)
        destinations = urls.stdout.splitlines()
        if urls.returncode or len(destinations) != 1:
            return {**evidence, 'reason': 'ambiguous_push_destination'}
        destination = destinations[0]
        extra_no_branch = None
        if no_branch_fn is not None:
            try:
                extra_no_branch = no_branch_fn()
            except Exception:
                extra_no_branch = None
        if no_branch_repo(destination, extra_no_branch):
            keep = git('update-ref', 'refs/hub-salvage/' + branch, sha)
            return {**evidence, 'status': 'held_local',
                    'reason': 'no_branch_policy',
                    'local_ref': 'refs/hub-salvage/' + branch if keep.returncode == 0 else None}
        if holds_fn is not None:
            try:
                holds = holds_fn()
            except Exception:
                holds = None
            if push_held(holds, destination):
                keep = git('update-ref', 'refs/hub-salvage/' + branch, sha)
                return {**evidence, 'status': 'held_local',
                        'reason': 'push_hold' if holds is not None else 'push_hold_unknown',
                        'local_ref': 'refs/hub-salvage/' + branch if keep.returncode == 0 else None}
        refs = git('ls-remote', '--symref', '--', destination, 'HEAD', 'refs/heads/' + branch)
        if refs.returncode:
            return {**evidence, 'reason': 'remote_unavailable'}
        default = next((line.split('\t')[0][len('ref: refs/heads/'):]
                        for line in refs.stdout.splitlines()
                        if line.startswith('ref: refs/heads/') and line.endswith('\tHEAD')), None)
        if not default:
            return {**evidence, 'reason': 'default_branch_unknown'}
        if branch == default:
            return None
        remote_sha = next((line.split('\t')[0] for line in refs.stdout.splitlines()
                           if line.endswith('\trefs/heads/' + branch)), None)
        if remote_sha == sha:
            return {**evidence, 'status': 'already_present'}
        if remote_sha and git('merge-base', '--is-ancestor', sha, remote_sha).returncode == 0:
            return {**evidence, 'status': 'already_present'}
        # Use the single verified push URL, not a possibly multi-destination
        # remote, and an explicit SHA/refspec unaffected by push.default/mirror.
        # --no-verify: salvage only preserves an already-committed non-default
        # branch tip; the repo's pre-push gate (minutes of tests) must not run
        # inside reconcile() under a 30 s budget (intake 6fef31d5).
        pushed = git('push', '--porcelain', '--no-verify', '--no-force', '--no-follow-tags',
                     '--recurse-submodules=no', '--', destination, sha + ':refs/heads/' + branch)
        return {**evidence, 'status': 'pushed' if pushed.returncode == 0 else 'failed',
                **({'reason': 'push_rejected'} if pushed.returncode else {})}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {**evidence, 'reason': 'git_unavailable_or_timeout'} if evidence else None
