"""Operator CLI for Hub2 schedules (intake ab5aa121; launch schedules a839dfb6).

Public HTTP surface only: talks to the Hub2 /api/schedules* routes with the
operator credential through the same request helper as session control. Hub2
keeps schedules inside each project, so every command names its project
(`--project owner/name`) and the server refuses a request without one
(`project_required`). A schedule hangs off a parent intake: `root`/`writer`
ticks file a child intake that copies the parent's text and acceptance
criteria and start a session through normal admission; `prompt`/`wake` ticks
deliver a message. This CLI only manages definitions and reads occurrences,
it never starts sessions directly.
"""
import argparse
import datetime
import json
import re
import time
import urllib.parse

from . import session_control

PROMPT_MAX_BYTES = 7000
PAGE_LIMIT = 50
MAX_PAGES = 20
KINDS = ('root', 'writer', 'prompt', 'wake')
MESSAGE_KINDS = ('prompt', 'wake')
PURPOSES = ('fix', 'implement', 'review', 'think', 'orchestrate')
START_OPTIONS = (('engine', 'engine'), ('tier', 'tier'), ('workspace', 'workspace'), ('purpose', 'purpose'))
# The scheduled start runs without the worker's defaults, so the server refuses a
# launch whose workspace is not an absolute path or a registered label
# (invalid_workspace) and the occurrence would retry forever without a session.
WORKSPACE_LABEL = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}')
WORKSPACE_ABSOLUTE = re.compile(r'(?:/|[A-Za-z]:[\\/])')
RECENT_OCCURRENCES = 20
# `show` wants the newest occurrences but the server pages oldest first from a
# due-time cursor (`due_at > after`). It reads the last hour first (a running
# schedule answers there) and otherwise bisects the cursor with single-page
# probes, so the cost stays logarithmic however long the history is.
RECENT_WINDOW_MS = 3600_000
BISECT_FLOOR_MS = 60_000  # the server's minimum spacing between occurrences
BISECT_MAX_PROBES = 48


def _project_query(args, **extra) -> str:
    project = (getattr(args, 'project', None) or '').strip()
    if not project:
        raise session_control.SessionInputError(
            'pass --project <owner/name> (Hub2 schedules live inside a project; see `hub repos list`)')
    params = {'project': project}
    params.update({key: value for key, value in extra.items() if value not in (None, '')})
    return '?' + urllib.parse.urlencode(params)


def _path(args, suffix: str = '', **extra) -> str:
    ref = getattr(args, 'id', None)
    if not ref:
        raise session_control.SessionInputError('schedule id required (from `hub schedule list --project <owner/name>`)')
    return '/api/schedules/' + urllib.parse.quote(ref, safe='') + suffix + _project_query(args, **extra)


def _limit(args, default: int = PAGE_LIMIT) -> int:
    limit = getattr(args, 'limit', None)
    limit = default if limit is None else int(limit)
    if limit < 1 or limit > PAGE_LIMIT:
        raise session_control.SessionInputError(f'--limit must be between 1 and {PAGE_LIMIT}')
    return limit


def _create_payload(args) -> dict:
    kind = args.kind
    payload = {'key': args.key, 'intake_id': args.intake_id, 'kind': kind}
    if args.every is not None:
        seconds = session_control.duration_seconds(args.every)
        if seconds < 60 or seconds > 365 * 86400:
            raise session_control.SessionInputError('--every must be between 1m and 365d')
        payload['interval_ms'] = seconds * 1000
    else:
        payload['cron'] = args.cron
    if args.tz:
        payload['timezone'] = args.tz
    if args.overlap != 'skip':
        payload['overlap'] = args.overlap
    text = None
    if args.prompt_file:
        text = session_control.read_file(args.prompt_file, limit=PROMPT_MAX_BYTES, field='Prompt')
    elif args.prompt is not None:
        text = session_control.read_prompt_text(args.prompt, limit=PROMPT_MAX_BYTES, field='Prompt')
    start = {field: getattr(args, attr) for attr, field in START_OPTIONS if getattr(args, attr, None)}
    if kind in MESSAGE_KINDS:
        if not text or not text.strip():
            raise session_control.SessionInputError(f'--kind {kind} needs --prompt or --prompt-file (the message each tick delivers)')
        if start:
            raise session_control.SessionInputError(
                f'--engine/--tier/--workspace/--purpose apply to --kind root|writer, not {kind}')
        if not args.recipient:
            raise session_control.SessionInputError(
                f'--kind {kind} needs --recipient (e.g. session:<hub session id> or agent:<name>): '
                'without one the tick only delivers while the parent intake has a session')
        payload['payload'] = {'body': text, 'recipient': args.recipient}
    else:
        if text is not None:
            raise session_control.SessionInputError(
                f'--kind {kind} ticks copy the parent intake text and acceptance criteria; '
                'put the prompt on the intake (--prompt applies to --kind prompt|wake)')
        if args.recipient:
            raise session_control.SessionInputError('--recipient applies to --kind prompt|wake')
        workspace = start.get('workspace')
        if not workspace:
            raise session_control.SessionInputError(
                f'--kind {kind} needs --workspace (an absolute path or a registered workspace label): '
                'without it every tick is refused with invalid_workspace and no session starts')
        if len(workspace) > 1024 or '\0' in workspace or not (
                WORKSPACE_ABSOLUTE.match(workspace) or WORKSPACE_LABEL.fullmatch(workspace)):
            raise session_control.SessionInputError(
                '--workspace must be an absolute path or a workspace label (letters, digits, . _ -), not owner/name')
        payload['payload'] = {'start': start}
    return payload


def _recent_occurrences(args):
    """Newest RECENT_OCCURRENCES occurrences, oldest first, plus a cursor when the tail is incomplete."""
    def page_path(after):
        return _path(args, '/occurrences', limit=PAGE_LIMIT, after=after)

    def probe(after):
        page = session_control.request('GET', page_path(after))
        page = page if isinstance(page, dict) else {}
        return page.get('items') or [], page.get('next')

    hi = max(0, int(time.time() * 1000) - RECENT_WINDOW_MS)
    items, nxt = _pages(args, page_path, False, start=hi)
    if len(items) >= RECENT_OCCURRENCES:
        return items[-RECENT_OCCURRENCES:], nxt
    older, more = probe(None)
    if more in (None, ''):
        return older[-RECENT_OCCURRENCES:], None  # the whole history fits one page
    # Invariant: more than a page of rows lies after `lo`, fewer than RECENT_OCCURRENCES after `hi`.
    lo = 0
    for _ in range(BISECT_MAX_PROBES):
        if hi - lo <= BISECT_FLOOR_MS:
            break
        mid = (lo + hi) // 2
        rows, more = probe(mid)
        if more not in (None, ''):
            lo = mid
        elif len(rows) >= RECENT_OCCURRENCES:
            return rows[-RECENT_OCCURRENCES:], None
        else:
            hi = mid
    items, nxt = _pages(args, page_path, False, start=lo)
    return items[-RECENT_OCCURRENCES:], nxt


def _pages(args, path_for, single_page: bool, start='args'):
    """Follow the server's `next` cursor; one page only when the caller asked for a page size."""
    after = getattr(args, 'after', None) if start == 'args' else start
    items, nxt = [], None
    for _ in range(MAX_PAGES):
        page = session_control.request('GET', path_for(after))
        page = page if isinstance(page, dict) else {}
        items.extend(page.get('items') or [])
        nxt = page.get('next')
        if nxt in (None, '') or single_page:
            break
        after = nxt
    return items, nxt


def execute(args: argparse.Namespace):
    cmd = getattr(args, 'schedules_cmd', None)
    if cmd == 'create':
        result = session_control.request('POST', '/api/schedules' + _project_query(args), _create_payload(args))
        prior = result.get('schedule') if isinstance(result, dict) and result.get('duplicate') else None
        if isinstance(prior, dict) and prior.get('state') == 'cancelled':
            # A cancelled schedule keeps its key for good (the id is derived from it),
            # so an identical create replays the cancelled row instead of creating one.
            raise session_control.SessionInputError(
                f"--key {args.key} belongs to your cancelled schedule {prior.get('id')}; nothing was created. "
                'A cancelled schedule cannot be revived: create it under a new --key')
        return result
    if cmd == 'list':
        explicit = getattr(args, 'limit', None) is not None
        limit = _limit(args)
        items, nxt = _pages(
            args, lambda after: '/api/schedules' + _project_query(args, limit=limit, after=after), explicit)
        return {'project': args.project, 'items': items, 'next': nxt}
    if cmd == 'show':
        result = session_control.request('GET', _path(args))
        result = dict(result) if isinstance(result, dict) else {'schedule': result}
        result['occurrences'], nxt = _recent_occurrences(args)
        if nxt not in (None, ''):
            result['occurrences_truncated_after'] = nxt
        return result
    if cmd in ('pause', 'resume'):
        return session_control.request('POST', _path(args, '/' + cmd), {})
    if cmd == 'delete':
        if not getattr(args, 'yes', False):
            raise session_control.SessionInputError(
                'deleting (cancelling) a schedule is permanent and requires --yes (occurrence history is kept)')
        return session_control.request('POST', _path(args, '/cancel'), {})
    if cmd == 'tick':
        raise session_control.SessionInputError(
            'not_supported_on_hub2; Hub2 has no manual tick: a schedule fires only from its cron or interval '
            '(see `hub schedule show <id> --project <owner/name>` for next_due)')
    if cmd == 'runs':
        explicit = getattr(args, 'limit', None) is not None
        limit = _limit(args)
        items, nxt = _pages(args, lambda after: _path(args, '/occurrences', limit=limit, after=after), explicit)
        return {'items': items, 'next': nxt}
    raise session_control.SessionInputError('unknown schedule subcommand')


def _when(value) -> str:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        return '-'
    try:
        return datetime.datetime.fromtimestamp(value / 1000, datetime.timezone.utc).strftime('%Y-%m-%d %H:%M:%SZ')
    except (OverflowError, OSError, ValueError):
        return '-'


def _every(row: dict) -> str:
    if row.get('cron'):
        return str(row['cron'])
    interval = row.get('interval_ms')
    if isinstance(interval, (int, float)) and interval > 0:
        return f'every {int(interval // 1000)}s'
    return '-'


def _table(headers, rows) -> str:
    cells = [headers] + [[str(value) for value in row] for row in rows]
    widths = [max(len(row[index]) for row in cells) for index in range(len(headers))]
    return '\n'.join('  '.join(value.ljust(widths[index]) for index, value in enumerate(row)).rstrip() for row in cells)


def render_table(data: dict) -> str:
    rows = data.get('items', []) if isinstance(data, dict) else []
    project = data.get('project') if isinstance(data, dict) else None
    if not rows:
        return 'no schedules in project ' + str(project) if project else 'no schedules'
    table = _table(
        ['id', 'kind', 'when', 'tz', 'overlap', 'state', 'next due', 'parent intake'],
        [[row.get('id', ''), row.get('kind', ''), _every(row), row.get('timezone', ''), row.get('overlap', ''),
          row.get('state', ''), _when(row.get('next_due')), row.get('parent_intake_id', '')] for row in rows])
    if data.get('next'):
        table += f"\nmore: --after '{data['next']}'"
    return table


def render_runs(data: dict) -> str:
    rows = data.get('items', []) if isinstance(data, dict) else []
    if not rows:
        return 'no occurrences'
    lines = []
    for row in rows:
        result = row.get('result_json')
        try:
            result = json.loads(result) if isinstance(result, str) else (result or {})
        except ValueError:
            result = {}
        result = result if isinstance(result, dict) else {}
        lines.append([_when(row.get('due_at')), row.get('state', ''), result.get('intake_id', '-'), result.get('session_id', '-')])
    table = _table(['due at', 'state', 'intake', 'session'], lines)
    if data.get('next'):
        table += f"\nmore: --after {data['next']}"
    return table


def render_output(args: argparse.Namespace, result):
    if getattr(args, 'json', False):
        return result
    cmd = getattr(args, 'schedules_cmd', None)
    if cmd == 'list':
        return render_table(result)
    if cmd == 'runs':
        return render_runs(result)
    return json.dumps(result, indent=2, ensure_ascii=True)


ERROR_HINTS = {
    'project_required': 'pass --project <owner/name> (a repo from `hub repos list`)',
    'project_not_found_or_forbidden': '--project must be a registered repo this credential may read (`hub repos show <owner/name>`)',
    'invalid_schedule': 'check --key, --intake-id (an intake of that project), --kind, --tz and exactly one of --cron (five fields) or --every (min 1m)',
    'schedule_not_found': 'no schedule with this id in that project; ids come from `hub schedule list --project <owner/name>`',
    'schedule_key_conflict': 'this --key already names a different schedule of yours, and a key is never freed, even by cancelling; choose another --key',
    'schedule_effect_forbidden': 'this credential may not start sessions (root/writer) or send messages (prompt/wake) for that intake',
    'invalid_page': '--limit must be 1-50 and --after a cursor printed by the previous page',
    'project_inactive': 'the project is not active in the Hub registry (`hub repos show <owner/name>`)',
    'schedule_cancelled': 'a cancelled schedule cannot be paused or resumed; create a new one',
    'schedule_never_due': 'the cron expression never fires',
    'forbidden': 'listing needs an operator credential; show/pause/resume/delete need the schedule owner or an operator; create needs schedule scope on the parent intake',
}


def diagnostic(exc: Exception) -> str:
    if isinstance(exc, session_control.SessionHTTPError):
        # SessionHTTPError exposes status and code; its explanatory message is
        # stored as exception text, not as a `.message` attribute. The message
        # may contain details inappropriate for CLI output, so render only the
        # bounded status and parser-validated error code.
        status = exc.status if isinstance(exc.status, int) and 100 <= exc.status <= 599 else 'unknown'
        code = exc.code if isinstance(exc.code, str) and session_control.SAFE_ERROR.fullmatch(exc.code) else 'request_failed'
        hint = ERROR_HINTS.get(code)
        return f'schedule operation failed: HTTP {status} ({code})' + (f'; {hint}' if hint else '')
    if isinstance(exc, session_control.SessionInputError):
        return f'schedule operation failed: {exc}'
    if isinstance(exc, session_control.SessionTransportError):
        return 'schedule operation failed: Hub transport error'
    return 'schedule operation failed; check authentication and inputs (details withheld)'


def _add_common(node, with_id: bool = True) -> None:
    if with_id:
        node.add_argument('id', help='Schedule id (from `hub schedule list --project <owner/name>`)')
    node.add_argument('--project', required=True, help='Project that owns the schedule (owner/name from `hub repos list`)')
    node.add_argument('--json', action='store_true')


def add_parser(sub) -> None:
    root = sub.add_parser('schedule', help='Hub2 schedules per project: cron/interval session launches and prompts (operator)')
    commands = root.add_subparsers(dest='schedules_cmd', required=True)

    create = commands.add_parser('create', help='Create a schedule on a parent intake')
    create.add_argument('--project', required=True, help='Project of the parent intake (owner/name)')
    create.add_argument('--key', '--name', dest='key', required=True, help='Stable idempotency key for this schedule (max 160 chars)')
    create.add_argument('--intake-id', required=True, help='Parent intake: launch ticks copy its text and acceptance criteria')
    create.add_argument('--kind', choices=KINDS, default='root',
                        help='root/writer: a fresh session per tick through normal admission (default root); prompt/wake: deliver a message')
    when = create.add_mutually_exclusive_group(required=True)
    when.add_argument('--cron', help='Five-field cron (minute hour dom month dow), evaluated in --tz')
    when.add_argument('--every', help='Fixed interval instead of cron, e.g. 15m, 1h (min 1m)')
    create.add_argument('--tz', default=None, help='IANA timezone for cron evaluation (default UTC)')
    create.add_argument('--overlap', choices=['skip', 'queue', 'allow'], default='skip',
                        help='What a due tick does while the previous run is still live (default skip)')
    prompt_src = create.add_mutually_exclusive_group()
    prompt_src.add_argument('--prompt-file', help='prompt/wake: UTF-8 message file, - for stdin (max 7000 bytes)')
    prompt_src.add_argument('--prompt', help='prompt/wake: inline message text')
    create.add_argument('--recipient', help='prompt/wake (required): recipient address, e.g. session:<hub session id> or agent:<name>')
    create.add_argument('--engine', help='root/writer: pinned engine for launched sessions (requires operator policy)')
    create.add_argument('--tier', help='root/writer: tier for launched sessions')
    create.add_argument('--purpose', choices=PURPOSES, default=None, help='root/writer: purpose of launched sessions (default implement)')
    create.add_argument('--workspace', help='root/writer (required): absolute path or registered workspace label the sessions start in')
    create.add_argument('--json', action='store_true')

    listing = commands.add_parser('list', help='List the schedules of one project')
    _add_common(listing, with_id=False)
    listing.add_argument('--limit', type=int, default=None, help='Return one page of at most this many (1-50); default: all pages')
    listing.add_argument('--after', default=None, help='Continue after this schedule id (the `next` cursor)')

    show = commands.add_parser('show', help='Show one schedule with its 20 most recent occurrences')
    _add_common(show)

    pause = commands.add_parser('pause', help='Pause a schedule (no backfill on resume)')
    _add_common(pause)

    resume = commands.add_parser('resume', help='Resume a schedule from the next occurrence')
    _add_common(resume)

    delete = commands.add_parser('delete', help='Cancel a schedule for good (occurrence history is kept)')
    _add_common(delete)
    delete.add_argument('--yes', action='store_true', help='Confirm cancellation')

    tick = commands.add_parser('tick', help='Retired with Hub1: Hub2 schedules fire only from their cron or interval')
    _add_common(tick)

    runs = commands.add_parser('runs', help='Occurrence history: due time, state, intake, session')
    _add_common(runs)
    runs.add_argument('--limit', type=int, default=None, help='Return one page of at most this many, oldest first (1-50); default: all pages')
    runs.add_argument('--after', type=int, default=None, help='Continue after this due time in epoch ms (the `next` cursor)')
