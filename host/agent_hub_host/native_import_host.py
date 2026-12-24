"""Read-only enrolled host binding for native credential import."""
import json
import os
from pathlib import Path
import re
import urllib.parse
import urllib.request

from . import api, config, private_fs

_ENROLLMENT_ERROR = 'Native import requires HTTPS and an enrolled host on the same Hub'


def _https_origin(base):
    config.canonical_origin(base)
    parsed = urllib.parse.urlsplit(base)
    if parsed.scheme != 'https' or parsed.path not in ('', '/') or parsed.query or parsed.fragment:
        raise ValueError(_ENROLLMENT_ERROR)


_REPIN_GENERATION = re.compile(r'/api/engines/hub-claude/generation\?generation=[1-9][0-9]{0,15}'
                               r'&revision=[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}\Z')


def _bind(operator_base, *, execution=False, repin=False):
    """Pin host identity and transport separately from the operator profile.

    HUB2_CONFIG is a per-worker selector, never host enrollment authority.
    An existing current enrollment must pass validation; it never falls back
    to a different identity after a failed check.
    """
    try:
        _https_origin(operator_base)
        current = Path.home() / '.config/agent-hub/v2.json'
        explicit = bool(os.environ.get('HUB_CONFIG_FILE'))
        # Check ancestor links too: a dangling linked directory must never
        # turn a failed current enrollment into legacy fallback authority.
        current_selected = False
        if not explicit:
            if config._has_symlink(current):
                current_selected = True
            else:
                try:
                    current.lstat()
                except FileNotFoundError:
                    pass  # Only proven absence permits the legacy profile.
                else:
                    current_selected = True
        execution = execution or repin
        if execution and (not current_selected or explicit):
            raise ValueError(_ENROLLMENT_ERROR)
        path = current if current_selected else config.get_host_config_path()
        if execution:
            # Trusted provider execution reads only current v2 enrollment. The
            # ordinary profile loader must continue refusing native workers.
            config._forbid_real_user_profile(current)
            try:
                host = config._validate_data(json.loads(private_fs.read_bytes(current, 1024 * 1024)))
            except Exception:
                # Match the ordinary loader's parse failures without fallback.
                raise ValueError(_ENROLLMENT_ERROR) from None
        else:
            host = config._load_from(path)  # bounded, owned, private, no-follow
        is_v2 = current_selected or 'server' in host or 'token' in host
        base = host.get('server' if is_v2 else 'base_url')
        token = host.get('token' if is_v2 else 'access_token')
        machine = host.get('machine_id')
        _https_origin(base)
        if (host.get('client_kind') not in (None, 'host', 'machine')
                or any(key in host for key in ('worker', 'worker_launch_id'))
                or config._is_default_human_config_path(path)
                or not config.is_valid_machine_id(machine)
                or not isinstance(token, str) or not token
                or any(not 33 <= ord(c) <= 126 for c in token)
                or not config.same_origin(operator_base, base)):
            raise ValueError(_ENROLLMENT_ERROR)
    except (OSError, ValueError, TypeError):
        raise ValueError(_ENROLLMENT_ERROR) from None
    base = base.rstrip('/')

    def request(method, path, payload=None):
        if repin:
            # Release re-pin: one fenced metadata observation and the strict
            # generation ACK. No credential, admission, sync or refresh route.
            if not ((method == 'GET' and _REPIN_GENERATION.fullmatch(path))
                    or (method, path) == ('POST', '/api/engines/sync-report')):
                raise ValueError('Native import host engine API path required')
        allowed = ((('GET', '/api/engines/hub-claude/credential'),
                    ('POST', '/api/engines/hub-claude/credential'),
                    ('POST', '/api/engines/admission'),
                    ('POST', '/api/engines/sync-report')) if execution else (
                    ('GET', '/api/engines/sync'), ('POST', '/api/engines/hub-claude'),
                    ('POST', '/api/engines/sync-report')))
        if not repin and (method, path) not in allowed:
            raise ValueError('Native import host engine API path required')
        if execution and method == 'POST':
            if path.endswith('/admission') and payload != {'label': 'hub-claude', 'native': True}:
                raise ValueError('Managed execution binding required')
            if path.endswith('/sync-report') and (not isinstance(payload, dict)
                    or payload.get('state') != 'synced' or set(payload) != {'state', 'items'}
                    or not isinstance(payload.get('items'), list) or len(payload['items']) != 1
                    or not isinstance(payload['items'][0], dict)
                    or set(payload['items'][0]) != {'label', 'revision', 'state', 'credential_generation'}
                    or type(payload['items'][0].get('credential_generation')) is not int
                    or payload['items'][0].get('label') != 'hub-claude'
                    or payload['items'][0].get('state') != 'installed'):
                raise ValueError('Managed execution binding required')
        req = urllib.request.Request(base + path, method=method,
            data=None if payload is None else json.dumps(payload).encode(),
            headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
        # Two observations and two ACKs share the 120s re-pin helper budget.
        if repin:
            return api.safe_http_json(req, timeout=28.0)
        return api.safe_http_json(req)

    return machine, request


def bind(operator_base):
    """Existing native import authority, unchanged endpoint scope."""
    return _bind(operator_base)


def bind_managed_claude(operator_base):
    """Current enrolled v2 host only; no import, login or refresh authority."""
    return _bind(operator_base, execution=True)


def bind_managed_claude_repin(operator_base):
    """Current enrolled v2 host only: exact-generation check and strict ACK."""
    return _bind(operator_base, repin=True)
