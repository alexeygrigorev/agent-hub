"""Automatic disk hygiene for Hub hosts: finished-session artifact cleanup & engine retention.

Deletes only rebuildable untracked/ignored artifacts inside worktrees whose Hub
sessions are finished and idle > 24h, plus superseded managed-engine copies/caches
and superseded host-engine installations not referenced by any running session.
Dry-run is the default; ``--apply`` is explicit.
"""
from __future__ import annotations

import argparse
import ctypes
import datetime
import filecmp
import glob
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Iterable

ARTIFACT_CATEGORIES: dict[str, str] = {
    '.venv': 'venv',
    'node_modules': 'node_modules',
    'target': 'rust_target',
    'dist': 'build_dist',
    'build': 'build_dist',
    '.next': 'build_dist',
    '__pycache__': 'python_cache',
    '.pytest_cache': 'python_cache',
    '.mypy_cache': 'python_cache',
    '.ruff_cache': 'python_cache',
}

FINISHED_SESSION_STATES = frozenset({
    'completed', 'complete', 'stopped', 'failed', 'archived',
    'retired-finished', 'expired',
})

ACTIVE_SESSION_STATES = frozenset({
    'running', 'queued', 'held', 'offered', 'starting', 'launching',
    'pending_admission', 'claimed', 'admitted', 'aborting', 'deadline_stopping',
})

PROTECTED_FILE_SUFFIXES = ('.db', '.sqlite', '.sqlite3', '-wal', '-shm', '.pem', '.key', '.p12', '.pfx', '.mp4', '.mkv', '.webm', '.wav')
PROTECTED_DIR_NAMES = frozenset({'.git', '.codex', '.claude', '.gemini', '.zcodex', '.opencode', 'recordings'})


def default_denylist(home: Path) -> tuple[Path, ...]:
    return (
        home / 'tmp' / 'agent-reports',
        # Standing roles intentionally have no live process during rotation.
        # Their exact working directories must survive the STOP/start gap.
        home / 'git' / 'agent-hub-wt-oncall-run',
        home / 'git' / 'agent-hub-wt-orchestrator-run',
        home / 'git' / 'relay',
        home / 'git' / 'academy',
        home / 'recordings',
        home / '.config' / 'agent-hub' / 'providers',
        home / '.config' / 'agent-hub' / 'v2-journal.sqlite',
    )


def _is_under(path: Path, parent: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(parent.resolve(strict=False))
        return True
    except ValueError:
        return False


def is_denylisted(path: Path, denylist: Iterable[Path]) -> bool:
    resolved = path.resolve(strict=False)
    for denied in denylist:
        denied_resolved = denied.resolve(strict=False)
        if resolved == denied_resolved or _is_under(resolved, denied_resolved):
            return True
    name_lower = path.name.lower()
    if name_lower.startswith('credentials') or name_lower.startswith('.env'):
        return True
    if any(name_lower.endswith(sfx) for sfx in PROTECTED_FILE_SUFFIXES):
        return True
    return False


def dir_size_bytes(path: Path) -> int:
    try:
        if path.is_symlink() or path.is_file():
            return path.lstat().st_size
    except OSError:
        return 0
    if shutil.which('du'):
        try:
            proc = subprocess.run(
                ['du', '-sb', '--', str(path)],
                capture_output=True, text=True, timeout=30, check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                first = proc.stdout.split(None, 1)[0]
                if first.isdigit():
                    return int(first)
        except (OSError, subprocess.SubprocessError):
            pass
    total = 0
    try:
        stack = [path]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        try:
                            if entry.is_symlink():
                                total += entry.stat(follow_symlinks=False).st_size
                            elif entry.is_dir(follow_symlinks=False):
                                stack.append(Path(entry.path))
                            else:
                                total += entry.stat(follow_symlinks=False).st_size
                        except OSError:
                            continue
            except OSError:
                continue
    except OSError:
        return 0
    return total


def scan_open_paths(targets: Iterable[Path]) -> tuple[set[Path], bool]:
    """Return (opened_targets, scan_complete). Fail closed if /proc cannot be read."""
    resolved_targets = {t.resolve(strict=False): t for t in targets if t.exists()}
    if not resolved_targets:
        return set(), True
    if os.name != 'posix' or not Path('/proc').is_dir():
        return set(), True
    found: set[Path] = set()
    my_uid = os.getuid()
    is_root = os.geteuid() == 0

    def _check(raw: str) -> None:
        if not raw or not raw.startswith('/'):
            return
        cleaned = os.path.normpath(raw.removesuffix(' (deleted)'))
        cur = Path(cleaned)
        while True:
            if cur in resolved_targets:
                found.add(resolved_targets[cur])
            if cur.parent == cur:
                return
            cur = cur.parent

    try:
        procs = glob.glob('/proc/[0-9]*')
    except OSError:
        return set(), False

    for proc in procs:
        try:
            if not is_root and os.stat(proc).st_uid != my_uid:
                continue
        except OSError:
            continue
        for sub in ('cwd', 'fd/*'):
            for item in glob.glob(os.path.join(proc, sub)):
                try:
                    _check(os.readlink(item))
                except OSError:
                    continue
        try:
            with open(os.path.join(proc, 'maps'), encoding='utf-8', errors='replace') as fh:
                for line in fh:
                    parts = line.rstrip().split(None, 5)
                    if len(parts) == 6:
                        _check(parts[5])
        except OSError:
            continue
    return found, True


def _parse_ts_seconds(value: Any) -> float | None:
    if isinstance(value, (int, float)) and value > 0:
        return value / 1000.0 if value > 1e11 else float(value)
    if isinstance(value, str) and value.strip():
        s = value.strip()
        if s.isdigit():
            v = int(s)
            return v / 1000.0 if v > 1e11 else float(v)
        try:
            dt = datetime.datetime.fromisoformat(s.replace('Z', '+00:00'))
            return dt.timestamp()
        except ValueError:
            return None
    return None


def load_hub_sessions(sessions_json: Path | None = None) -> list[dict[str, Any]] | None:
    if sessions_json is not None:
        try:
            data = json.loads(sessions_json.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            return None
    else:
        try:
            proc = subprocess.run(
                ['hub', 'sessions', 'list', '--json', '--all'],
                capture_output=True, text=True, timeout=60, check=False,
            )
            if proc.returncode != 0:
                return None
            data = json.loads(proc.stdout)
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            return None
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        if data.get('next_cursor') not in (None, ''):
            return None
        items = data.get('items') if 'items' in data else data.get('sessions')
        if isinstance(items, list):
            return [x for x in items if isinstance(x, dict)]
    return None


def _session_workspace(session: dict[str, Any]) -> str | None:
    for key in ('workspace', 'cwd', 'requested_workspace'):
        val = session.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _session_state(session: dict[str, Any]) -> str:
    return str(session.get('state') or session.get('status') or session.get('phase') or '').strip().lower()


def _session_finished_idle_ok(
    worktree: Path,
    sessions: list[dict[str, Any]],
    *,
    now_s: float,
    min_idle_hours: float,
) -> tuple[bool, str]:
    wt_resolved = worktree.resolve(strict=False)
    matching: list[dict[str, Any]] = []
    for s in sessions:
        ws = _session_workspace(s)
        if not ws:
            continue
        ws_resolved = Path(ws).resolve(strict=False)
        if ws_resolved == wt_resolved or _is_under(ws_resolved, wt_resolved) or _is_under(wt_resolved, ws_resolved):
            matching.append(s)
    if not matching:
        return False, 'no_hub_session'
    latest_ts = 0.0
    for s in matching:
        state = _session_state(s)
        if state in ACTIVE_SESSION_STATES or state not in FINISHED_SESSION_STATES:
            return False, f'session_active_or_unknown:{state or "unknown"}'
        ts = _parse_ts_seconds(s.get('updated_at')) or _parse_ts_seconds(s.get('last_activity_at')) or _parse_ts_seconds(s.get('created_at'))
        if ts is None:
            return False, 'session_timestamp_missing'
        latest_ts = max(latest_ts, ts)
    idle_hours = (now_s - latest_ts) / 3600.0
    if idle_hours <= min_idle_hours:
        return False, f'idle_{idle_hours:.1f}h_le_{min_idle_hours:.0f}h'
    return True, f'finished_idle_{idle_hours:.1f}h'


def measure_mount_used_pct(mount: Path) -> float:
    if hasattr(os, 'statvfs'):
        st = os.statvfs(mount)
        frsize = st.f_frsize or st.f_bsize
        used = (st.f_blocks - st.f_bfree) * frsize
        avail = st.f_bavail * frsize
        denom = used + avail
        return (used * 100.0 / denom) if denom > 0 else 0.0
    usage = shutil.disk_usage(mount)
    return (usage.used * 100.0 / usage.total) if usage.total > 0 else 0.0


def measure_mount_free_pct(mount: Path) -> float:
    """Return available percentage of total blocks (avail / total * 100), matching hetzner-disk-check."""
    if hasattr(os, 'statvfs'):
        st = os.statvfs(mount)
        frsize = st.f_frsize or st.f_bsize
        total = st.f_blocks * frsize
        avail = st.f_bavail * frsize
        return (avail * 100.0 / total) if total > 0 else 0.0
    usage = shutil.disk_usage(mount)
    return (usage.free * 100.0 / usage.total) if usage.total > 0 else 0.0


def _dir_newest_mtime(path: Path, *, max_entries: int = 200) -> float:
    try:
        latest = path.lstat().st_mtime
    except OSError:
        return time.time()
    seen = 0
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    seen += 1
                    if seen > max_entries:
                        return latest
                    if entry.name in PROTECTED_DIR_NAMES:
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                        if st.st_mtime > latest:
                            latest = st.st_mtime
                        if entry.is_dir(follow_symlinks=False) and not entry.is_symlink():
                            stack.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue
    return latest


def discover_project_dirs(home: Path) -> list[Path]:
    found: dict[Path, Path] = {}
    for base in (home / 'work', home / 'git'):
        if not base.is_dir():
            continue
        try:
            for entry in base.iterdir():
                if entry.is_dir() and not entry.is_symlink():
                    found[entry.resolve(strict=False)] = entry
        except OSError:
            continue
    return sorted(found.values())


IGNORED_DATA = 'ignored_data'
IGNORED_DATA_SUFFIXES = (
    '-journal', '.rdb', '.dmp', '.pgdump', '.duckdb', '.parquet', '.csv', '.rar', '.lz4', '.tbz2', '.txz',
    '.mp3', '.m4a', '.flac', '.ogg', '.opus', '.mov', '.avi', '.jpg', '.jpeg', '.png', '.gif', '.webp',
)
# Contents of these come from a package manager or interpreter. build/, dist/ and
# target/ stay out: an export or a database can be written there.
REGENERATED_DIR_NAMES = frozenset(
    name for name, category in ARTIFACT_CATEGORIES.items() if category in ('venv', 'node_modules', 'python_cache')
)


def _ignored_data(wt: Path) -> str | None:
    """Name one git-ignored data file or nested repository in wt; git status shows neither."""
    listing = subprocess.run(
        ['git', '-C', str(wt), 'ls-files', '-z', '--others', '--ignored', '--exclude-standard'],
        capture_output=True, timeout=30, check=True,
    )
    if listing.stderr:  # git exits 0 when it cannot open a directory
        return 'unreadable_directory'
    data_dirs = DATA_PROTECTED_NAMES - PROTECTED_DIR_NAMES | {'recordings'}
    for raw in listing.stdout.split(b'\0'):
        name = os.fsdecode(raw)
        if name.endswith('/'):  # git lists a nested repository as a directory
            return name
        if name and REGENERATED_DIR_NAMES.isdisjoint(Path(name).parts[:-1]) and (
            is_denylisted(wt / name, ())
            or not data_dirs.isdisjoint(Path(name.lower()).parts)
            or name.lower().endswith(DATA_PROTECTED_SUFFIXES + IGNORED_DATA_SUFFIXES)
        ):
            return name
    return None


def is_worktree_safe_to_prune(wt: Path) -> tuple[bool, str]:
    """Return (True, reason) only for clean, linked git worktrees with no unpushed/unmerged work."""
    try:
        inside = subprocess.run(
            ['git', '-C', str(wt), 'rev-parse', '--is-inside-work-tree'],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if inside.returncode != 0 or inside.stdout.strip() != 'true':
            return False, 'not_git_worktree'
        git_dir = subprocess.run(
            ['git', '-C', str(wt), 'rev-parse', '--path-format=absolute', '--git-dir'],
            capture_output=True, text=True, timeout=10, check=False,
        )
        common_dir = subprocess.run(
            ['git', '-C', str(wt), 'rev-parse', '--path-format=absolute', '--git-common-dir'],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if git_dir.returncode != 0 or common_dir.returncode != 0:
            return False, 'git_dir_unknown'
        if Path(git_dir.stdout.strip()).resolve(strict=False) == Path(common_dir.stdout.strip()).resolve(strict=False):
            return False, 'main_checkout_not_linked_worktree'

        status = subprocess.run(
            ['git', '-C', str(wt), 'status', '--porcelain', '--untracked-files=normal'],
            capture_output=True, text=True, timeout=15, check=False,
        )
        if status.returncode != 0 or status.stdout.strip():
            return False, 'dirty_worktree'

        # Check if HEAD is merged into origin/main or origin/master
        merged = False
        for ref in ('refs/remotes/origin/main', 'refs/remotes/origin/master', 'refs/heads/main', 'refs/heads/master'):
            chk = subprocess.run(
                ['git', '-C', str(wt), 'merge-base', '--is-ancestor', 'HEAD', ref],
                capture_output=True, text=True, timeout=10, check=False,
            )
            if chk.returncode == 0:
                merged = True
                break
        if not merged:
            # Also check if upstream exists and has 0 unpushed commits
            up = subprocess.run(
                ['git', '-C', str(wt), 'rev-list', '--count', '@{u}..HEAD'],
                capture_output=True, text=True, timeout=10, check=False,
            )
            if up.returncode != 0 or (up.stdout.strip().isdigit() and int(up.stdout.strip()) > 0):
                return False, 'unpushed_or_unmerged_work'
            return False, 'not_merged_to_default_branch'

        if data := _ignored_data(wt):
            return False, f'{IGNORED_DATA}:{data}'
        return True, 'merged_clean_worktree'
    except (OSError, subprocess.SubprocessError):
        return False, 'git_check_failed'


def _prune_worktree(wt: Path) -> bool:
    try:
        common_res = subprocess.run(
            ['git', '-C', str(wt), 'rev-parse', '--path-format=absolute', '--git-common-dir'],
            capture_output=True, text=True, timeout=10, check=False,
        )
        common_parent = Path(common_res.stdout.strip()).parent if common_res.returncode == 0 else None
        if common_parent and common_parent.is_dir():
            rm = subprocess.run(
                ['git', '-C', str(common_parent), 'worktree', 'remove', '--force', str(wt)],
                capture_output=True, text=True, timeout=30, check=False,
            )
            if rm.returncode == 0 and not wt.exists():
                return True
        if _safe_remove_dir(wt):
            if common_parent and common_parent.is_dir():
                subprocess.run(
                    ['git', '-C', str(common_parent), 'worktree', 'prune'],
                    capture_output=True, text=True, timeout=15, check=False,
                )
            return True
        return False
    except (OSError, subprocess.SubprocessError):
        return False


def _parse_docker_size(raw: str) -> int | None:
    import re
    m = re.search(r'([0-9]+(?:\.[0-9]+)?)\s*(B|KB|MB|GB|TB|KiB|MiB|GiB|TiB)', raw, re.I)
    if not m:
        return None
    unit = m.group(2).upper()
    base = 1024 if unit.endswith('IB') else 1000
    power = {'B': 0, 'KB': 1, 'KIB': 1, 'MB': 2, 'MIB': 2, 'GB': 3, 'GIB': 3, 'TB': 4, 'TIB': 4}[unit]
    return int(float(m.group(1)) * (base ** power))


def plan_and_clean_docker(*, apply: bool, min_age_hours: float = 24.0) -> list[dict[str, Any]]:
    if not shutil.which('docker'):
        return []
    try:
        info = subprocess.run(['docker', 'info'], capture_output=True, text=True, timeout=10, check=False)
        if info.returncode != 0:
            return []
        df = subprocess.run(
            ['docker', 'system', 'df', '--format', '{{.Type}}|{{.Reclaimable}}'],
            capture_output=True, text=True, timeout=15, check=False,
        )
        if df.returncode != 0:
            return []
    except (OSError, subprocess.SubprocessError):
        return []

    reclaimable_images = 0
    reclaimable_build = 0
    for line in df.stdout.splitlines():
        parts = line.split('|', 1)
        if len(parts) != 2:
            continue
        kind, val = parts[0].strip(), parts[1].strip()
        if kind == 'Images':
            reclaimable_images = _parse_docker_size(val) or 0
        elif kind == 'Build Cache':
            reclaimable_build = _parse_docker_size(val) or 0

    results: list[dict[str, Any]] = []
    until = f'{int(max(1, min_age_hours))}h'
    for path, estimate, command, reason in (
        ('docker:unused-images', reclaimable_images, ['image', 'prune', '-a'], 'unused_docker_images'),
        ('docker:build-cache', reclaimable_build, ['builder', 'prune'], 'docker_build_cache'),
    ):
        if estimate <= 0:
            continue
        status = 'WOULD_REMOVE'
        size = estimate
        if apply:
            size = 0
            status = 'REMOVE_FAILED'
            try:
                pr = subprocess.run(
                    ['docker', *command, '-f', '--filter', f'until={until}'],
                    capture_output=True, text=True, timeout=60, check=False,
                )
            except (OSError, subprocess.SubprocessError):
                pass
            else:
                if pr.returncode == 0:
                    status = 'RECLAIM_UNKNOWN'
                    for line in reversed(pr.stdout.splitlines()):
                        label, _, amount = line.partition(':')
                        if label.strip() in ('Total reclaimed space', 'Total'):
                            reported_size = _parse_docker_size(amount)
                            if reported_size is not None:
                                size = reported_size
                                status = 'REMOVED' if size > 0 else 'NO_CHANGE'
                            break
        results.append({
            'path': path,
            'category': 'docker_images',
            'bytes': size,
            'status': status,
            'reason': f'{reason}_until_{until}',
        })
    return results


def _dir_newest_mtime_idle_ok(path: Path, *, now_s: float, min_idle_hours: float) -> tuple[bool, str]:
    latest = _dir_newest_mtime(path)
    idle_hours = (now_s - latest) / 3600.0
    if idle_hours <= min_idle_hours:
        return False, f'mtime_idle_{idle_hours:.1f}h_le_{min_idle_hours:.0f}h'
    return True, f'mtime_idle_{idle_hours:.1f}h'


def discover_worktrees(home: Path, extra_roots: Iterable[Path] = ()) -> list[Path]:
    patterns = [
        str(home / 'git' / '*-wt-*'),
        str(home / 'git' / '*' / '.local' / 'hub-worktrees' / '*'),
        str(home / 'work' / '*' / '.local' / 'hub-worktrees' / '*'),
        str(home / 'git' / '*' / '.claude' / 'worktrees' / '*'),
    ]
    found: dict[Path, Path] = {}
    for pat in patterns:
        for raw in glob.glob(pat):
            p = Path(raw)
            if p.is_dir():
                found[p.resolve(strict=False)] = p
    for root in extra_roots:
        if root.is_dir():
            found[root.resolve(strict=False)] = root
    return sorted(found.values())


def discover_nested_hub_worktrees(home: Path, mount: Path) -> set[Path]:
    """Find artifact-retention candidates in Hub worktrees under nested checkouts."""
    device = mount.stat().st_dev
    result: set[Path] = set()
    for base in (home / 'work', home / 'git'):
        for path in base.glob('*/*/.local/hub-worktrees/*'):
            try:
                git_link = path / '.git'
                if (
                    path.resolve() == path.absolute()
                    and path.is_dir()
                    and path.stat().st_dev == device
                    and git_link.is_file()
                    and not git_link.is_symlink()
                ):
                    result.add(path)
            except (OSError, RuntimeError):
                continue
    return result


def _is_git_repo(path: Path) -> bool:
    try:
        proc = subprocess.run(
            ['git', '-C', str(path), 'rev-parse', '--is-inside-work-tree'],
            capture_output=True, text=True, timeout=10, check=False,
        )
        return proc.returncode == 0 and proc.stdout.strip() == 'true'
    except (OSError, subprocess.SubprocessError):
        return False


def _enclosing_git_roots(path: Path) -> list[Path]:
    return [parent for parent in path.resolve(strict=False).parents if os.path.lexists(parent / '.git')]


def _may_hold_tracked_files(path: Path) -> bool:
    """Return True if path holds git-tracked files, or if git cannot tell."""
    path = path.resolve(strict=False)
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env['GIT_LITERAL_PATHSPECS'] = '1'
    for root in _enclosing_git_roots(path):
        # Without the ceiling, git skips an unusable .git and answers for an outer repository.
        env['GIT_CEILING_DIRECTORIES'] = str(root.parent)
        try:
            tracked = subprocess.run(
                ['git', '-C', str(root), 'ls-files', '-z', '--', str(path.relative_to(root))],
                capture_output=True, timeout=10, check=True, env=env,
            )
            index = subprocess.run(
                ['git', '-C', str(root), 'rev-parse', '--git-path', 'index'],
                capture_output=True, timeout=10, check=True, env=env,
            )
        except (OSError, subprocess.SubprocessError):
            return True
        # Without an index git lists nothing and still succeeds.
        if tracked.stdout or not (root / os.fsdecode(index.stdout.rstrip(b'\n'))).is_file():
            return True

    # A repository inside path has its own tracked files, which outer ones do not list.
    unreadable: list[OSError] = []
    for parent, dirs, files in os.walk(path, onerror=unreadable.append):
        if '.git' in dirs:
            return True
        # uv marks its source cache with an empty .git file.
        if '.git' in files:
            try:
                empty = os.lstat(os.path.join(parent, '.git')).st_size == 0
            except OSError:
                return True
            if not (empty and os.path.basename(parent).startswith('sdists-v')):
                return True
    return bool(unreadable)


def _is_rust_target(path: Path) -> bool:
    return (path.parent / 'Cargo.toml').is_file() or (path / 'CACHEDIR.TAG').is_file()


def find_rebuildable_artifacts(
    worktree: Path, denylist: Iterable[Path], *, separate: Iterable[Path] = (), max_depth: int = 4,
) -> list[tuple[Path, str]]:
    """Find artifact dirs inside worktree by name; callers must still rule out tracked files.

    Worktrees in separate are not entered: they get their own pass with their own checks.
    """
    separate = set(separate)
    results: list[tuple[Path, str]] = []
    stack: list[tuple[Path, int]] = [(worktree, 0)]
    while stack:
        cur, depth = stack.pop()
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except OSError:
            continue
        for entry in entries:
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
            name = entry.name
            if name in PROTECTED_DIR_NAMES:
                continue
            p = Path(entry.path)
            if os.path.ismount(p):
                continue
            if p in separate or is_denylisted(p, denylist):
                continue
            if name in ARTIFACT_CATEGORIES:
                if name != 'target' or _is_rust_target(p):
                    results.append((p, ARTIFACT_CATEGORIES[name]))
                continue
            if depth + 1 < max_depth:
                stack.append((p, depth + 1))
    return sorted(results, key=lambda x: str(x[0]))


def plan_managed_engines_retention(
    managed_root: Path,
    sessions: list[dict[str, Any]] | None,
    denylist: Iterable[Path],
) -> list[tuple[Path, str, str]]:
    """Return [(path, category, reason)] for superseded managed-engine entries/caches."""
    if not managed_root.is_dir():
        return []
    candidates: list[tuple[Path, str, str]] = []
    state_file = managed_root / 'state.json'
    active_dirs: set[str] = set()
    if state_file.is_file():
        try:
            entries = json.loads(state_file.read_text(encoding='utf-8'))
            if isinstance(entries, list):
                for item in entries:
                    if isinstance(item, dict) and item.get('label') and item.get('revision'):
                        active_dirs.add(f"{item['label']}-{item['revision']}")
        except (OSError, json.JSONDecodeError):
            # Fail closed on unreadable state.json: only consider cache dirs
            active_dirs = set()

    running_text = json.dumps(sessions or []) if sessions is not None else ''
    if active_dirs:
        for entry in sorted(managed_root.iterdir()):
            if not entry.is_dir() or entry.is_symlink():
                continue
            name = entry.name
            if name in ('engine-launch', 'npm-cache') or name.startswith('opencode-device-') or name in active_dirs:
                continue
            # Keep if any running session references this directory name
            if sessions is None or (name in running_text):
                continue
            # Only prune versioned/revisioned engine directories (<label>-<uuid/rev>)
            if '-' in name and not is_denylisted(entry, denylist):
                candidates.append((entry, 'managed_engines', 'superseded_managed_engine_unreferenced'))

    # Safe regenerable package caches inside managed-engines/*/home/.cache/{uv,pip} & .npm
    queued_parents = {p.resolve(strict=False) for p, _, _ in candidates}
    for entry in sorted(managed_root.iterdir()):
        if entry.resolve(strict=False) in queued_parents:
            continue
        home_dir = entry / 'home'
        if not home_dir.is_dir():
            continue
        for rel in (
            Path('.cache/uv'), Path('.cache/pip'), Path('.npm'),
            Path('.cache/ms-playwright'), Path('.cache/pnpm'),
        ):
            cache_dir = home_dir / rel
            if cache_dir.is_dir() and not cache_dir.is_symlink() and not is_denylisted(cache_dir, denylist):
                candidates.append((cache_dir, 'managed_engines', f'managed_engine_cache:{rel}'))
    return candidates


HOST_ENGINE_PREFIXES = frozenset({'codex', 'claude', 'opencode', 'agy', 'copilot', 'zcodex'})
# Reconcile installs a fresh tree per repair and orphans the previous one; the
# published binary is the only live tree. A 1h grace plus ready.json, the
# session inventory and the /proc open scan bound that churn without ever
# touching the tree ready.json currently publishes.
HOST_ENGINE_IDLE_HOURS = 1.0


def _host_engine_live_installations(host_root: Path, installations: Path) -> set[str] | None:
    """Installation dir names ready.json publishes; None fails closed."""
    try:
        data = json.loads((host_root / 'ready.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    root_resolved = installations.resolve(strict=False)
    live: set[str] = set()
    for value in data.values():
        raw = value.get('path') if isinstance(value, dict) else value
        if not isinstance(raw, str):
            continue
        try:
            rel = Path(raw).resolve(strict=False).relative_to(root_resolved)
        except ValueError:
            continue
        if rel.parts:
            live.add(rel.parts[0])
    return live


def plan_host_engines_retention(
    host_root: Path,
    sessions: list[dict[str, Any]] | None,
    denylist: Iterable[Path],
    *,
    now_s: float | None = None,
    min_idle_hours: float = HOST_ENGINE_IDLE_HOURS,
) -> list[tuple[Path, str, str]]:
    """Return superseded host-engine installations (<engine>-<suffix> trees).

    Fail closed when ready.json is missing/unreadable. Only a tree ready.json
    no longer publishes and idle past the grace window is a candidate; when a
    session inventory is available, trees it references are also kept. The
    inventory is not required: ready.json is updated under the reconcile lock,
    and run_hygiene's /proc open scan protects trees still in use.
    """
    installations = host_root / 'installations'
    if installations.is_symlink() or not installations.is_dir():
        return []
    live = _host_engine_live_installations(host_root, installations)
    if live is None:
        return []
    now_s = time.time() if now_s is None else now_s
    running_text = json.dumps(sessions or []) if sessions is not None else ''
    candidates: list[tuple[Path, str, str]] = []
    for entry in sorted(installations.iterdir()):
        if not entry.is_dir() or entry.is_symlink():
            continue
        if entry.name.split('-', 1)[0] not in HOST_ENGINE_PREFIXES:
            continue
        if entry.name in live or is_denylisted(entry, denylist):
            continue
        if entry.name in running_text:
            continue
        try:
            idle_hours = (now_s - entry.lstat().st_mtime) / 3600.0
        except OSError:
            continue
        if idle_hours <= min_idle_hours:
            continue
        candidates.append((entry, 'host_engines', 'superseded_host_engine_installation'))
    return candidates


def _safe_remove_dir(path: Path) -> bool:
    if os.path.ismount(path):
        return False
    def _onerror(func: Callable[..., Any], p: str, _exc: Any) -> None:
        try:
            os.chmod(p, 0o700)
            func(p)
        except (OSError, TypeError):  # rmtree also reports os.open, which needs flags
            pass
    try:
        shutil.rmtree(path, onerror=_onerror)
        return not path.exists()
    except OSError:
        return False


def run_hygiene(
    *,
    apply: bool = False,
    home: Path | None = None,
    state_dir: Path | None = None,
    sessions_json: Path | None = None,
    extra_worktrees: Iterable[Path] = (),
    min_idle_hours: float = 24.0,
    min_used_pct: float | None = None,
    include_docker: bool = True,
    now_s: float | None = None,
    denylist: Iterable[Path] | None = None,
    managed_root: Path | None = None,
    host_engines_root: Path | None = None,
    mount_path: Path = Path('/'),
) -> dict[str, Any]:
    home = home or Path.home()
    state_dir = state_dir or (home / '.local' / 'state' / 'hub-disk-hygiene')
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        runtime = os.environ.get('XDG_RUNTIME_DIR')
        fallback_base = Path(runtime) if runtime and os.path.isdir(runtime) else Path('/dev/shm')
        state_dir = fallback_base / f'hub-disk-hygiene-{os.getuid()}'
        state_dir.mkdir(parents=True, exist_ok=True)
    log_path = state_dir / 'hygiene.log'
    now_s = time.time() if now_s is None else now_s
    deny = tuple(denylist) if denylist is not None else default_denylist(home)
    managed_root = managed_root or (home / '.config' / 'agent-hub' / 'managed-engines')
    host_engines_root = host_engines_root or (home / '.config' / 'agent-hub' / 'host-engines')

    df_before = shutil.disk_usage(mount_path)
    used_pct = measure_mount_used_pct(mount_path)
    categories: dict[str, int] = {
        'venv': 0,
        'node_modules': 0,
        'rust_target': 0,
        'build_dist': 0,
        'python_cache': 0,
        'managed_engines': 0,
        'host_engines': 0,
        'docker_images': 0,
        'stale_worktrees': 0,
    }
    actions: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    artifacts_allowed = min_used_pct is None or used_pct >= min_used_pct
    if not artifacts_allowed:
        skipped.append({'path': str(mount_path), 'reason': f'used_{used_pct:.1f}_lt_{min_used_pct:.0f}'})

    sessions = load_hub_sessions(sessions_json)
    worktrees = discover_worktrees(home, extra_worktrees)
    nested_worktrees = (
        discover_nested_hub_worktrees(home, mount_path).difference(worktrees)
        if artifacts_allowed and sessions is not None
        else set()
    )
    worktrees = sorted([*worktrees, *nested_worktrees])
    wt_resolved_set = {w.resolve(strict=False) for w in worktrees}
    separate = wt_resolved_set.union(worktrees)
    project_dirs = [p for p in discover_project_dirs(home) if p.resolve(strict=False) not in wt_resolved_set] if artifacts_allowed else []

    engine_candidates = plan_managed_engines_retention(managed_root, sessions, deny) if artifacts_allowed else []
    host_engine_candidates = (
        plan_host_engines_retention(host_engines_root, sessions, deny, now_s=now_s)
        if artifacts_allowed else []
    )
    scan_targets = (
        list(worktrees) + list(project_dirs)
        + [p for p, _, _ in engine_candidates] + [p for p, _, _ in host_engine_candidates]
    )
    opened, scan_ok = scan_open_paths(scan_targets)
    opened_resolved = {o.resolve(strict=False) for o in opened}

    if not scan_ok:
        skipped.append({'path': 'ALL', 'reason': 'proc_open_scan_incomplete'})
    else:
        for wt in worktrees:
            wt_resolved = wt.resolve(strict=False)
            if is_denylisted(wt, deny):
                skipped.append({'path': str(wt), 'reason': 'denylisted'})
                continue
            if wt in opened or wt_resolved in opened_resolved:
                skipped.append({'path': str(wt), 'reason': 'live_process_open'})
                continue

            # AC3: Prune closed/merged Hub worktrees with no unpushed work and no active session
            has_active = False
            if sessions is not None:
                for s in sessions:
                    ws = _session_workspace(s)
                    if not ws:
                        continue
                    ws_res = Path(ws).resolve(strict=False)
                    if ws_res == wt_resolved or _is_under(ws_res, wt_resolved) or _is_under(wt_resolved, ws_res):
                        if _session_state(s) in ACTIVE_SESSION_STATES:
                            has_active = True
                            break
            if wt not in nested_worktrees and not has_active:
                prune_ok, prune_reason = is_worktree_safe_to_prune(wt)
                if prune_ok:
                    size = dir_size_bytes(wt)
                    status = 'WOULD_REMOVE'
                    if apply:
                        status = 'REMOVED' if _prune_worktree(wt) else 'REMOVE_FAILED'
                    if status in ('WOULD_REMOVE', 'REMOVED'):
                        categories['stale_worktrees'] += size
                    actions.append({
                        'path': str(wt),
                        'worktree': str(wt),
                        'category': 'stale_worktrees',
                        'bytes': size,
                        'status': status,
                        'reason': prune_reason,
                    })
                    continue
                if prune_reason.startswith((IGNORED_DATA, 'git_check_failed')):
                    # Artifact cleanup would delete data that sits in build/ or dist/.
                    skipped.append({'path': str(wt), 'reason': prune_reason})
                    continue

            if not artifacts_allowed:
                continue

            if sessions is not None:
                ok, reason = _session_finished_idle_ok(wt, sessions, now_s=now_s, min_idle_hours=min_idle_hours)
            else:
                ok, reason = _dir_newest_mtime_idle_ok(wt, now_s=now_s, min_idle_hours=min_idle_hours)
            if not ok:
                skipped.append({'path': str(wt), 'reason': reason})
                continue
            if wt in nested_worktrees and not _is_git_repo(wt):
                skipped.append({'path': str(wt), 'reason': 'nested_worktree_git_check_failed'})
                continue

            for art_path, cat in find_rebuildable_artifacts(wt, deny, separate=separate):
                if _may_hold_tracked_files(art_path):
                    skipped.append({'path': str(art_path), 'reason': 'git_tracked_or_unknown'})
                    continue
                size = dir_size_bytes(art_path)
                status = 'WOULD_REMOVE'
                if apply:
                    status = 'REMOVED' if _safe_remove_dir(art_path) else 'REMOVE_FAILED'
                if status in ('WOULD_REMOVE', 'REMOVED'):
                    categories[cat] = categories.get(cat, 0) + size
                actions.append({
                    'path': str(art_path),
                    'worktree': str(wt),
                    'category': cat,
                    'bytes': size,
                    'status': status,
                    'reason': reason,
                })

        for proj in project_dirs:
            proj_resolved = proj.resolve(strict=False)
            if is_denylisted(proj, deny):
                skipped.append({'path': str(proj), 'reason': 'denylisted'})
                continue
            if proj in opened or proj_resolved in opened_resolved:
                skipped.append({'path': str(proj), 'reason': 'live_process_open'})
                continue
            for art_path, cat in find_rebuildable_artifacts(proj, deny, separate=separate):
                art_ok, art_reason = _dir_newest_mtime_idle_ok(art_path, now_s=now_s, min_idle_hours=min_idle_hours)
                if not art_ok:
                    skipped.append({'path': str(art_path), 'reason': art_reason})
                    continue
                if _may_hold_tracked_files(art_path):
                    skipped.append({'path': str(art_path), 'reason': 'git_tracked_or_unknown'})
                    continue
                size = dir_size_bytes(art_path)
                status = 'WOULD_REMOVE'
                if apply:
                    status = 'REMOVED' if _safe_remove_dir(art_path) else 'REMOVE_FAILED'
                if status in ('WOULD_REMOVE', 'REMOVED'):
                    categories[cat] = categories.get(cat, 0) + size
                actions.append({
                    'path': str(art_path),
                    'worktree': str(proj),
                    'category': cat,
                    'bytes': size,
                    'status': status,
                    'reason': art_reason,
                })

        for eng_path, cat, reason in engine_candidates:
            if eng_path in opened or eng_path.resolve(strict=False) in opened_resolved:
                skipped.append({'path': str(eng_path), 'reason': 'live_process_open'})
                continue
            # Explicit cache subdirs are allowlisted by construction; the
            # tracked-file walk would keep uv's own git checkouts forever.
            if not reason.startswith('managed_engine_cache:') and _may_hold_tracked_files(eng_path):
                skipped.append({'path': str(eng_path), 'reason': 'git_tracked_or_unknown'})
                continue
            size = dir_size_bytes(eng_path)
            if size == 0:
                continue
            status = 'WOULD_REMOVE'
            if apply:
                status = 'REMOVED' if _safe_remove_dir(eng_path) else 'REMOVE_FAILED'
            if status in ('WOULD_REMOVE', 'REMOVED'):
                categories[cat] = categories.get(cat, 0) + size
            actions.append({
                'path': str(eng_path),
                'category': cat,
                'bytes': size,
                'status': status,
                'reason': reason,
            })

        for eng_path, cat, reason in host_engine_candidates:
            if eng_path in opened or eng_path.resolve(strict=False) in opened_resolved:
                skipped.append({'path': str(eng_path), 'reason': 'live_process_open'})
                continue
            # Superseded install trees are not checkouts; safety comes from
            # the ready.json live set, the idle grace and the open scan.
            size = dir_size_bytes(eng_path)
            if size == 0:
                continue
            status = 'WOULD_REMOVE'
            if apply:
                status = 'REMOVED' if _safe_remove_dir(eng_path) else 'REMOVE_FAILED'
            if status in ('WOULD_REMOVE', 'REMOVED'):
                categories[cat] = categories.get(cat, 0) + size
            actions.append({
                'path': str(eng_path),
                'category': cat,
                'bytes': size,
                'status': status,
                'reason': reason,
            })

        if include_docker and artifacts_allowed:
            for d_act in plan_and_clean_docker(apply=apply, min_age_hours=min_idle_hours):
                if d_act['status'] in ('WOULD_REMOVE', 'REMOVED'):
                    categories['docker_images'] += d_act['bytes']
                actions.append(d_act)

    total_bytes = sum(categories.values())
    df_after = shutil.disk_usage(mount_path)
    date_str = datetime.datetime.fromtimestamp(now_s, tz=datetime.timezone.utc).strftime('%Y-%m-%d')
    mode_str = 'apply' if apply else 'dry-run'
    cat_gb = {k: round(v / (1024 ** 3), 4) for k, v in categories.items()}
    daily_line = (
        f"DAILY_HYGIENE_SUMMARY date={date_str} mode={mode_str} "
        f"mount_free_delta_gib={(df_after.free - df_before.free) / (1024 ** 3):+.4f} "
        f"reclaimed_gb={total_bytes / (1024 ** 3):.4f} "
        f"categories={json.dumps(cat_gb, sort_keys=True)}"
    )

    ts = datetime.datetime.fromtimestamp(now_s, tz=datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    log_lines = [
        f"{ts} mode={mode_str} df_before_free_gb={df_before.free / (1024 ** 3):.2f} "
        f"df_after_free_gb={df_after.free / (1024 ** 3):.2f} actions={len(actions)} skipped={len(skipped)}",
        *[f"  {a['status']} {a['category']} {a['bytes']}B {a['path']} ({a['reason']})" for a in actions],
        *[f"  KEPT stale_worktrees {s['path']} ({s['reason']!r})" for s in skipped if s['reason'].startswith(IGNORED_DATA)],
        daily_line,
    ]
    try:
        with open(log_path, 'a', encoding='utf-8') as fh:
            fh.write('\n'.join(log_lines) + '\n')
    except OSError:
        runtime = os.environ.get('XDG_RUNTIME_DIR')
        fallback_base = Path(runtime) if runtime and os.path.isdir(runtime) else Path('/dev/shm')
        fallback_dir = fallback_base / f'hub-disk-hygiene-{os.getuid()}'
        try:
            fallback_dir.mkdir(parents=True, exist_ok=True)
            log_path = fallback_dir / 'hygiene.log'
            with open(log_path, 'a', encoding='utf-8') as fh:
                fh.write('\n'.join(log_lines) + '\n')
        except OSError:
            pass

    return {
        'mode': mode_str,
        'total_bytes': total_bytes,
        'total_gb': round(total_bytes / (1024 ** 3), 4),
        'categories_bytes': categories,
        'categories_gb': cat_gb,
        'actions': actions,
        'skipped': skipped,
        'df_before_free_bytes': df_before.free,
        'df_after_free_bytes': df_after.free,
        'mount': str(mount_path),
        'used_pct_before': round(used_pct, 2),
        'used_pct_after': round(measure_mount_used_pct(mount_path), 2),
        # False when the --min-used-pct gate kept this run from attempting artifact cleanup.
        'cleanup_attempted': artifacts_allowed,
        'daily_line': daily_line,
        'log_path': str(log_path),
    }


INEFFECTIVE_RECLAIM_BYTES = 1024 ** 3
INEFFECTIVE_REPEAT_HOURS = 12.0
# Never page below the disk_alert WARN level, even if cleanup starts earlier (80%).
INEFFECTIVE_ALERT_FLOOR_PCT = 85.0
# oncall-send saves the inbox item, then may wait 60 s on a hung pane; outlast it.
INEFFECTIVE_SEND_TIMEOUT_S = 150


def ineffective_state_dir() -> Path:
    """tmpfs first, so the dedupe state is writable when the root filesystem is full."""
    runtime = os.environ.get('XDG_RUNTIME_DIR')
    if runtime and os.path.isdir(runtime) and os.access(runtime, os.W_OK):
        return Path(runtime) / 'hub-disk-hygiene'
    shm = Path('/dev/shm')
    if shm.is_dir() and os.access(shm, os.W_OK):
        return shm / f'hub-disk-hygiene-{os.getuid()}'
    return Path.home() / '.local' / 'state' / 'hub-disk-hygiene'


def notify_ineffective_hygiene(
    result: dict[str, Any],
    *,
    threshold_pct: float | None,
    state_dir: Path | None = None,
    oncall_bin: str | None = None,
    now_s: float | None = None,
    repeat_hours: float = INEFFECTIVE_REPEAT_HOURS,
    min_reclaim_bytes: int = INEFFECTIVE_RECLAIM_BYTES,
) -> dict[str, Any] | None:
    """Tell oncall when an apply run ends above the threshold with almost nothing reclaimed.

    A run that exits 0 with ``reclaimed_gb=0`` while the mount stays full means the
    automatic cleanup is not helping and a person has to look. One line is sent per
    episode and repeated every ``repeat_hours`` (``<= 0``: once per episode); the
    episode ends when usage drops below the alert level, which is the cleanup
    threshold but never below ``INEFFECTIVE_ALERT_FLOOR_PCT``. A run the
    ``--min-used-pct`` gate skipped never alerts. This function never deletes anything.
    """
    if threshold_pct is None or result.get('mode') != 'apply':
        return None
    threshold_pct = max(float(threshold_pct), INEFFECTIVE_ALERT_FLOOR_PCT)
    now_s = time.time() if now_s is None else now_s
    state_dir = state_dir or ineffective_state_dir()
    state_file = state_dir / 'ineffective_state.json'
    used_after = float(result.get('used_pct_after', 0.0))
    if used_after < threshold_pct:
        try:
            state_file.unlink()
        except OSError:
            pass
        return None
    if result.get('cleanup_attempted') is not True:
        return None
    reclaimed = int(result.get('total_bytes', 0))
    if reclaimed >= min_reclaim_bytes:
        return None

    last_sent: float | None = None
    try:
        last_sent = float(json.loads(state_file.read_text(encoding='utf-8'))['last_sent_ts'])
    except (OSError, ValueError, KeyError, TypeError):
        last_sent = None
    if last_sent is not None and (repeat_hours <= 0 or now_s - last_sent < repeat_hours * 3600):
        return None

    actions = result.get('actions') or []
    failed = sum(1 for a in actions if a.get('status') == 'REMOVE_FAILED')
    skipped = len(result.get('skipped') or [])
    msg = (
        f"[DISK HYGIENE INEFFECTIVE] {socket.gethostname()} mount={result.get('mount', '/')} "
        f"used={used_after:.1f}% >= {threshold_pct:.0f}% after an apply run that reclaimed "
        f"{reclaimed / (1024 ** 3):.2f} GiB (< {min_reclaim_bytes / (1024 ** 3):.0f} GiB; "
        f"actions={len(actions)} remove_failed={failed} skipped={skipped}): "
        f"automatic cleanup is not freeing space, manual cleanup needed"
    )

    def save_state() -> bool:
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
            state_file.write_text(json.dumps({'last_sent_ts': now_s}), encoding='utf-8')
            return True
        except OSError:
            return False

    cmd = oncall_bin or os.environ.get('HUB_DISK_ALERT_ONCALL_BIN') or str(Path.home() / 'bin' / 'oncall-send')
    if not (os.path.isfile(cmd) and os.access(cmd, os.X_OK)):
        return {'ok': False, 'via': 'none', 'message': msg}
    try:
        proc = subprocess.run([cmd, msg], capture_output=True, timeout=INEFFECTIVE_SEND_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        # The sender saves its inbox item before the slow pane delivery, so count the
        # line as queued; otherwise a hung pane would add a new item on every run.
        return {'ok': False, 'via': 'oncall-send', 'error': 'TimeoutExpired', 'state_saved': save_state(), 'message': msg}
    except (OSError, subprocess.SubprocessError) as exc:
        return {'ok': False, 'via': 'oncall-send', 'error': type(exc).__name__, 'message': msg}
    ok = proc.returncode in (0, 2)
    return {
        'ok': ok, 'via': 'oncall-send', 'rc': proc.returncode,
        'state_saved': save_state() if ok else False, 'message': msg,
    }


def is_ignored_data_artifact(workspace: Path, path: Path) -> bool:
    # A nested repository may track a path ignored by the containing workspace.
    for parent in path.parents:
        if parent == workspace:
            break
        marker = parent / '.git'
        if marker.exists() or marker.is_symlink():
            return False
    try:
        result = subprocess.run(
            ['git', '-C', str(workspace), 'check-ignore', '-q', '--', str(path.relative_to(workspace))],
            capture_output=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


HUB_SESSION_ID = re.compile(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}')


def native_exit_confirmed(row: dict[str, Any]) -> bool:
    return (row.get('state') == 'exited' and row.get('worker_alive') is False
            and row.get('containment_empty') is True)


def data_artifacts(mount: Path, sessions: list[dict[str, Any]], now_s: float):
    """Select only TMPDIRs assigned by Hub's native launcher to a single session."""
    by_tag: dict[str, list[dict[str, Any]]] = {}
    for row in sessions:
        if isinstance(tag := row.get('tag'), str):
            by_tag.setdefault(tag, []).append(row)
    for tag, rows in sorted(by_tag.items()):
        session_id = tag.removeprefix('task-hub2-')
        if tag != f'task-hub2-{session_id}' or not HUB_SESSION_ID.fullmatch(session_id):
            continue
        if not all(native_exit_confirmed(row) for row in rows):
            continue
        for row in rows:
            labels = row.get('labels')
            raw = row.get('workspace')
            stamp = _parse_ts_seconds(row.get('updated_at_ms'))
            if (not isinstance(labels, dict) or labels.get('hub.managed') != 'true'
                    or labels.get('hub.session') != session_id or not isinstance(row.get('id'), str)
                    or not isinstance(raw, str) or not Path(raw).is_absolute()
                    or stamp is None or stamp >= now_s - 86400):
                continue
            workspace = Path(raw).resolve()
            if not workspace.is_relative_to(mount) or workspace == mount:
                continue
            path = workspace / '.local' / 'tmp' / f'hub2-{session_id}'
            if not path.is_dir() or path.resolve() != path:
                continue
            if _may_hold_tracked_files(path) or (
                _enclosing_git_roots(path) and not is_ignored_data_artifact(workspace, path)
            ):
                continue
            yield row, workspace, path


def hub_session_finished(row: dict[str, Any], workspace: Path) -> bool:
    session_id = row['labels']['hub.session']
    try:
        proc = subprocess.run(
            ['hub', 'sessions', 'show', session_id, '--json'],
            capture_output=True, timeout=15, check=True,
        )
        session = json.loads(proc.stdout)['session']
        return (session.get('id') == session_id
                and session.get('state') in ('stopped', 'completed', 'completed-awaiting-review', 'failed')
                and session.get('native_id') == row['id']
                and Path(session['workspace']).resolve() == workspace)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        return False


DATA_PROTECTED_NAMES = PROTECTED_DIR_NAMES | {
    'archive', 'backup', 'backups', 'postgres', 'pgdata', 'pg_version',
    'pg_control', 'pg_wal', 'pg_xlog', 'pg_tblspc', 'backup_label',
}
DATA_PROTECTED_SUFFIXES = (
    '.dump', '.sql', '.gz', '.tgz', '.tar', '.zip', '.xz', '.bz2', '.zst', '.7z',
    '.bak', '.backup', '.gpg',
)


def safe_artifact_tree(path: Path, device: int, mounts: set[Path], older_than: float) -> bool:
    if path.resolve() != path or path.stat().st_dev != device or path.stat().st_uid != os.getuid():
        return False
    if any(mount.is_relative_to(path) or path.is_relative_to(mount) for mount in mounts):
        return False
    # Keep trees containing links, nested repositories, credentials or data.
    pending = [path]
    while pending:
        directory = pending.pop()
        if directory.stat().st_mtime >= older_than:
            return False
        with os.scandir(directory) as entries:
            for entry in entries:
                child = Path(entry.path)
                if (child.name.lower() in DATA_PROTECTED_NAMES
                        or child.name.lower().endswith(DATA_PROTECTED_SUFFIXES)
                        or is_denylisted(child, ())):
                    return False
                info = entry.stat(follow_symlinks=False)
                if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                    return False
                if info.st_uid != os.getuid() or info.st_mtime >= older_than:
                    return False
                if entry.is_dir(follow_symlinks=False):
                    pending.append(child)
    return True


def rename_without_replace(source: Path, destination: Path) -> None:
    # Linux renameat2 with AT_FDCWD and RENAME_NOREPLACE. Both paths are absolute.
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    if rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1) != 0:
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number), str(destination))


def reclaim_data_artifact(path: Path, device: int, mounts: set[Path], older_than: float) -> bool:
    """Retire the session's published path before the final open-file check."""
    original = path.lstat()
    holding = Path(tempfile.mkdtemp(prefix='.hub-data-retired-', dir=path.parent))
    retired = holding / 'scratch'
    try:
        path.rename(retired)
        moved = retired.lstat()
        if (moved.st_dev, moved.st_ino) != (original.st_dev, original.st_ino):
            return False
        if not safe_artifact_tree(retired, device, mounts, older_than):
            return False
        # New opens by the launcher or tools using the original TMPDIR cannot
        # reach the retired inode. Existing directory and file handles now
        # resolve under the private holding path and veto deletion.
        opened, complete = scan_open_paths([retired])
        if not complete or opened:
            return False
        shutil.rmtree(retired)
        return True
    finally:
        if retired.exists() or retired.is_symlink():
            try:
                rename_without_replace(retired, path)
            except (OSError, AttributeError) as exc:
                raise OSError(f'scratch preserved at {retired}; original path could not be restored') from exc
        holding.rmdir()


STAGING_DUMP = re.compile(r'([a-zA-Z0-9_-]+)-(pg-shared|pg-relay|pg-umami)-(\d{4})(\d{2})(\d{2})T\d{4,6}[+-]\d{4}\.dump\.gz')


def mirrored_dumps(stage: Path, mirror: Path, now_s: float):
    if not stage.is_dir() or stage.resolve() != stage:
        return
    for source in sorted(stage.iterdir()):
        m = STAGING_DUMP.fullmatch(source.name)
        if not m or source.is_symlink() or not source.is_file():
            continue
        before = source.stat()
        if before.st_nlink != 1 or max(before.st_mtime, before.st_ctime) >= now_s - 9 * 86400:
            continue
        database, stack, year, month, day = m.groups()
        replica = mirror / stack / database / year / month / day / source.name
        # Compare actual bytes every run. A partial upload or filename match is insufficient.
        filecmp.clear_cache()
        if replica.resolve() == replica and replica.is_file() and filecmp.cmp(source, replica, shallow=False):
            yield source, before


def dump_signature(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink)


def native_session_inventory() -> list[dict[str, Any]]:
    proc = subprocess.run(['a', 'list', '--all', '--json'], capture_output=True, timeout=30, check=True)
    rows = json.loads(proc.stdout)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError('invalid native session inventory')
    return rows


def retain_staged_dump(source: Path, before: os.stat_result, archive: Path) -> tuple[Path, tuple[int, ...]]:
    """Commit a verified rescue copy outside the rotating Storage Box mirror."""
    if source.is_symlink() or dump_signature(source.stat()) != dump_signature(before):
        raise OSError('staging dump changed before archiving')
    if archive.resolve() != archive:
        raise OSError('staging archive resolved outside its configured path')
    archive.parent.mkdir(mode=0o700, exist_ok=True)
    archive.mkdir(mode=0o700, exist_ok=True)
    folder = Path(tempfile.mkdtemp(dir=archive))
    partial = folder / 'partial'
    retained = folder / source.name
    try:
        with partial.open('xb') as output, source.open('rb') as current:
            shutil.copyfileobj(current, output, length=1024 * 1024)
            output.flush()
            os.fsync(output.fileno())
        partial.rename(retained)
    finally:
        partial.unlink(missing_ok=True)
    identity = dump_signature(retained.stat())
    filecmp.clear_cache()
    if (not filecmp.cmp(source, retained, shallow=False)
            or source.is_symlink() or dump_signature(source.stat()) != dump_signature(before)
            or retained.is_symlink() or dump_signature(retained.stat()) != identity):
        raise OSError('retained staging archive failed verification')
    return retained, identity


DATA_HYGIENE_MIN_USED_PCT = 80.0
DATA_HYGIENE_MAX_FREE_PCT = 20.0
DATA_WORKTREE_PREFIXES = (
    'agent-hub-', 'dtc-', 'pocketshell-', 'aplexer-', 'hireable-', 't0434-', 'tmp-review-',
)
DATA_EXCLUDED_TOP_DIRS = DATA_PROTECTED_NAMES | {
    'agents', 'alexey-offload', 'auroc-eval-models', 'cache', 'cargo-targets',
    'containerd', 'docker', 'home', 'lost+found', 'relay-restore', 'shared-gradle',
    'staging', 'tmp', 'zoom-recordings', '.local', '.pnpm-store', '.pytest_cache',
    '.trash-1000',
}
CARGO_TARGET_PROFILE_DIRS = ('debug', 'release', 'doc')


class _TrackedRepoCache:
    """Per-run cache of git-tracked paths per enclosing repository (fail-closed)."""

    def __init__(self) -> None:
        self._cache: dict[Path, frozenset[str] | None] = {}

    def _tracked_rel_set(self, root: Path) -> frozenset[str] | None:
        if root in self._cache:
            return self._cache[root]
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        env['GIT_LITERAL_PATHSPECS'] = '1'
        env['GIT_CEILING_DIRECTORIES'] = str(root.parent)
        try:
            tracked = subprocess.run(
                ['git', '-C', str(root), 'ls-files', '-z'],
                capture_output=True, timeout=15, check=True, env=env,
            )
            index = subprocess.run(
                ['git', '-C', str(root), 'rev-parse', '--git-path', 'index'],
                capture_output=True, timeout=10, check=True, env=env,
            )
        except (OSError, subprocess.SubprocessError):
            self._cache[root] = None
            return None
        if not (root / os.fsdecode(index.stdout.rstrip(b'\n'))).is_file():
            self._cache[root] = None
            return None
        rels: set[str] = set()
        for raw in tracked.stdout.split(b'\0'):
            if not raw:
                continue
            rel = os.fsdecode(raw)
            cur = Path(rel)
            while cur.parts:
                rels.add(cur.as_posix())
                cur = cur.parent
        result = frozenset(rels)
        self._cache[root] = result
        return result

    def may_hold_tracked_files(self, path: Path) -> bool:
        resolved = path.resolve(strict=False)
        for root in _enclosing_git_roots(resolved):
            tracked_set = self._tracked_rel_set(root)
            if tracked_set is None:
                return True
            try:
                rel = resolved.relative_to(root).as_posix()
            except ValueError:
                return True
            if rel in tracked_set:
                return True
        unreadable: list[OSError] = []
        for parent, dirs, files in os.walk(resolved, onerror=unreadable.append):
            if '.git' in dirs:
                return True
            if '.git' in files:
                try:
                    empty = os.lstat(os.path.join(parent, '.git')).st_size == 0
                except OSError:
                    return True
                if not (empty and os.path.basename(parent).startswith('sdists-v')):
                    return True
        return bool(unreadable)


def _valid_data_dir(
    path: Path, device: int, submounts: set[Path], denylist: Iterable[Path],
) -> bool:
    try:
        if path.is_symlink() or not path.is_dir() or path.resolve() != path or os.path.ismount(path):
            return False
        st = path.lstat()
        if st.st_dev != device or st.st_uid != os.getuid():
            return False
    except OSError:
        return False
    if any(m.is_relative_to(path) or path.is_relative_to(m) for m in submounts):
        return False
    return not is_denylisted(path, denylist)


def discover_data_worktree_roots(
    mount: Path,
    device: int,
    submounts: set[Path],
    denylist: Iterable[Path],
) -> list[Path]:
    """Discover offloaded worktree/checkout roots on /data, excluding archives, backups, caches, and /data/tmp."""
    candidates: list[Path] = []
    try:
        for entry in sorted(mount.iterdir()):
            name_low = entry.name.lower()
            if name_low in DATA_EXCLUDED_TOP_DIRS:
                continue
            if name_low.endswith(('-venv', '-mypy-cache', '-pytest-cache', '-ruff-cache')):
                continue
            if entry.name.startswith(DATA_WORKTREE_PREFIXES):
                candidates.append(entry)
    except OSError:
        pass

    patterns = (
        str(mount / 'agents' / '*' / 'worktrees' / '*'),
        str(mount / 'agents' / '*' / 'claude-worktrees' / '*'),
        str(mount / 'agents' / '*' / 'checkouts' / '*'),
        str(mount / 'agents' / '*' / '.local' / 'hub-worktrees' / '*'),
        str(mount / '*' / '.local' / 'hub-worktrees' / '*'),
        str(mount / 'home' / '*' / '*-wt' / '*'),
        str(mount / 'home' / 'agent-hub-*'),
    )
    for pat in patterns:
        for raw in sorted(glob.glob(pat)):
            candidates.append(Path(raw))

    found: dict[Path, Path] = {}
    for cand in candidates:
        if _valid_data_dir(cand, device, submounts, denylist):
            found[cand.resolve()] = cand.resolve()
    return sorted(found.values())


def discover_data_cargo_target_subdirs(
    mount: Path,
    device: int,
    submounts: set[Path],
    denylist: Iterable[Path],
) -> list[Path]:
    """Return rebuildable profile dirs inside /data/cargo-targets/<proj> with CACHEDIR.TAG.

    Preserves <proj> and CACHEDIR.TAG so symlinks like ~/git/<repo>/target -> /data/cargo-targets/<repo>
    stay valid.
    """
    cargo_root = mount / 'cargo-targets'
    if not _valid_data_dir(cargo_root, device, submounts, denylist):
        return []
    results: list[Path] = []
    try:
        projects = sorted(cargo_root.iterdir())
    except OSError:
        return []
    for proj in projects:
        if not _valid_data_dir(proj, device, submounts, denylist):
            continue
        tag = proj / 'CACHEDIR.TAG'
        try:
            if tag.is_symlink() or not tag.is_file():
                continue
        except OSError:
            continue
        for sub_name in CARGO_TARGET_PROFILE_DIRS:
            sub = proj / sub_name
            if _valid_data_dir(sub, device, submounts, denylist):
                results.append(sub.resolve())
    return results


def _active_or_recent_session_workspaces(
    native_rows: list[dict[str, Any]],
    hub_sessions: list[dict[str, Any]] | None,
    *,
    now_s: float,
    min_idle_hours: float,
) -> set[Path]:
    protected: set[Path] = set()
    cutoff = now_s - min_idle_hours * 3600.0

    def _add(raw: Any) -> None:
        if isinstance(raw, str) and raw.strip():
            p = Path(raw.strip())
            if p.is_absolute():
                protected.add(p)
                protected.add(p.resolve(strict=False))

    for row in native_rows:
        stamp = _parse_ts_seconds(row.get('updated_at_ms')) or _parse_ts_seconds(row.get('last_activity_ms'))
        if not native_exit_confirmed(row) or stamp is None or stamp >= cutoff:
            _add(row.get('workspace'))
            _add(row.get('cwd'))

    for s in hub_sessions or ():
        state = _session_state(s)
        ts = _parse_ts_seconds(s.get('updated_at')) or _parse_ts_seconds(s.get('last_activity_at')) or _parse_ts_seconds(s.get('created_at'))
        if state in ACTIVE_SESSION_STATES or state not in FINISHED_SESSION_STATES or ts is None or ts >= cutoff:
            for key in ('workspace', 'cwd', 'requested_workspace'):
                _add(s.get(key))
    return protected


def _overlaps_any(path: Path, roots: Iterable[Path]) -> bool:
    for r in roots:
        if path == r or _is_under(path, r) or _is_under(r, path):
            return True
    return False


def safe_data_rebuildable_dir(
    path: Path,
    category: str,
    device: int,
    mounts: set[Path],
    older_than: float,
) -> bool:
    """Validate an untracked rebuildable artifact tree on /data before deletion.

    Package-manager / interpreter directories (venv, node_modules, python_cache) allow
    bundled package certificates/wheels/symlinks while enforcing device, UID, submount,
    and age checks. Build outputs (build_dist, rust_target) additionally veto any file or
    directory matching protected data/archive/media/database/credential patterns.
    """
    try:
        if path.is_symlink() or path.resolve() != path or os.path.ismount(path):
            return False
        st = path.lstat()
        if st.st_dev != device or st.st_uid != os.getuid() or st.st_mtime >= older_than:
            return False
    except OSError:
        return False
    if any(m.is_relative_to(path) or path.is_relative_to(m) for m in mounts):
        return False

    if category in ('venv', 'node_modules', 'python_cache'):
        latest = _dir_newest_mtime(path)
        return latest < older_than

    uid = os.getuid()
    pending = [path]
    while pending:
        cur = pending.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    name_low = entry.name.lower()
                    child = Path(entry.path)
                    if (
                        name_low in DATA_PROTECTED_NAMES
                        or name_low.endswith(DATA_PROTECTED_SUFFIXES + IGNORED_DATA_SUFFIXES)
                        or is_denylisted(child, ())
                    ):
                        return False
                    info = entry.stat(follow_symlinks=False)
                    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                        return False
                    if info.st_uid != uid or info.st_dev != device:
                        return False
                    if not stat.S_ISLNK(info.st_mode) and info.st_mtime >= older_than:
                        return False
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(child)
        except OSError:
            return False
    return True


def reclaim_data_rebuildable_dir(
    path: Path,
    category: str,
    device: int,
    mounts: set[Path],
    older_than: float,
) -> bool:
    """Atomically retire a /data rebuildable directory before final open-handle verification."""
    try:
        original = path.lstat()
        holding = Path(tempfile.mkdtemp(prefix='.hub-data-retired-', dir=path.parent))
    except OSError:
        return False
    retired = holding / 'artifact'
    try:
        try:
            path.rename(retired)
            moved = retired.lstat()
        except OSError:
            return False
        if (moved.st_dev, moved.st_ino) != (original.st_dev, original.st_ino):
            return False
        if not safe_data_rebuildable_dir(retired, category, device, mounts, older_than):
            return False
        opened, complete = scan_open_paths([retired])
        if not complete or opened:
            return False
        return _safe_remove_dir(retired)
    finally:
        if retired.exists() or retired.is_symlink():
            try:
                rename_without_replace(retired, path)
            except (OSError, AttributeError) as exc:
                raise OSError(f'artifact preserved at {retired}; original path could not be restored') from exc
        try:
            holding.rmdir()
        except OSError:
            pass


def run_data_hygiene(
    *,
    apply: bool,
    mount: Path = Path('/data'),
    home: Path | None = None,
    storagebox: Path | None = None,
    now_s: float | None = None,
    min_idle_hours: float = 24.0,
) -> int:
    if mount == Path('/data') and not mount.is_mount():
        raise OSError('/data is not mounted')
    if (
        measure_mount_used_pct(mount) < DATA_HYGIENE_MIN_USED_PCT
        and measure_mount_free_pct(mount) >= DATA_HYGIENE_MAX_FREE_PCT
    ):
        print('/data usage is below 80% (>= 20% free)')
        return 0
    mount = mount.resolve()
    home = home or Path.home()
    now_s = time.time() if now_s is None else now_s
    older_than = now_s - min_idle_hours * 3600.0
    stage = mount / 'staging' / 'storagebox-sync-dumps'
    storagebox = storagebox if storagebox is not None else (home / 'storagebox')
    mountinfo = Path('/proc/self/mountinfo').read_text(encoding='utf-8') if Path('/proc/self/mountinfo').is_file() else ''
    mounts = {
        Path(re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), line.split()[4]))
        for line in mountinfo.splitlines()
        if len(line.split()) >= 5
    }
    data_submounts = {child for child in mounts if child != mount and child.is_relative_to(mount)}
    device = mount.stat().st_dev
    deny = default_denylist(home)

    native_rows: list[dict[str, Any]] | None = None
    try:
        native_rows = native_session_inventory()
        candidates = list(data_artifacts(mount, native_rows, now_s))
        failures = False
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        candidates = []
        failures = True
        print(f'Native session inventory unavailable: {type(exc).__name__}', file=sys.stderr)

    worktree_roots: list[Path] = []
    cargo_subdirs: list[Path] = []
    if native_rows is not None:
        hub_sessions = load_hub_sessions()
        active_workspaces = _active_or_recent_session_workspaces(
            native_rows, hub_sessions, now_s=now_s, min_idle_hours=min_idle_hours,
        )
        worktree_roots = [
            wt for wt in discover_data_worktree_roots(mount, device, data_submounts, deny)
            if not _overlaps_any(wt, active_workspaces)
        ]
        cargo_subdirs = [
            sub for sub in discover_data_cargo_target_subdirs(mount, device, data_submounts, deny)
            if not _overlaps_any(sub, active_workspaces)
        ]

    opened, complete = scan_open_paths([
        *(path for _, _, path in candidates),
        *worktree_roots,
        *cargo_subdirs,
        stage,
    ])
    if not complete:
        raise OSError('open path scan incomplete')
    opened_resolved = {o.resolve(strict=False) for o in opened}

    reclaimed_by_cat: dict[str, int] = {}
    for row, workspace, path in candidates:
        if path in opened or path.resolve(strict=False) in opened_resolved:
            continue
        try:
            if not safe_artifact_tree(path, device, data_submounts, now_s - 86400):
                continue
        except (OSError, RuntimeError):
            continue
        if not hub_session_finished(row, workspace):
            continue
        size = dir_size_bytes(path)
        if apply and not reclaim_data_artifact(path, device, data_submounts, now_s - 86400):
            continue
        reclaimed_by_cat['session_tmp'] = reclaimed_by_cat.get('session_tmp', 0) + size
        print(f'{"REMOVED" if apply else "WOULD_REMOVE"} session_tmp {path}', flush=True)

    if native_rows is not None:
        repo_cache = _TrackedRepoCache()
        separate_roots = set(worktree_roots)
        planned_artifacts: list[tuple[Path, str]] = []
        for wt in worktree_roots:
            if wt in opened or wt in opened_resolved:
                continue
            wt_idle, _ = _dir_newest_mtime_idle_ok(wt, now_s=now_s, min_idle_hours=min_idle_hours)
            if not wt_idle:
                continue
            for art_path, cat in find_rebuildable_artifacts(wt, deny, separate=separate_roots - {wt}):
                planned_artifacts.append((art_path, cat))
        for sub in cargo_subdirs:
            if sub not in opened and sub not in opened_resolved:
                planned_artifacts.append((sub, 'rust_target'))

        if planned_artifacts:
            art_opened, art_complete = scan_open_paths([p for p, _ in planned_artifacts])
            if not art_complete:
                raise OSError('open path scan incomplete')
            art_opened_resolved = {o.resolve(strict=False) for o in art_opened}
        else:
            art_opened_resolved = set()

        seen_artifacts: set[Path] = set()
        for art_path, cat in planned_artifacts:
            resolved_art = art_path.resolve(strict=False)
            if resolved_art in seen_artifacts or resolved_art in art_opened_resolved or resolved_art in opened_resolved:
                continue
            seen_artifacts.add(resolved_art)
            if not safe_data_rebuildable_dir(resolved_art, cat, device, data_submounts, older_than):
                continue
            if repo_cache.may_hold_tracked_files(resolved_art):
                continue
            size = dir_size_bytes(resolved_art)
            if apply and not reclaim_data_rebuildable_dir(resolved_art, cat, device, data_submounts, older_than):
                continue
            reclaimed_by_cat[cat] = reclaimed_by_cat.get(cat, 0) + size
            print(f'{"REMOVED" if apply else "WOULD_REMOVE"} {cat} {resolved_art}', flush=True)

    if (stage not in opened and storagebox.is_mount()
            and not any(stage.is_relative_to(child) or child.is_relative_to(stage) for child in data_submounts)):
        mirror = storagebox / 'backups' / 's3' / 'coolify' / 'postgres'
        for source, before in mirrored_dumps(stage, mirror, now_s):
            if source.is_symlink() or dump_signature(source.stat()) != dump_signature(before):
                continue
            if apply:
                archive = storagebox / 'archive' / 'agent-hub-data-staging'
                retained, identity = retain_staged_dump(source, before, archive)
                if (not storagebox.is_mount() or retained.is_symlink()
                        or dump_signature(retained.stat()) != identity
                        or source.is_symlink() or dump_signature(source.stat()) != dump_signature(before)):
                    raise OSError('staging source or verified archive changed before unlink')
                source.unlink()
                reclaimed_by_cat['staging_dump'] = reclaimed_by_cat.get('staging_dump', 0) + before.st_size
                print(f'ARCHIVED staging_dump {source} -> {retained}', flush=True)
            else:
                reclaimed_by_cat['staging_dump'] = reclaimed_by_cat.get('staging_dump', 0) + before.st_size
                print(f'WOULD_ARCHIVE staging_dump {source}', flush=True)
    elif not storagebox.is_mount():
        print('Storage Box is not mounted; retaining staging dumps', file=sys.stderr)
        failures = True
    total_reclaimed_gib = sum(reclaimed_by_cat.values()) / (1024 ** 3)
    cat_gib = {k: round(v / (1024 ** 3), 4) for k, v in sorted(reclaimed_by_cat.items())}
    print(
        f'/data hygiene summary: mode={"apply" if apply else "dry-run"} '
        f'reclaimed_gib={total_reclaimed_gib:.2f} categories={json.dumps(cat_gib, sort_keys=True)}',
        flush=True,
    )
    print(f'/data available after hygiene: {shutil.disk_usage(mount).free / 1024**3:.2f} GiB')
    return int(failures)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Hub host disk hygiene (dry-run by default)')
    parser.add_argument('--apply', action='store_true', help='Actually delete allowlisted artifacts')
    parser.add_argument('--dry-run', action='store_true', help='Report only (default)')
    parser.add_argument('--sessions-json', type=Path, default=None, help='Path to hub sessions JSON snapshot')
    parser.add_argument('--min-idle-hours', type=float, default=24.0)
    parser.add_argument('--min-used-pct', type=float, default=None, help='Only run cleanup when root usage >= pct')
    parser.add_argument('--no-docker', action='store_true', help='Skip docker image/build-cache pruning')
    parser.add_argument('--hetzner-data', action='store_true', help='Use the /data finished-session and mirrored-dump policy')
    parser.add_argument('--json', action='store_true', help='Print JSON result')
    args = parser.parse_args(argv)
    if args.hetzner_data:
        return run_data_hygiene(apply=bool(args.apply and not args.dry_run))
    result = run_hygiene(
        apply=bool(args.apply and not args.dry_run),
        sessions_json=args.sessions_json,
        min_idle_hours=args.min_idle_hours,
        min_used_pct=args.min_used_pct,
        include_docker=not args.no_docker,
    )
    # Alert only; a failed or skipped send must never fail the cleanup unit.
    try:
        result['ineffective_alert'] = notify_ineffective_hygiene(result, threshold_pct=args.min_used_pct)
    except Exception as exc:  # noqa: BLE001 - the alert is best effort, cleanup results still print
        result['ineffective_alert'] = {'ok': False, 'via': 'error', 'error': type(exc).__name__}
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"mode={result['mode']} total_gb={result['total_gb']} log={result['log_path']}")
        for a in result['actions']:
            print(f"  {a['status']:12s} {a['category']:15s} {a['bytes']:12d}B  {a['path']}")
        print(result['daily_line'])
        if result['ineffective_alert'] is not None:
            alert = result['ineffective_alert']
            print(f"INEFFECTIVE_HYGIENE_ALERT ok={alert['ok']} via={alert['via']}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
