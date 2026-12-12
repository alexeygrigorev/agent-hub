"""Clone a registered repository that has no checkout under the enrolled roots.

A repo-only start names a qualified workspace token. When no checkout carries
that origin, Hub may send the registry's credential-free HTTPS GitHub URL; the
host clones exactly that origin into its first enrolled root, never anywhere
else, and the launch then resolves the token from a fresh observation.
"""
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from . import isolated_process

from .repository_identity import (canonical_repo_basename, normalize_git_origin, qualified_workspace,
                                  read_git_origin)

REPOSITORY_CLONE_CAPABILITY = 'repo-clone:v1'
CLONE_TIMEOUT_SECONDS = 300
# Same rule as Hub's repositoryCloneUrl: public HTTPS GitHub owner/name only.
_CLONE_URL = re.compile(r'https://github\.com/([A-Za-z0-9_.-]{1,100})/([A-Za-z0-9_.-]{1,100})')
_STAGING_DIR = '.hub-repo-clones'

_LOCKS = {}
_LOCKS_GUARD = threading.Lock()


def _token_lock(token):
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(token, threading.Lock())


def validate_clone_url(url, token):
    """Return the normalized origin for a clone URL bound to `token`, or refuse."""
    match = _CLONE_URL.fullmatch(url) if isinstance(url, str) else None
    if (not match or any(part in {'.', '..'} or part.startswith('-') for part in match.groups())
            or qualified_workspace(url) != token):
        raise ValueError('repository_clone_url_invalid')
    origin = normalize_git_origin(url)
    basename = canonical_repo_basename(origin)
    if not basename or basename in {'.', '..'} or basename.startswith('-'):
        raise ValueError('repository_clone_url_invalid')
    return origin


def _remove_tree(path):
    def make_writable(function, target, _error):
        # Git marks pack objects read-only; Windows refuses to delete those.
        try:
            os.chmod(target, stat.S_IWRITE)
            function(target)
        except OSError:
            pass
    try:
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=make_writable)
        else:
            shutil.rmtree(path, onerror=make_writable)
    except OSError:
        pass


def clone_repository(roots, token, url, runner=isolated_process.run, timeout=CLONE_TIMEOUT_SECONDS):
    """Clone `url` as <first root>/<repo basename>; return that checkout path.

    Concurrent launches of the same token are serialized. An existing target
    that already has this origin is reused; any other existing target is a
    typed conflict and is never touched.
    """
    origin = validate_clone_url(url, token)
    roots = [Path(root) for root in roots]
    if not roots:
        raise ValueError('repository_clone_failed reason=no_enrolled_root')
    root = roots[0]
    target = root / canonical_repo_basename(origin)
    with _token_lock(token):
        if os.path.lexists(target):
            if read_git_origin(target, roots) == origin:
                return target
            raise ValueError('repository_clone_target_conflict')
        # Clone into a non-observed staging directory, then rename: a killed
        # or failed clone never leaves a half-written checkout at the target.
        staging_root = root / _STAGING_DIR
        staging = staging_root / f'{token}-{uuid.uuid4().hex[:12]}'
        try:
            staging_root.mkdir(exist_ok=True)
            try:
                # No shell; `--` ends options so the URL can never be a flag.
                # Git's stderr is never forwarded (it may echo remote details).
                result = runner(['git', 'clone', '--quiet', '--', url, str(staging)], capture_output=True,
                                text=True, timeout=timeout, check=False,
                                env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'})
            except subprocess.TimeoutExpired:
                raise ValueError('repository_clone_failed reason=timeout') from None
            except (OSError, isolated_process.ChildInterrupted):
                raise ValueError('repository_clone_failed reason=git_unavailable') from None
            if result.returncode != 0:
                raise ValueError(f'repository_clone_failed exit_code={int(result.returncode)}')
            if read_git_origin(staging, roots) != origin:
                raise ValueError('repository_clone_failed reason=origin_mismatch')
            if os.path.lexists(target):
                raise ValueError('repository_clone_target_conflict')
            try:
                os.rename(staging, target)
            except OSError:
                raise ValueError('repository_clone_failed reason=rename_failed') from None
        finally:
            if os.path.lexists(staging):
                _remove_tree(staging)
            try:
                staging_root.rmdir()
            except OSError:
                pass
    return target
