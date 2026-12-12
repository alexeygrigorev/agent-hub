"""Host lifecycle helpers: loud serve logging, release identity and Windows self-update.

Intake 41ef7048: a Windows Hub2 host refused every launch with a bare reason and
left serve.log empty, because `hub host serve` only logged to an unredirected stderr.
The daemon now owns its log file. On Windows `hub host self-update` installs the
verified published release through the release's own host-install.ps1, which
stops and restarts the AgentHub2Host scheduled task.
"""
import hashlib
import json
import logging
import logging.handlers
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen

LOG_FORMAT = '%(asctime)s %(levelname)s %(name)s %(message)s'
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 3
MAX_MANIFEST = 128 * 1024
MAX_INSTALLER = 512 * 1024
INSTALLER = 'host-install.ps1'
CREATE_BREAKAWAY_FROM_JOB = getattr(subprocess, 'CREATE_BREAKAWAY_FROM_JOB', 0x01000000)
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
DETACHED_PROCESS = getattr(subprocess, 'DETACHED_PROCESS', 0x00000008)
CREDENTIAL_MODES = ('local', 'central')


def state_root():
    """Private per-user Hub2 host directory (%LOCALAPPDATA%\\agent-hub2 on Windows)."""
    base = os.environ.get('LOCALAPPDATA') if os.name == 'nt' else None
    return Path(base or Path.home() / '.local/share') / 'agent-hub2'


def default_log_file():
    # Linux user units already journal stderr; Windows has no service journal.
    return state_root() / 'serve.log' if os.name == 'nt' else None


def configure_logging(log_file=None, stream=None):
    """Log INFO+ to stderr and, when given, a rotating private file. Returns the file path or None."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    formatter = logging.Formatter(LOG_FORMAT)
    if not any(getattr(handler, '_hub2_stderr', False) for handler in root.handlers):
        target = stream or sys.stderr
        # A redirected Windows stderr is cp1252: logging a Cyrillic session name
        # raised UnicodeEncodeError inside every such record (intake 4b6f6d3f).
        if stream is None and hasattr(target, 'reconfigure'):
            try:
                target.reconfigure(errors='backslashreplace')
            except (ValueError, OSError):
                pass
        handler = logging.StreamHandler(target)
        handler._hub2_stderr = True
        handler.setFormatter(formatter)
        root.addHandler(handler)
    if log_file is None:
        return None
    path = Path(log_file)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS,
                                                       encoding='utf-8', delay=False)
    except OSError as error:
        # The daemon still serves and reports through stderr; say so loudly.
        logging.getLogger(__name__).error('Hub2 serve log unavailable path=%s error=%s', path, type(error).__name__)
        return None
    handler.setFormatter(formatter)
    root.addHandler(handler)
    return path


def host_release():
    """(host_version, protocol_version) of this installed build, or (None, None) when unreleased."""
    try:
        from ._release import HOST_VERSION, PROTOCOL_VERSION
    except (ImportError, SyntaxError):
        return None, None
    if not isinstance(HOST_VERSION, str) or not re.fullmatch(r'[0-9a-f]{40}', HOST_VERSION):
        return None, None
    return HOST_VERSION, PROTOCOL_VERSION


def credential_mode(config):
    launcher = config.get('launcher') or {}
    return 'central' if launcher.get('private_provider_homes', False) else 'local'


def set_credential_mode(config, mode):
    """Return a copy of an enrolled config using host-owned (local) or Hub-delivered (central) logins."""
    if mode not in CREDENTIAL_MODES:
        raise ValueError('invalid_credential_mode')
    if not config.get('machine_id'):
        raise ValueError('host_enrollment_required')
    launcher = dict(config.get('launcher') or {})
    if mode == 'central':
        launcher['private_provider_homes'] = True
    else:
        launcher.pop('private_provider_homes', None)
    updated = dict(config)
    if launcher:
        updated['launcher'] = launcher
    else:
        updated.pop('launcher', None)
    return updated


def _fetch(url, limit, opener=urlopen):
    if urlsplit(url).scheme != 'https':
        raise ValueError('release URL requires HTTPS')
    with opener(url, timeout=30) as response:
        if urlsplit(response.url).scheme != 'https':
            raise ValueError('release redirect requires HTTPS')
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError('release artifact exceeds size limit')
    return data


def verified_installer(base_url, opener=urlopen):
    """Download host-install.ps1 and verify it against the published host-release.json."""
    base = base_url.rstrip('/') + '/cli/'
    manifest = json.loads(_fetch(base + 'host-release.json', MAX_MANIFEST, opener))
    version = manifest.get('host_version') if isinstance(manifest, dict) else None
    record = (manifest.get('artifacts') or {}).get(INSTALLER) if isinstance(manifest, dict) else None
    if not isinstance(version, str) or not re.fullmatch(r'[0-9a-f]{40}', version):
        raise ValueError('invalid host version')
    if (not isinstance(record, dict) or not isinstance(record.get('sha256'), str)
            or not re.fullmatch(r'[0-9a-f]{64}', record['sha256'])
            or type(record.get('size')) is not int or not 0 < record['size'] <= MAX_INSTALLER):
        raise ValueError('published release has no Windows host installer')
    data = _fetch(base + INSTALLER, MAX_INSTALLER, opener)
    if len(data) != record['size'] or hashlib.sha256(data).hexdigest() != record['sha256']:
        raise ValueError('Windows host installer checksum mismatch')
    return version, data


def windows_self_update(base_url, force=False, opener=urlopen, spawn=subprocess.Popen, out=sys.stdout):
    """Start the verified installer detached; it restarts AgentHub2Host, so it must outlive this process."""
    version, data = verified_installer(base_url, opener)
    current, _ = host_release()
    if current == version and not force:
        print(json.dumps({'updated': False, 'host_version': version, 'reason': 'already_current'}), file=out)
        return 0
    directory = state_root() / 'tmp'
    directory.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='host-install-', suffix='.ps1', dir=directory)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(data)
    env = {**os.environ, 'HUB_BASE_URL': base_url.rstrip('/'), 'HUB2_INSTALL_MODE': 'update',
           'HUB2_EXPECTED_HOST_VERSION': version}
    # Intake 36d3b5ec: powershell.exe started with DETACHED_PROCESS (no console
    # at all) exits 0 without running -File, so the installer never logged a
    # line. CREATE_NO_WINDOW gives it a hidden console and the script runs.
    flags = CREATE_NO_WINDOW | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    argv = ['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', temporary]
    options = dict(env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    # Intake 4b6f6d3f AC7: the daily AgentHub2HostUpdate task runs this process
    # inside Task Scheduler's job object, which terminates the whole tree when
    # the action exits. The detached installer died before its first log line,
    # so DESKTOP-FP4OP26 never updated itself. Break away from that job; if the
    # job forbids breakaway, keep the previous (interactive-safe) behaviour.
    try:
        spawn(argv, creationflags=flags | CREATE_BREAKAWAY_FROM_JOB, **options)
    except OSError:
        spawn(argv, creationflags=flags, **options)
    print(json.dumps({'updated': 'started', 'from': current, 'host_version': version,
                      'log': str(state_root() / 'install.log')}), file=out)
    return 0
