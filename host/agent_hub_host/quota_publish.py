"""`hub quota publish`: push `quse --json` evidence into Hub2 account quota pools.

Operator-only (PATCH/PUT on /api/accounts/<id>/api/account[/quota]). Percentages
and reset times only; nothing from quse's private details is forwarded.
"""
import datetime as dt
import json
import math
import os
from pathlib import Path
import subprocess
import time

from . import intake

# quse key -> (hub account label, provider). Labels match worker.ts QUOTA_ACCOUNT_ENGINES.
ACCOUNTS = {
    'claude': ('claude', 'claude'), 'codex': ('codex', 'codex'),
    'gemini': ('gemini', 'gemini'), 'grok': ('grok', 'grok'), 'copilot': ('copilot', 'copilot'),
    'go': ('shared-go', 'go'), 'go-orin': ('go-orin', 'go'), 'zai': ('zai-central', 'zai'),
}
# Assistant-only accounts are tracked for quota visibility, never enabled for Hub coding-session routing.
# go-orin is routable with a hard assistant reserve (min_remaining >= 25, routing-pool.ts GO_ORIN_ASSISTANT_RESERVE).
ASSISTANT_ONLY_ACCOUNTS = frozenset(('grok',))
ACCOUNT_MIN_REMAINING = {'go-orin': 25}
GO_QUSE_KEYS = {'shared-go': 'go', 'go-orin': 'go-orin'}
VALID_MS = 15 * 60 * 1000
# Concurrent sessions per account. Capacity 1 turned every second start into account_saturated,
# which Hub reports as quota_unavailable even with headroom.
DEFAULT_CAPACITY = 8
QUSE_TIMEOUT = 90
# quse's three-minute default makes every five-minute publisher tick hit
# Claude's usage endpoint. Reuse its locked cache across one tick, with
# headroom before the 14-minute publication monitor and 15-minute quota TTL.
CLAUDE_PUBLISH_CACHE_SECONDS = 9 * 60
# quse records when the request started in its disk cache, and when the reply
# arrived in the live result. Its Claude usage request has a ten-second timeout.
CLAUDE_CACHE_TIMESTAMP_GAP_MS = 15_000
# Transient Go probe failures get one re-probe after a short pause. Bounded so the
# whole `hub quota publish` stays well inside the wrapper's 120 s CLI timeout.
# quse reports `no-credentials` whenever `opencode auth export` fails open (10 s
# timeout or nonzero exit under host load), so it is re-probed too; only an
# unsupported provider is permanent.
GO_PERMANENT_ERRORS = frozenset(('unsupported',))
GO_RETRY_DELAY = 3
GO_RETRY_TIMEOUT = 20
# GrokBot's <1% export (GET /api/quota/grokbot, read by Dapier) mirrors the measured `grok`
# pool on every publish. Two five-minute publisher cycles of validity: one late run keeps it
# fresh, a stopped publisher lets it go stale (never below_threshold) within ten minutes.
GROKBOT_REPORT = 'grokbot'
GROKBOT_SOURCE = 'hub-quota-publish:grok'
GROKBOT_VALID_MS = 10 * 60 * 1000


def _configured_go_accounts():
    """Return validated per-account OpenCode auth stores on this host, if any."""
    try:
        from . import fleet, opencode_auth
        settings = fleet.load_settings()
    except Exception:
        return {}
    result = {}
    if isinstance(settings.get('opencode_auth'), dict):
        result['shared-go'] = settings['opencode_auth']
    accounts = settings.get('opencode_auth_accounts')
    if isinstance(accounts, dict):
        for account, cfg in accounts.items():
            if account in GO_QUSE_KEYS and isinstance(cfg, dict):
                result[account] = cfg
    try:
        return opencode_auth.validate_accounts(result) if result else {}
    except ValueError:
        return {}


def read_go_account_quse(cfg, runner=subprocess.run, timeout=QUSE_TIMEOUT):
    """Run `quse go --json` against one Go account's own OpenCode login store."""
    from . import opencode_auth
    cfg = opencode_auth.validate(cfg)
    runtime_db = Path(cfg['target_data']) / 'opencode' / 'opencode.db'
    source_db = Path(cfg['source_data']) / 'opencode' / 'opencode.db'
    use_source = not runtime_db.is_file() and source_db.is_file()
    if not runtime_db.is_file() and not source_db.is_file():
        return {'status': 'unavailable'}
    env = opencode_auth.environment(cfg, source=use_source)
    try:
        done = runner(['quse', 'go', '--json'], capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return {'status': 'unavailable'}
    if done.returncode:
        return {'status': 'error'}
    try:
        parsed = json.loads(done.stdout)
    except json.JSONDecodeError:
        return {'status': 'error'}
    if not isinstance(parsed, dict):
        return {'status': 'error'}
    if 'go' in parsed and isinstance(parsed['go'], dict):
        return parsed['go']
    return parsed


def _claude_quse_env(env):
    return dict(env, QUSE_CLAUDE_CACHE_TTL=str(CLAUDE_PUBLISH_CACHE_SECONDS))


def _managed_claude_quse(runner):
    """Probe only the installed, digest-verified hub-claude generation."""
    from . import managed_claude_repin, provisioning
    try:
        revision, _, _ = managed_claude_repin.local_receipt()
        home = provisioning.root() / ('hub-claude-' + revision) / 'home'
        env = dict(_claude_quse_env(os.environ), HOME=str(home), CLAUDE_CONFIG_DIR=str(home / '.claude'))
        env.pop('CLAUDE_SECURESTORAGE_CONFIG_DIR', None)
        done = runner(['quse', '--json', 'claude'], capture_output=True, text=True,
                      timeout=15, env=env)
        if done.returncode == 0:
            data = json.loads(done.stdout)
            if isinstance(data, dict) and isinstance(data.get('claude'), dict):
                return data['claude']
    except (managed_claude_repin.Refused, OSError, subprocess.TimeoutExpired, ValueError, TypeError, KeyError):
        pass
    return None


def read_quse(opencode_accounts=None, runner=subprocess.run, sleep=time.sleep):
    try:
        done = runner(['quse', '--json'], capture_output=True, text=True, timeout=QUSE_TIMEOUT,
                      env=_claude_quse_env(os.environ))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f'quse failed: {type(exc).__name__}') from None
    if done.returncode:
        raise ValueError(f'quse exited {done.returncode}')
    try:
        data = json.loads(done.stdout)
    except json.JSONDecodeError:
        raise ValueError('quse returned invalid JSON') from None
    if not isinstance(data, dict):
        raise ValueError('quse returned an unexpected shape')
    claude = data.get('claude')
    if isinstance(claude, dict) and claude.get('status') == 'error' and claude.get('error') == 'no-credentials':
        managed = _managed_claude_quse(runner)
        body, reason = assess(managed, int(time.time() * 1000), claude=True)
        if body is not None or reason == 'quota_rate_limited':
            data['claude'] = managed
    per_account = _configured_go_accounts() if opencode_accounts is None else opencode_accounts
    for account, key in GO_QUSE_KEYS.items():
        if account in per_account:
            data[key] = read_go_account_quse(per_account[account], runner=runner)
    # One bounded re-probe for a Go account whose probe failed transiently
    # (upstream error, timeout, missing record): a single blip otherwise drops
    # the account from this five-minute publish and flaps quota_stale.
    retry = [(account, key) for account, key in GO_QUSE_KEYS.items() if _go_retryable(data.get(key))]
    if retry:
        sleep(GO_RETRY_DELAY)
        for account, key in retry:
            if account in per_account:
                data[key] = read_go_account_quse(per_account[account], runner=runner, timeout=GO_RETRY_TIMEOUT)
            else:
                data[key] = _read_single_quse(key, runner)
    return data


def _go_retryable(entry):
    if not isinstance(entry, dict):
        return False
    status = entry.get('status')
    return status == 'unavailable' or (status == 'error' and entry.get('error') not in GO_PERMANENT_ERRORS)


def _read_single_quse(key, runner):
    kwargs = {'env': _claude_quse_env(os.environ)} if key == 'claude' else {}
    try:
        done = runner(['quse', key, '--json'], capture_output=True, text=True, timeout=GO_RETRY_TIMEOUT, **kwargs)
    except (OSError, subprocess.TimeoutExpired):
        return {'status': 'unavailable'}
    if done.returncode:
        return {'status': 'error'}
    try:
        parsed = json.loads(done.stdout)
    except json.JSONDecodeError:
        return {'status': 'error'}
    if not isinstance(parsed, dict):
        return {'status': 'error'}
    return parsed[key] if isinstance(parsed.get(key), dict) else parsed


def _ms(value):
    stamp = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError('quota_reset_timezone_required')
    return int(stamp.timestamp() * 1000)


def assess(entry, now_ms, *, claude=False):
    """(evidence, None) or (None, fixed skip slug) for one quse entry.

    0% remaining (or an explicit provider limit) is a real reading and is
    published as remaining=0; it is never treated as missing.
    """
    if not isinstance(entry, dict):
        return None, 'quota_missing'
    status = entry.get('status')
    details = entry.get('details')
    if not isinstance(details, dict):
        details = {}
    if claude and status in {'stale', 'error'}:
        if details.get('http_status') == 429:
            return None, 'quota_rate_limited'
        if details.get('http_status') == 401:
            return None, 'quota_unauthorized'
    if status != 'ok':
        return None, 'quota_' + (status if status in {'stale', 'error', 'unavailable'} else 'unmeasured')
    if entry.get('error'):
        return None, 'quota_error'
    captured_at = now_ms
    if claude and 'observed_at' in details:
        try:
            stamp = details['observed_at']
            if not isinstance(stamp, str):
                raise ValueError('missing timestamp')
            captured_at = _ms(stamp)
        except (ValueError, OverflowError, OSError):
            return None, 'quota_observation_invalid'
        if not 0 < captured_at <= now_ms or now_ms - captured_at >= VALID_MS:
            return None, 'quota_observation_invalid'
    exhausted = details.get('limit_reached') is True
    windows = entry.get('windows')
    if windows is None and exhausted:
        windows = {}
    if not isinstance(windows, dict) or len(windows) > 32:
        return None, 'quota_window_invalid'
    measured = []
    for window in windows.values():
        if not isinstance(window, dict):
            return None, 'quota_window_invalid'
        left = window.get('percent_remaining')
        if left is None:
            continue
        if type(left) not in (int, float) or not 0 <= left <= 100 or not math.isfinite(left):
            return None, 'quota_window_invalid'
        measured.append(window)
    if not measured and not exhausted:
        return None, 'quota_unmeasured'
    low = min(measured, key=lambda w: w['percent_remaining']) if measured else None
    reset = low.get('reset_at') if low else None
    try:
        reset_ms = _ms(reset) if isinstance(reset, str) else None
    except (ValueError, OverflowError, OSError):
        return None, 'quota_reset_invalid'
    if reset is not None and not isinstance(reset, str):
        return None, 'quota_reset_invalid'
    if reset_ms is not None and reset_ms <= now_ms:
        return None, 'quota_reset_past'
    valid_until = captured_at + VALID_MS
    return {'remaining': 0.0 if exhausted else float(low['percent_remaining']), 'captured_at': captured_at,
            'valid_until': min(valid_until, reset_ms) if reset_ms is not None else valid_until,
            'reset_at': reset_ms, 'source': 'quse'}, None


def evidence(entry, now_ms):
    """Lowest measured remaining, or zero for an explicit current provider limit."""
    return assess(entry, now_ms)[0]


def _report_grokbot(body, request, result):
    report = {'remaining': body['remaining'], 'source': GROKBOT_SOURCE, 'captured_at': body['captured_at'],
              'valid_for_ms': max(1000, min(GROKBOT_VALID_MS, body['valid_until'] - body['captured_at']))}
    if body['reset_at'] is not None:
        report['reset_at'] = body['reset_at']
    try:
        request('PUT', '/api/quota/' + GROKBOT_REPORT, report)
    except Exception:  # The account pool is already published; report only the mirror gap.
        result['skipped'][GROKBOT_REPORT] = 'quota_report_failed'
        return
    result['published'].append(GROKBOT_REPORT)


def _remeasure_conflict(account, key):
    cfg = _configured_go_accounts().get(account) if account in GO_QUSE_KEYS else None
    if cfg is not None:
        return read_go_account_quse(cfg, timeout=GO_RETRY_TIMEOUT)
    entry = _read_single_quse(key, subprocess.run)
    if key == 'claude' and entry.get('error') == 'no-credentials':
        return _managed_claude_quse(subprocess.run)
    return entry


def _reuse_claude_publication(body, current, now_ms):
    """Keep the original publication when quse returns the same read from disk."""
    previous = current.get('quota')
    if not isinstance(previous, dict) or type(previous.get('captured_at')) is not int:
        return body
    gap = previous['captured_at'] - body['captured_at']
    if not 0 < gap <= CLAUDE_CACHE_TIMESTAMP_GAP_MS:
        return body
    if any(previous.get(field) != body[field] for field in ('source', 'remaining', 'reset_at')):
        return body
    expiry = min(previous['captured_at'] + VALID_MS, body['reset_at'] or math.inf)
    if previous.get('valid_until') != expiry or expiry <= now_ms:
        return body
    return {field: previous.get(field) for field in body}


def publish(quse=None, request=intake.request, now_ms=None, enable=False):
    quse = read_quse() if quse is None else quse
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    if not isinstance(quse, dict) or type(now_ms) is not int or now_ms < 0:
        raise ValueError('invalid_quota_snapshot')
    result = {'published': [], 'skipped': {}}
    for key, (account, provider) in ACCOUNTS.items():
        body, reason = assess(quse.get(key), now_ms, claude=key == 'claude')
        if body is None:
            result['skipped'][account] = reason
            continue
        base = f'/api/accounts/{account}/api/account'
        # A local Claude observation already exists. The account read only
        # needs configuration and persisted quota, without another OAuth read.
        current = request('GET', base + ('?passive=1' if key == 'claude' else ''))
        if key == 'claude':
            body = _reuse_claude_publication(body, current, now_ms)
        existing = current.get('account')
        assistant_only = account in ASSISTANT_ONLY_ACCOUNTS
        reserve_floor = ACCOUNT_MIN_REMAINING.get(account, 0)
        current_min = (existing or {}).get('min_remaining') or 0
        need_reserve = bool(existing) and current_min < reserve_floor
        grow = bool(existing) and (existing.get('capacity') or 0) < DEFAULT_CAPACITY
        if assistant_only:
            if not existing or grow or existing.get('enabled'):
                request('PATCH', base, {'provider': provider, 'enabled': False,
                                        'capacity': max((existing or {}).get('capacity') or 0, DEFAULT_CAPACITY),
                                        'min_remaining': max(current_min, reserve_floor)})
        elif not existing or grow or need_reserve or (enable and not existing.get('enabled')):
            # Routable by default: pools Hub reports must be usable by engine pickers (model-roulette).
            request('PATCH', base, {'provider': provider, 'enabled': bool(existing.get('enabled')) if existing and not enable else True,
                                    'capacity': max((existing or {}).get('capacity') or 0, DEFAULT_CAPACITY),
                                    'min_remaining': max(current_min, reserve_floor)})
        try:
            request('PUT', base + '/quota', body)
        except intake.IntakeHTTPError as exc:
            if (exc.status, exc.code) != (409, 'stale_quota_evidence'):
                raise
            # GET can trigger a Hub-side probe that stores a newer capture.
            # Measure again after the conflict and retry without another GET.
            entry = _remeasure_conflict(account, key)
            refreshed, reason = assess(entry, int(time.time() * 1000), claude=key == 'claude')
            if key == 'claude' and (refreshed is None or refreshed['captured_at'] <= body['captured_at']):
                result['skipped'][account] = reason or 'quota_evidence_superseded'
                continue
            body = refreshed
            if body is None:
                raise
            request('PUT', base + '/quota', body)
        result['published'].append(account)
        if account == 'grok':
            _report_grokbot(body, request, result)
    if not result['published']:
        raise ValueError('quse reported no measured quota window for any account: ' + json.dumps(result['skipped']))
    return result
