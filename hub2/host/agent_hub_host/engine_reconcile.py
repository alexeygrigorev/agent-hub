"""Reconcile local engine binaries through the installed release companion."""
from functools import lru_cache
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import threading


LOG = logging.getLogger(__name__)
BUILTIN_BINARIES = ('codex', 'claude', 'opencode', 'agy', 'copilot', 'zcodex')
INTERVAL_SECONDS = 300


def engine_root():
    return Path.home() / '.config' / 'agent-hub' / 'host-engines'


def companion_archive():
    if os.name == 'nt':
        base = os.environ.get('LOCALAPPDATA')
        return Path(base) / 'agent-hub2' / 'cli' / 'hub.pyz' if base else None
    return Path.home() / '.local' / 'share' / 'agent-hub2' / 'current' / 'hub.pyz'


@lru_cache(maxsize=32)
def digest_file(path, file_identity):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def published_engines():
    try:
        root = engine_root()
        if root.is_symlink():
            return {}
        root = root.resolve()
        with (root / 'ready.json').open(encoding='utf-8') as stream:
            data = json.loads(stream.read(16384))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    ready = {}
    for engine, value in data.items():
        executable = engine in BUILTIN_BINARIES
        if executable and isinstance(value, dict):
            expected = value.get('sha256')
            value = value.get('path')
        elif engine in ('node', 'zcode_runtime'):
            expected = None
        else:
            continue
        if not isinstance(value, str):
            continue
        path = Path(value)
        try:
            if not (path.is_absolute() and path.resolve(strict=True).is_relative_to(root) and path.is_file()):
                continue
            if executable:
                status = path.stat()
                identity = (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns)
                if (not isinstance(expected, str) or len(expected) != 64
                        or (os.name != 'nt' and not os.access(path, os.X_OK))
                        or digest_file(path, identity) != expected):
                    continue
            ready[engine] = str(path)
        except (OSError, RuntimeError):
            continue
    return ready


def engine_present(launcher, binary, provider, env):
    executable = launcher.engine_binary(provider)
    if not executable or binary != 'opencode':
        return bool(executable)
    try:
        result = subprocess.run([executable, '--version'], env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=10, check=False)
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return False
    # OpenCode 1.x on Windows predates the standalone Hub task adapter.
    return result.returncode == 0 and bool(re.fullmatch(r'(?:opencode\s+)?v?2\.\d+\.\d+', result.stdout.strip()))


def start(launcher, release):
    archive = companion_archive()
    if not release or not archive or not archive.is_file():
        return None

    def reconcile():
        # Absolute archive path, exact build identity, fixed helper, and
        # credential-free environment. No server-provided install commands.
        install = (
            "import sys; sys.path.insert(0,sys.argv[1]); "
            "from agent_hub_host._build_info import BUILD_COMMIT; "
            "from agent_hub_host.bootstrap import reconcile_host_engines; "
            "sys.exit(2) if BUILD_COMMIT != sys.argv[2] else "
            "reconcile_host_engines(sys.argv[3], sys.argv[4:])"
        )
        env = {key: value for key, value in os.environ.items() if key.upper() in {
            'PATH', 'PATHEXT', 'HOME', 'USERPROFILE', 'LOCALAPPDATA', 'APPDATA',
            'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'TEMP', 'TMP', 'TMPDIR', 'LANG',
        }}
        providers = {'codex': 'codex', 'claude': 'claude', 'opencode': 'pgx',
                     'agy': 'antigravity', 'copilot': 'copilot', 'zcodex': 'zai'}
        wake = threading.Event()
        while True:
            missing = [binary for binary, provider in providers.items() if not engine_present(launcher, binary, provider, env)]
            if missing:
                try:
                    result = subprocess.run(
                        [sys.executable, '-I', '-S', '-c', install, str(archive), release, str(engine_root()), *missing],
                        env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=900, check=False,
                    )
                    if result.returncode:
                        LOG.warning('Host engine reconciliation did not complete (exit=%s, missing=%s)',
                                    result.returncode, ','.join(missing))
                    else:
                        remaining = [name for name in missing if not engine_present(launcher, name, providers[name], env)]
                        if remaining:
                            LOG.warning('Host engine prerequisites or installation unavailable: %s', ','.join(remaining))
                except (OSError, subprocess.SubprocessError) as error:
                    LOG.warning('Host engine reconciliation failed: %s', type(error).__name__)
            wake.wait(INTERVAL_SECONDS)

    worker = threading.Thread(target=reconcile, name='hub-engine-reconcile', daemon=True)
    worker.start()
    return worker
