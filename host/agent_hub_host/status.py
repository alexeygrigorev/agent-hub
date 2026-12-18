"""M14a one-call status over the existing public API. Payloads are data, never execution."""
import json
import os
import socket
import sys
import urllib.parse
import urllib.request
import urllib.error
from . import api, auth, config

BASE = '/api/status'
# /api/status builds a full projection server-side (measured ~12 s on
# 2026-10-26); the generic 10 s HTTP default made every remote call time out.
DEFAULT_TIMEOUT_S = 60.0


class StatusTimeout(Exception):
    pass


def status_timeout():
    try:
        value = float(os.environ.get('HUB_STATUS_TIMEOUT', DEFAULT_TIMEOUT_S))
    except ValueError:
        return DEFAULT_TIMEOUT_S
    return value if 1.0 <= value <= 600.0 else DEFAULT_TIMEOUT_S


def _is_timeout(exc):
    return isinstance(exc, (TimeoutError, socket.timeout)) or (
        isinstance(exc, urllib.error.URLError) and isinstance(getattr(exc, 'reason', None), (TimeoutError, socket.timeout)))
CONTROL_CHARS = {'\x1b', '\x9b', '\u202e'}


def escape_display(text):
    if not isinstance(text, str):
        return '' if text is None else str(text)
    return ''.join('' if ch in CONTROL_CHARS else ch for ch in text)


def build_query(args):
    params = {}
    if getattr(args, 'limit', None) is not None:
        params['limit'] = args.limit
    for field in ('project', 'task', 'host', 'since', 'after'):
        value = getattr(args, field, None)
        if value is not None:
            params[field] = value
    query = urllib.parse.urlencode(params)
    return BASE + ('?' + query if query else '')


def fetch_status_get(args):
    """Single authenticated GET /api/status (readonly paginated projection)."""
    return _status_errors(lambda: api.replay_get(lambda: _call_status(args, 'GET', None)))


def fetch_status_post(args):
    """Single authenticated POST /api/status: complete bounded summary plus
    the caller's own baseline advance, one call total."""
    return _status_errors(lambda: _call_status(args, 'POST', b'{}'))


def fetch_status(args):
    """Fetch authenticated /api/status. Default is
    POST (complete summary + own baseline diff); --limit/--after stay on the
    readonly paginated GET, which never advances the baseline."""
    if getattr(args, 'limit', None) is not None or getattr(args, 'after', None) is not None:
        return fetch_status_get(args)
    return fetch_status_post(args)


def _call_status(args, method, body):
    """Exactly one authenticated /api/status request per invocation."""
    cfg = config.load_config()
    base = os.environ.get('HUB_URL') or os.environ.get('HUB_BASE_URL') or cfg.get('base_url')
    api.check_url(base)
    path = build_query(args)
    env_token = os.environ.get('HUB_TOKEN') or os.environ.get('HUB_JOB_TOKEN')
    token = env_token or auth.get_access_token()

    def send(access):
        headers = {'Authorization': 'Bearer ' + access}
        if body is not None:
            headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(
            base.rstrip('/') + path,
            data=body,
            method=method,
            headers=headers,
        )
        return api.safe_http_json(req, timeout=status_timeout())

    try:
        return send(token)
    except urllib.error.HTTPError as exc:
        if exc.code != 401 or env_token:
            raise
        auth.refresh_token()
        return send(auth.get_access_token())


def _status_errors(call):
    # Translate errors for the CLI only after the GET retry policy sees them.
    # HTTP failures carry only bounded server codes, never credentials or
    # payloads, so the code is safe to print.
    try:
        return call()
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            raise ValueError('Status HTTP request failed (HTTP 403 forbidden): /api/status requires an operator or admin credential; this credential cannot read it') from None
        raise ValueError('Status HTTP request failed (HTTP %s)' % exc.code) from None
    except Exception as exc:
        if _is_timeout(exc):
            raise StatusTimeout() from None
        raise


def _render_hub_evidence(hub):
    lines = []
    obs = hub.get('host_observation')
    if isinstance(obs, dict):
        provenance = obs.get('provenance') or {}
        parts = ['state=%s' % escape_display(obs.get('state') or 'unknown')]
        if obs.get('note'):
            parts.append('note=%s' % escape_display(obs.get('note')))
        parts.extend([
            'observed=%s' % escape_display(obs.get('observed_at') or 'unknown'),
            'freshness=%s' % escape_display(provenance.get('freshness') or 'unknown'),
        ])
        lines.append('    host-observation: %s' % ' '.join(parts))
    report = hub.get('report_headline')
    if isinstance(report, dict):
        provenance = report.get('provenance') or {}
        lines.append('    report: %s verdict=%s observed=%s freshness=%s' % (
            escape_display(report.get('headline') or 'unknown'),
            escape_display(report.get('verdict') or 'unknown'),
            escape_display(report.get('observed_at') or 'unknown'),
            escape_display(provenance.get('freshness') or 'unknown')))
    probes = hub.get('probe_evidence') or {}
    for category, fields in (
        ('git', ('sha', 'ancestry')),
        ('ci', ('state', 'run')),
        ('deploy', ('sha', 'state')),
    ):
        probe = probes.get(category)
        if not isinstance(probe, dict):
            continue
        provenance = probe.get('provenance') or {}
        parts = ['%s=%s' % (field, escape_display(probe.get(field) or 'unknown'))
                 for field in fields]
        parts.extend([
            'observed=%s' % escape_display(probe.get('observed_at') or 'unknown'),
            'freshness=%s' % escape_display(provenance.get('freshness') or 'unknown'),
        ])
        lines.append('    %s %s' % (category, ' '.join(parts)))
    return lines


def render_human(data):
    lines = []
    lines.append('snapshot: %s revision=%s coverage=%s' % (
        data.get('snapshot_at'), data.get('revision'),
        (data.get('coverage') or {}).get('sessions')))
    missing = (data.get('coverage') or {}).get('missing_hosts') or []
    if missing:
        lines.append('missing hosts: %s' % ', '.join(escape_display(h) for h in missing))
    offline = (data.get('coverage') or {}).get('expected_offline') or []
    if offline:
        lines.append('expected offline: %s' % ', '.join(escape_display(h) for h in offline))
    needs_attention = data.get('needs_attention') or []
    if needs_attention:
        lines.append('needs attention: %d' % len(needs_attention))
        for item in needs_attention:
            lines.append('  [%s] %s: %s' % (
                escape_display(item.get('severity')),
                escape_display(item.get('subject')),
                escape_display(item.get('detail'))))
    fleet = data.get('fleet')
    if isinstance(fleet, dict):
        sessions = [(machine.get('id'), row) for machine in fleet.get('items', [])
                    for row in machine.get('sessions') or []]
        pending = [(host, row) for host, row in sessions if row.get('state') == 'pending']
        lines.append('sessions in view: %d pending, %d running' % (
            len(pending), sum(row.get('state') == 'running' for _, row in sessions)))
        for host, session in pending:
            lines.append('session %s [pending] host=%s phase=%s' % (
                escape_display(session.get('id')), escape_display(host),
                escape_display(session.get('dispatch_state') or 'dispatch')))
    history_warnings = data.get('history_warnings') or []
    if history_warnings:
        lines.append('history (not live): %d' % len(history_warnings))
        for item in history_warnings:
            lines.append('  [%s] %s: %s' % (
                escape_display(item.get('stale_reason') or 'stale'),
                escape_display(item.get('subject')),
                escape_display(item.get('detail'))))
    for task in data.get('tasks', []):
        lines.append('task %s [%s] %s updated=%s' % (
            escape_display(task.get('id')), escape_display(task.get('status')),
            escape_display(task.get('title')), escape_display(task.get('updated_at'))))
        if task.get('owner') or task.get('next_step'):
            lines.append('  owner=%s next=%s' % (
                escape_display(task.get('owner')), escape_display(task.get('next_step'))))
        if task.get('current_state'):
            lines.append('  current-state: %s' % escape_display(task.get('current_state')))
        if task.get('continuation_state'):
            lines.append('  continuation: %s' % escape_display(task.get('continuation_state')))
        for sess in task.get('sessions', []):
            parts = [
                'session %s/%s' % (escape_display(sess.get('machine_id')), escape_display(sess.get('native_id'))),
                'engine=%s' % escape_display(sess.get('engine')),
                'phase=%s' % escape_display(sess.get('phase')),
            ]
            if sess.get('agent_state'):
                parts.append('agent=%s' % escape_display(sess.get('agent_state')))
            if sess.get('tag'):
                parts.append('tag=%s' % escape_display(sess.get('tag')))
            if sess.get('workspace'):
                parts.append('workspace=%s' % escape_display(sess.get('workspace')))
            parts.extend([
                'linkage=%s' % escape_display(sess.get('linkage')),
                'observed=%s' % escape_display(sess.get('observed_at')),
            ])
            prov = sess.get('provenance') or {}
            if prov.get('freshness'):
                parts.append('freshness=%s' % escape_display(prov.get('freshness')))
            lines.append('  %s' % ' '.join(parts))
        sess_cov = task.get('session_coverage')
        if isinstance(sess_cov, dict) and sess_cov.get('coverage') == 'partial':
            missing = sess_cov.get('missing_hosts') or []
            parts = ['session-coverage: partial']
            if missing:
                parts.append('missing=%s' % ', '.join(escape_display(h) for h in missing))
            lines.append('  %s' % ' '.join(parts))
        for hub in task.get('hub_sessions', []):
            life = hub.get('lifecycle') or {}
            decision = life.get('decision') or {}
            decision_parts = []
            if decision.get('kind'):
                decision_parts.append('decision=%s' % escape_display(decision.get('kind')))
                if decision.get('reason'):
                    decision_parts.append('reason=%s' % escape_display(decision.get('reason')))
            decision_str = (' ' + ' '.join(decision_parts)) if decision_parts else ''
            flags = life.get('flags') or []
            flags_str = (' flags=%s' % ','.join(escape_display(f) for f in flags)) if flags else ''
            binding = hub.get('binding') or {}
            binding_parts = []
            tag = binding.get('tag') or hub.get('tag')
            if tag:
                binding_parts.append('tag=%s' % escape_display(tag))
            workspace = binding.get('workspace') or hub.get('workspace')
            if workspace:
                binding_parts.append('workspace=%s' % escape_display(workspace))
            binding_str = (' ' + ' '.join(binding_parts)) if binding_parts else ''
            lines.append('  hub-session %s state=%s machine=%s lifecycle=%s/%s%s%s%s' % (
                escape_display(hub.get('hub_session_id')), escape_display(hub.get('state')),
                escape_display(hub.get('machine')),
                escape_display(life.get('group')), escape_display(life.get('state')),
                flags_str,
                decision_str,
                binding_str))
            lines.extend(_render_hub_evidence(hub))
        for action in task.get('pending_actions', []):
            lines.append('  pending %s by %s: %s' % (
                escape_display(action.get('type')), escape_display(action.get('actor')),
                escape_display(action.get('text_snippet'))))
        reports = task.get('reports', [])
        commits = task.get('commits', [])
        if reports:
            lines.append('  report references: %s' % len(reports))
            for r in reports:
                ref = escape_display(r.get('reference') or 'unknown')
                prov = r.get('provenance') or {}
                lines.append('    report-ref: %s headline=%s verdict=%s observed=%s freshness=%s' % (
                    ref,
                    escape_display(r.get('headline') or 'unknown'),
                    escape_display(r.get('verdict') or 'unknown'),
                    escape_display(prov.get('observed_at') or r.get('observed_at') or 'unknown'),
                    escape_display(prov.get('freshness') or 'unknown'),
                ))
        if commits:
            for c in commits:
                ref = escape_display(c.get('reference', ''))
                bounded_ref = ref[:12] if len(ref) >= 12 else ref
                git_st = 'unknown'
                if isinstance(c.get('git_ancestry'), dict):
                    git_st = escape_display(c['git_ancestry'].get('ancestry') or 'unknown')
                elif c.get('git_state'):
                    git_st = escape_display(c['git_state'])

                ci_st = 'unknown'
                if c.get('ci_state') and c['ci_state'] != 'unknown':
                    ci_st = escape_display(c['ci_state'])
                elif isinstance(c.get('ci'), dict):
                    ci_st = escape_display(c['ci'].get('state') or 'unknown')

                deploy_st = 'unknown'
                if c.get('deploy_state') and c['deploy_state'] != 'unknown':
                    deploy_st = escape_display(c['deploy_state'])
                elif isinstance(c.get('deploy'), dict):
                    deploy_st = escape_display(c['deploy'].get('state') or 'unknown')

                lines.append('  commit %s git=%s ci=%s deploy=%s' % (bounded_ref, git_st, ci_st, deploy_st))
    disk_fs = data.get('disk') or []
    if disk_fs:
        lines.append('disk:')
        primary_by_dev = {}
        for fs in disk_fs:
            dev = fs.get('device_id')
            if dev is not None and fs.get('is_primary', True) and fs.get('mount_point'):
                primary_by_dev[(fs.get('machine_id'), str(dev))] = fs.get('mount_point')
        for fs in disk_fs:
            is_pri = fs.get('is_primary', True)
            if is_pri:
                primary_str = ''
            else:
                dev = fs.get('device_id')
                pm = fs.get('primary_mount') or (primary_by_dev.get((fs.get('machine_id'), str(dev))) if dev is not None else None)
                primary_str = (' (alias of %s)' % escape_display(pm)) if pm else ' (alias)'
            trend_str = ''
            if fs.get('growth_per_day_bytes') is not None:
                growth_gb = fs['growth_per_day_bytes'] / (1024 ** 3)
                trend_str = ' growth=%+.1fGB/day' % growth_gb
            elif fs.get('trend_state') and fs.get('trend_state') != 'unknown':
                trend_str = ' trend=%s' % escape_display(fs.get('trend_state'))
            lines.append('  %s %s: %.1f%% (%s)%s%s' % (
                escape_display(fs.get('machine_id')),
                escape_display(fs.get('mount_point')),
                float(fs.get('percent') or 0.0),
                escape_display(fs.get('status')),
                primary_str,
                trend_str))
    host_health = data.get('host_health') or []
    if host_health:
        lines.append('host health:')
        for h in host_health:
            load = h.get('load') or {}
            mem = h.get('memory') or {}
            total_gb = (mem.get('total_bytes') or 0) / (1024 ** 3)
            used_gb = (mem.get('used_bytes') or 0) / (1024 ** 3)
            avail_gb = (mem.get('available_bytes') or 0) / (1024 ** 3)
            lines.append('  %s: load=%.2f, %.2f, %.2f mem=%.1fGB/%.1fGB (%.1f%%, %.1fGB avail) [%s]' % (
                escape_display(h.get('machine_id')),
                float(load.get('load1') or 0.0),
                float(load.get('load5') or 0.0),
                float(load.get('load15') or 0.0),
                used_gb,
                total_gb,
                float(mem.get('percent') or 0.0),
                avail_gb,
                escape_display(h.get('freshness', 'unknown')),
            ))
    cats = data.get('categories') or {}
    summary = data.get('summary')
    agents = data.get('agents') or (summary.get('agents') if isinstance(summary, dict) else None)
    if isinstance(agents, dict):
        lines.append('agents: running=%d idle=%d waiting=%d (waiting-confirmation=%d)' % (
            int(agents.get('running') or 0),
            int(agents.get('idle') or 0),
            int(agents.get('waiting') or 0),
            int(agents.get('waiting_confirmation') or 0),
        ))
    if isinstance(summary, dict):
        by_status = summary.get('by_status') or {}
        lines.append('summary: %s tasks%s%s' % (
            summary.get('total'),
            ' truncated' if summary.get('truncated') else ' complete',
            ' by_status=%s' % ','.join('%s=%s' % (escape_display(k), v) for k, v in sorted(by_status.items())) if by_status else ''))
    diff = cats.get('diff') or {}
    if diff:
        if diff.get('state') in ('available', 'first_baseline'):
            lines.append('diff baseline: %s added=%d removed=%d changed=%d%s' % (
                escape_display(diff.get('state')),
                len(diff.get('added') or []), len(diff.get('removed') or []), len(diff.get('changed') or []),
                ' advanced' if diff.get('baseline_advanced') else ''))
        else:
            lines.append('diff baseline: %s (%s)' % (
                escape_display(diff.get('state')), escape_display(diff.get('reason'))))
    return '\n'.join(lines) + '\n'


def execute(args):
    if getattr(args, 'local_only', False):
        cfg = config.load_config()
        if not cfg.get('access_token'):
            print('Status: Not logged in.')
            sys.exit(1)
        print('Status: Logged in.')
        print('Base URL: %s' % cfg.get('base_url'))
        return {'local': True, 'base_url': cfg.get('base_url')}
    limit = getattr(args, 'limit', None)
    if limit is not None and not 1 <= limit <= 25:
        raise ValueError('Invalid limit')
    data = fetch_status(args)
    if getattr(args, 'json', False):
        print(json.dumps(data, indent=2, ensure_ascii=True))
    else:
        sys.stdout.write(render_human(data))
    return data
