"""Per-account OpenCode device-auth resolution and real health probing (Hub2 host).

Supports separate OpenCode stores per Go account (shared-go, go-orin) on each
host so neither account can leak into the other's store, and provides a real
secret-free `opencode api model.list --standalone` preflight probe to clear
per-machine health gates only when authentication actually works.
"""
import json
import os
from pathlib import Path
import re
import subprocess

GO_ACCOUNTS = ('shared-go', 'go-orin')
OPENCODE_GO_PROVIDER = 'opencode-go'
OPENCODE_GO_MODEL = 'muse-spark-1.3-contributor'
ACCOUNT_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,63}$')
STRIP_ENV = (
    'OPENCODE_API_KEY', 'OPENCODE_GO_API_KEY', 'OPENCODE_ZEN_API_KEY',
    'OPENCODE_CONFIG', 'OPENCODE_CONFIG_CONTENT', 'OPENCODE_CONFIG_DIR',
    'OPENCODE_DB', 'OPENCODE_SERVER', 'OPENCODE_SERVER_URL',
    'OPENCODE_SERVER_PASSWORD', 'AGENT_HUB_OPENCODE_AUTH',
    'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY',
    'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy',
)


def validate_store(cfg):
    """Validate one OpenCode auth store dict."""
    if not isinstance(cfg, dict) or set(cfg) != {'binary', 'source_data', 'source_config', 'target_data'}:
        raise ValueError('Invalid OpenCode device auth configuration')
    if any(not isinstance(v, str) or not Path(v).is_absolute() or '\0' in v for v in cfg.values()):
        raise ValueError('OpenCode device auth paths must be absolute')
    if Path(cfg['source_data']).resolve() == Path(cfg['target_data']).resolve():
        raise ValueError('OpenCode device runtime must have a separate data store')
    return dict(cfg)


def validate_accounts_map(mapping):
    """Validate an account -> OpenCode store mapping with strict store isolation."""
    if not isinstance(mapping, dict):
        raise ValueError('Invalid OpenCode per-account auth configuration')
    validated = {}
    seen_sources = {}
    seen_targets = {}
    for account, raw in mapping.items():
        if not isinstance(account, str) or not ACCOUNT_RE.fullmatch(account):
            raise ValueError('Invalid OpenCode account label')
        cfg = validate_store(raw)
        src = Path(cfg['source_data']).resolve()
        tgt = Path(cfg['target_data']).resolve()
        if src in seen_sources:
            raise ValueError(f'OpenCode accounts {seen_sources[src]} and {account} share source_data')
        if tgt in seen_targets:
            raise ValueError(f'OpenCode accounts {seen_targets[tgt]} and {account} share target_data')
        seen_sources[src] = account
        seen_targets[tgt] = account
        validated[account] = cfg
    return validated


def _default_subscriptions_path():
    return Path.home() / '.config' / 'agent-hub' / 'subscriptions.json'


def _default_managed_dir():
    raw = os.environ.get('AGENT_HUB_MANAGED_DIR')
    return Path(raw) if raw else (Path.home() / '.config' / 'agent-hub' / 'managed-engines')


def _read_json_file(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return None


def load_go_account_auths(host_config=None, subscriptions_path=None, managed_dir=None):
    """Return validated per-account OpenCode auth configs available on this host.

    Precedence per account:
    1. host_config['opencode_auth_accounts'][account]
    2. subscriptions.json['opencode_auth_accounts'][account]
    3. managed-engines/opencode-device-<account>.json
    4. Legacy single-store subscriptions.json['opencode_auth'] or
       managed-engines/opencode-device-default.json (for 'shared-go' ONLY).
    """
    candidates = {}

    managed = Path(managed_dir) if managed_dir is not None else _default_managed_dir()
    legacy_default = _read_json_file(managed / 'opencode-device-default.json')
    if isinstance(legacy_default, dict):
        candidates['shared-go'] = legacy_default
    for account in GO_ACCOUNTS:
        per_account = _read_json_file(managed / f'opencode-device-{account}.json')
        if isinstance(per_account, dict):
            candidates[account] = per_account

    subs_path = Path(subscriptions_path) if subscriptions_path is not None else _default_subscriptions_path()
    subs = _read_json_file(subs_path)
    if isinstance(subs, dict):
        if isinstance(subs.get('opencode_auth'), dict):
            candidates['shared-go'] = subs['opencode_auth']
        if isinstance(subs.get('opencode_auth_accounts'), dict):
            for account, cfg in subs['opencode_auth_accounts'].items():
                if isinstance(account, str) and isinstance(cfg, dict):
                    candidates[account] = cfg

    if isinstance(host_config, dict):
        if isinstance(host_config.get('opencode_auth'), dict):
            candidates['shared-go'] = host_config['opencode_auth']
        if isinstance(host_config.get('opencode_auth_accounts'), dict):
            for account, cfg in host_config['opencode_auth_accounts'].items():
                if isinstance(account, str) and isinstance(cfg, dict):
                    candidates[account] = cfg

    validated = {}
    seen_sources = set()
    seen_targets = set()
    # Process shared-go first so legacy defaults cannot be hijacked by another label.
    ordered = [a for a in GO_ACCOUNTS if a in candidates] + [a for a in sorted(candidates) if a not in GO_ACCOUNTS]
    for account in ordered:
        if not ACCOUNT_RE.fullmatch(account):
            continue
        try:
            cfg = validate_store(candidates[account])
        except ValueError:
            continue
        src = Path(cfg['source_data']).resolve()
        tgt = Path(cfg['target_data']).resolve()
        if src in seen_sources or tgt in seen_targets:
            continue
        seen_sources.add(src)
        seen_targets.add(tgt)
        validated[account] = cfg
    return validated


def resolve_go_account_auth(host_config=None, account_id=None, subscriptions_path=None, managed_dir=None):
    """Resolve one Go account's OpenCode auth store. Never falls back across accounts."""
    target = account_id or 'shared-go'
    return load_go_account_auths(
        host_config=host_config,
        subscriptions_path=subscriptions_path,
        managed_dir=managed_dir,
    ).get(target)


def _model_list_has_go_model(payload):
    if not isinstance(payload, dict):
        return False
    providers = payload.get('providers')
    if isinstance(providers, dict):
        go_provider = providers.get(OPENCODE_GO_PROVIDER)
        if isinstance(go_provider, dict):
            models = go_provider.get('models')
            if isinstance(models, dict):
                return OPENCODE_GO_MODEL in models
            if isinstance(models, list):
                return any(
                    (isinstance(m, str) and m == OPENCODE_GO_MODEL)
                    or (isinstance(m, dict) and m.get('id') == OPENCODE_GO_MODEL)
                    for m in models
                )
    if isinstance(providers, list):
        for item in providers:
            if not isinstance(item, dict) or item.get('id') != OPENCODE_GO_PROVIDER:
                continue
            models = item.get('models')
            if isinstance(models, dict) and OPENCODE_GO_MODEL in models:
                return True
            if isinstance(models, list) and any(
                (isinstance(m, str) and m == OPENCODE_GO_MODEL)
                or (isinstance(m, dict) and m.get('id') == OPENCODE_GO_MODEL)
                for m in models
            ):
                return True
    return False


def probe_go_account_health(cfg, runner=subprocess.run, base_env=None):
    """Run a real, secret-free `opencode api model.list --standalone` check.

    Returns (True, None) only when opencode-go/muse-spark-1.3-contributor is
    returned by the live provider catalog for this account's store.
    """
    try:
        cfg = validate_store(cfg)
    except ValueError:
        return False, 'invalid_config'
    runtime_db = Path(cfg['target_data']) / 'opencode' / 'opencode.db'
    source_db = Path(cfg['source_data']) / 'opencode' / 'opencode.db'
    if runtime_db.is_file():
        data_dir = cfg['target_data']
        config_dir = str(Path(cfg['target_data']) / 'config')
    elif source_db.is_file():
        data_dir = cfg['source_data']
        config_dir = cfg['source_config']
    else:
        return False, 'missing_store'

    env = dict(os.environ if base_env is None else base_env)
    for key in STRIP_ENV:
        env.pop(key, None)
    env['XDG_DATA_HOME'] = data_dir
    env['XDG_CONFIG_HOME'] = config_dir
    env['OPENCODE_DB'] = str(Path(data_dir) / 'opencode' / 'opencode.db')
    try:
        result = runner(
            [cfg['binary'], 'api', 'model.list', '--standalone'],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=30,
            check=False,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return False, 'timeout'
    except OSError:
        return False, 'spawn_error'
    if result.returncode != 0:
        return False, 'nonzero_exit'
    try:
        parsed = json.loads(result.stdout or '')
    except ValueError:
        return False, 'invalid_json'
    if not _model_list_has_go_model(parsed):
        return False, 'model_unavailable'
    return True, None


def probe_go_engine_health(host_config=None, runner=subprocess.run, subscriptions_path=None, managed_dir=None):
    """True when at least one configured Go account passes a real model.list check."""
    accounts = load_go_account_auths(
        host_config=host_config,
        subscriptions_path=subscriptions_path,
        managed_dir=managed_dir,
    )
    if not accounts:
        return False, 'unconfigured'
    last_reason = 'model_unavailable'
    for account in sorted(accounts):
        ok, reason = probe_go_account_health(accounts[account], runner=runner)
        if ok:
            return True, None
        if reason:
            last_reason = reason
    return False, last_reason
