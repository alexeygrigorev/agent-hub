#!/usr/bin/env python3
"""Mail dev@dtcdev.click (never the requester) for every intake Hub could not recover.

Hub2 records a `developer_alert_raised` event and sets the intake owner to
dev@dtcdev.click when an unfinished intake exhausts its bounded recovery
sessions, a recovery start is refused, or the session cannot be recovered
(lost host, launch failure). This poller finds those intakes across projects,
mails matching recovery alerts together through the dev-mail helper and records
each alert in a private receipt journal. It runs every five minutes from
ops/systemd/hub-intake-recovery-alerts.timer.

It also mails each Hub2 host_disconnected alert once per disconnect episode: a
host that keeps heartbeating (or holds live sessions) without its socket for
more than 15 minutes (intake 41ef7048 AC2, t1801u). Hub2 publishes those on
/api/fleet/routing/machines as `host_alert`.

It also mails each engine Hub2 marked unhealthy on a host after that engine
failed its auth/preflight check, once per failure (intake 62ccfa1e AC2, t1801u):
`unhealthy_engines` on the same routing view. Hub repicks another engine itself.
"""
import datetime
import argparse
import json
import hashlib
import re
import stat
import time
import types
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request

RECIPIENT = 'dev@dtcdev.click'
STATUSES = ('open', 'failed')
MAX_PAGES = 20
MAX_HISTORY_PAGES = 100
MAX_SENT = 5000
RECOVERY_WINDOW_MS = 5 * 60_000
# Leave room for the rest of the message under the oncall ingest body limit.
MAX_RECOVERY_BATCH_EVENTS = 1000
BATCHABLE_RECOVERY_KINDS = {
    'recovery_exhausted', 'recovery_start_refused', 'recovery_start_failed',
    'launch_failed', 'not_recoverable',
}


def alert_client(path, expected_sha):
    """One immutable selected companion; consume every owned FD before close."""
    if (not isinstance(path, Path) or not path.is_absolute() or '..' in path.parts
            or type(expected_sha) is not str or not re.fullmatch('[0-9a-f]{64}', expected_sha)):
        raise ValueError('observer_unavailable')
    owned = {'directory': os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)}
    primary = None
    try:
        for part in path.parts[1:-1]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                          dir_fd=owned['directory'])
            previous, owned['directory'] = owned['directory'], nxt
            # Ownership of previous has already transferred out of the cleanup
            # set. Even if close consumed it before raising, never retry it.
            os.close(previous)
            info = os.fstat(owned['directory'])
            if info.st_uid not in (0,os.getuid()) or info.st_mode & 0o002:
                raise ValueError('observer_unavailable')
        owned['source'] = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                                  dir_fd=owned['directory'])
        before = os.fstat(owned['source'])
        if (not stat.S_ISREG(before.st_mode) or before.st_uid not in (0,os.getuid())
                or before.st_nlink != 1 or before.st_mode & 0o022 or not 0 < before.st_size <= 65536):
            raise ValueError('observer_unavailable')
        data = os.read(owned['source'],65537)
        stamp = lambda s:(s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)
        if (len(data) != before.st_size or hashlib.sha256(data).hexdigest() != expected_sha
                or stamp(os.fstat(owned['source'])) != stamp(before)
                or stamp(os.stat(path.name,dir_fd=owned['directory'],follow_symlinks=False)) != stamp(before)):
            raise ValueError('observer_unavailable')
    except BaseException as error:
        primary = error
        raise
    finally:
        cleanup = None
        for key in ('source','directory'):
            fd = owned.pop(key, None)
            if fd is not None:
                try:
                    os.close(fd)
                except BaseException as error:
                    if cleanup is None:
                        cleanup = error
        if primary is None and cleanup is not None:
            raise cleanup
    module = types.ModuleType('selected_intake_mailer_alert_client')
    exec(compile(data,'<verified-intake-mailer-alert-client>','exec'),module.__dict__)
    return module


class AlertObserver:
    """Bounded positive-only callbacks; no dispatch, admission or mail authority."""
    def __init__(self, args):
        self.child, self.dirty, self.frames = None, False, 0
        try:
            deadline = time.monotonic() + 600
            module = alert_client(args.alert_client, args.alert_client_sha256)
            self.child = module.positive_only_context('intake_mailer',
                socket_path=args.alert_broker_socket, deadline=deadline)
        except Exception:
            self.fail()

    def fail(self):
        self.dirty = True
        if self.child is not None:
            self.child.dirty = True

    def emit(self, phase, **fields):
        try:
            if self.child is None or self.frames >= 16:
                self.fail(); return False
            self.frames += 1
            self.child.dirty |= self.dirty
            if not self.child.emit(phase, **fields):
                self.fail(); return False
            return True
        except BaseException as error:
            self.fail()
            if not isinstance(error, Exception):
                raise
            return False


def observe(observer, phase, *, decision=None, condition=None, branch=None, success=False):
    if observer is None:
        return
    flags = {'log_requested': bool(os.environ.get('ALERT_LOG'))}
    if branch is not None:
        flags[branch] = True
    if phase == 'terminal':
        flags['exit_success'] = success
    try:
        observer.emit(phase, decision=decision, condition=condition, flags=flags)
    except Exception:
        try:
            observer.fail()
        except Exception:
            pass


def observation_error(observer, condition):
    # Called while handling an original failure; observer cancellation must not
    # replace that exception or replay the business operation.
    if observer is not None:
        try:
            observer.fail()
            observe(observer, 'decision', decision='observation', condition=condition)
        except BaseException:
            pass


def terminal(observer, success, *, unwinding=False):
    if unwinding:
        try:
            observe(observer, 'terminal', success=False)
        except BaseException:
            pass
    else:
        observe(observer, 'terminal', success=success)


class Transport:
    def __init__(self, base, token):
        url = urllib.parse.urlsplit(base)
        if url.scheme != 'https' and not (url.scheme == 'http' and url.hostname in ('localhost', '127.0.0.1')):
            raise ValueError('invalid Hub origin')
        self.base = base.rstrip('/')
        self.token = token

    def get(self, path):
        request = urllib.request.Request(self.base + path, headers={'Authorization': 'Bearer ' + self.token})
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read(4 * 1024 * 1024))


def _iter_intake_history_events(transport, intake_id, observer=None, result=None):
    """Yield (seq, event) across bounded /history pages; mark incomplete on invalid cursor/page."""
    after = 0
    for _ in range(MAX_HISTORY_PAGES):
        query = urllib.parse.urlencode({'after': str(after), 'limit': '100'})
        try:
            page = transport.get('/api/intakes/' + intake_id + '/history?' + query)
        except Exception:
            if result is None:
                raise
            result['errors'] += 1
            observation_error(observer, 'mailer_api_error')
            return
        if not isinstance(page, dict) or 'next' not in page or not isinstance(page.get('events'), list):
            if result is not None:
                result['errors'] += 1
            observation_error(observer, 'mailer_scan_incomplete')
            return
        events = page['events']
        prev_seq = after
        for event in events:
            if not isinstance(event, dict):
                if result is not None:
                    result['errors'] += 1
                observation_error(observer, 'mailer_scan_incomplete')
                return
            seq = event.get('seq')
            if type(seq) is not int or seq <= prev_seq:
                if result is not None:
                    result['errors'] += 1
                observation_error(observer, 'mailer_scan_incomplete')
                return
            prev_seq = seq
        nxt = page['next']
        if nxt is not None:
            if type(nxt) is not int or not events or nxt != prev_seq:
                if result is not None:
                    result['errors'] += 1
                observation_error(observer, 'mailer_scan_incomplete')
                return
        for event in events:
            yield event['seq'], event
        if nxt is None:
            return
        after = nxt
    else:
        if result is not None:
            result['errors'] += 1
        observation_error(observer, 'mailer_scan_incomplete')


def pending_alerts(transport, observer=None, result=None):
    """Yield (key, intake, alert body, event time) for unresolved developer alerts."""
    for status in STATUSES:
        cursor = None
        for _ in range(MAX_PAGES):
            query = {'status': status, 'search': RECIPIENT, 'limit': '50'}
            if cursor:
                query['cursor'] = cursor
            page = transport.get('/api/intakes?' + urllib.parse.urlencode(query))
            for item in page.get('items') or []:
                intake_id = str(item.get('id', ''))
                if not intake_id or not all(c.isalnum() or c == '-' for c in intake_id):
                    continue
                context = transport.get('/api/intakes/' + intake_id + '/context')
                if (context.get('task') or {}).get('owner') != RECIPIENT:
                    continue  # already picked up by someone, or restarted
                for seq, event in _iter_intake_history_events(transport, intake_id, observer, result):
                    if event.get('kind') == 'developer_alert_raised':
                        yield intake_id + ':' + str(seq), item, event.get('body') or {}, event.get('at')
            cursor = page.get('next')
            if not cursor:
                break
        else:
            observation_error(observer, 'mailer_scan_incomplete')


def host_alerts(transport):
    """Yield (key, machine, alert) for hosts Hub2 reports running but disconnected."""
    page = transport.get('/api/fleet/routing/machines')
    for machine in page.get('machines') or []:
        alert = machine.get('host_alert') if isinstance(machine, dict) else None
        machine_id = str((machine or {}).get('machine_id', ''))
        if (not isinstance(alert, dict) or alert.get('kind') != 'host_disconnected'
                or machine.get('connected') is not False or not machine_id
                or not all(c.isalnum() or c in '-_.' for c in machine_id)):
            continue
        yield 'host:' + machine_id + ':' + str(alert.get('disconnected_since')), machine, alert


def engine_alerts(machines):
    """Yield (key, machine, entry) for engines Hub2 marked unhealthy on a host."""
    for machine in machines:
        machine_id = str((machine or {}).get('machine_id', '')) if isinstance(machine, dict) else ''
        if not machine_id or not all(c.isalnum() or c in '-_.' for c in machine_id):
            continue
        for entry in machine.get('unhealthy_engines') or []:
            if (not isinstance(entry, dict) or not isinstance(entry.get('engine'), str)
                    or not re.fullmatch(r'[a-z][a-z0-9_-]{0,39}', entry['engine'])
                    or type(entry.get('failed_at')) is not int):
                continue
            yield 'engine:' + machine_id + ':' + entry['engine'] + ':' + str(entry['failed_at']), machine, entry


def render_engine(machine, entry):
    stamp = datetime.datetime.fromtimestamp(entry['failed_at'] / 1000, datetime.timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    reason = entry.get('reason') if isinstance(entry.get('reason'), str) and re.fullmatch(r'[a-z_]{1,60}', entry['reason']) else 'unknown'
    session = entry.get('session_id') if isinstance(entry.get('session_id'), str) and re.fullmatch(r'[0-9a-f-]{1,40}', entry['session_id']) else 'unknown'
    detail = entry.get('detail') if isinstance(entry.get('detail'), str) and entry['detail'].strip() else ''
    detail_part = (' Detail: ' + ' '.join(detail.split())[:240] + '.') if detail else ''
    engine = entry.get('engine')
    if engine == 'claude':
        fix = ('Claude recovery uses the owner desktop, never a box browser: re-login from owner desktop Chrome, '
               'then on Hetzner run hub engines import-native --provider claude --label hub-claude (or resume the saved generation); '
               'do not start a new box-browser login. ')
    else:
        fix = 'Fix the engine login on the host (OpenCode: opencode auth login opencode --method device). '
    return ('Hub2 engine {engine} failed its auth/preflight check on {machine} at {stamp} ({reason}; session {session}).{detail_part} '
            'Hub gated it out of the picker on that host until a real health check passes, and repicks another engine for new starts and recoveries. '
            '{fix}'
            'Status: hub routing-machines.').format(engine=entry['engine'], machine=machine.get('machine_id'),
                                                     stamp=stamp, reason=reason, session=session, detail_part=detail_part,
                                                     fix=fix)


def render_host(machine, alert, now=None):
    since = alert.get('disconnected_since')
    stamp, minutes = '?', '?'
    if isinstance(since, int):
        stamp = datetime.datetime.fromtimestamp(since / 1000, datetime.timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
        minutes = str(max(0, int(((now if now is not None else datetime.datetime.now().timestamp() * 1000) - since) // 60000)))
    return ('Hub2 host {machine} is running but disconnected since {stamp} ({minutes} min; evidence: {evidence}). '
            'Sessions routed to it cannot start. On the host: check scheduled task AgentHub2Host and '
            '%LOCALAPPDATA%\\agent-hub2\\serve.log (Linux: journalctl --user -u agent-hub2-host); '
            'reinstall/update: hub host self-update. Status: hub routing-machines.').format(
        machine=machine.get('machine_id'), stamp=stamp, minutes=minutes,
        evidence=alert.get('evidence') or 'unknown')


def render(item, alert):
    depth = alert.get('depth')
    max_continuations = alert.get('max_continuations')
    if isinstance(depth, int) and isinstance(max_continuations, int) and depth > max_continuations:
        max_continuations = depth
    return ('Hub could not recover intake {id} ({project}): "{title}". Alert {kind} ({reason}) after '
            'session {session}; {depth} of {max} recovery sessions used. Status {status}. {cause}'
            'Inspect: hub intake context {id}; restart: hub intake start {id}.').format(
        cause=('Cause: ' + ' '.join(str(alert['cause']).split())[:1000] + '. ') if alert.get('cause') else '',
        id=item.get('id'), project=item.get('project'), title=str(item.get('title', ''))[:200],
        kind=alert.get('kind'), reason=alert.get('reason'), session=alert.get('session_id'),
        depth=depth, max=max_continuations, status=item.get('status'))


def recovery_groups(rows, cutoff):
    """Release complete five-minute windows aligned with the mailer timer."""
    groups = []
    windows = {}
    # History is ordered per intake, but the intake list spans many histories.
    for row in sorted(rows, key=lambda row: row[3] if type(row[3]) is int else 0):
        _, _, alert, at = row
        signature = tuple(alert.get(field, '') for field in ('kind', 'reason', 'cause', 'failure_reason'))
        if (type(at) is not int or not all(isinstance(part, str) for part in signature)
                or signature[0] not in BATCHABLE_RECOVERY_KINDS or not signature[1]
                or alert.get('blocker')):
            groups.append([row])
            continue
        if at >= cutoff:
            continue
        key = (at // RECOVERY_WINDOW_MS, signature)
        group = windows.get(key)
        if group is None:
            group = []
            windows[key] = group
            groups.append(group)
        group.append(row)
    return groups


def render_recovery_group(group):
    _, item, alert, _ = group[0]
    if len(group) == 1:
        return render(item, alert)
    ids = ', '.join(dict.fromkeys(row[1]['id'] for row in group))
    cause = ' '.join(alert.get('cause', '').split())[:1000]
    detail = f' Cause: {cause}.' if cause else ''
    return (f"Hub recovery alert {alert['kind']} ({alert['reason']}) across {len(group)} events."
            f"{detail} Affected intake IDs: {ids}. Inspect each with hub intake context <id>.")


def load_state(path):
    if not path.exists():
        return {'version': 1, 'sent': []}
    state = json.loads(path.read_text())
    if state.get('version') != 1 or not isinstance(state.get('sent'), list):
        raise ValueError('invalid recovery alert journal')
    return state


def save_state(path, state):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    state['sent'] = state['sent'][-MAX_SENT:]
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.recovery-alerts-')
    with os.fdopen(fd, 'w') as stream:
        json.dump(state, stream)
    os.replace(tmp, path)


def alert_rows(transport, result, observer=None, sent=frozenset()):
    # A running scan may observe events raised after it started. Keep those
    # events in Hub's history for the next scan to collect with their peers.
    now_ms = int(time.time() * 1000)
    cutoff = now_ms - now_ms % RECOVERY_WINDOW_MS
    rows = []
    try:
        rows.extend(pending_alerts(transport, observer, result))
    except Exception:
        # A failed later list/context request must not discard rows already read.
        result['errors'] += 1
        observation_error(observer, 'mailer_api_error')
    for group in recovery_groups(rows, cutoff):
        pending = []
        for row in group:
            if row[0] in sent:
                yield (row[0],), '', 'intake_recovery'
            else:
                pending.append(row)
        for offset in range(0, len(pending), MAX_RECOVERY_BATCH_EVENTS):
            batch = pending[offset:offset + MAX_RECOVERY_BATCH_EVENTS]
            try:
                message = render_recovery_group(batch)
            except BaseException:
                observation_error(observer, 'mailer_render_error')
                raise
            yield tuple(row[0] for row in batch), message, 'intake_recovery'
    try:
        machines = transport.get('/api/fleet/routing/machines').get('machines') or []
        hosts = list(host_alerts(types.SimpleNamespace(get=lambda _path: {'machines': machines})))
        engines = list(engine_alerts(machines))
    except Exception:  # Preserve prior intake deliveries and original partial failure.
        result['errors'] += 1
        observation_error(observer, 'mailer_api_error')
        return
    for key, machine, alert in hosts:
        try:
            message = render_host(machine, alert)
        except BaseException:
            observation_error(observer, 'mailer_render_error')
            raise
        yield (key,), message, 'host_disconnected'
    for key, machine, entry in engines:
        try:
            message = render_engine(machine, entry)
        except BaseException:
            observation_error(observer, 'mailer_render_error')
            raise
        yield (key,), message, 'engine_unhealthy'


def deliver(transport, state_path, helper, *, observer=None, _begun=False):
    success, unwinding = False, True
    stage = 'mailer_state_error'
    try:
        if not _begun:
            observe(observer, 'begin')
        state = load_state(state_path)
        sent = set(state['sent'])
        result = {'sent': 0, 'errors': 0}
        stage = None
        seen = False
        for keys, message, branch in alert_rows(transport, result, observer, sent):
            seen = True
            duplicate = all(key in sent for key in keys)
            observe(observer, 'decision', decision='alert_dedup' if duplicate else 'alert',
                    condition=branch, branch=branch)
            if duplicate:
                continue
            env = dict(os.environ, PRINCIPAL_ALERT_TO=RECIPIENT, PING_ALERT_MESSAGE=message)
            stage = 'mailer_helper_error'
            try:
                completed = subprocess.run([str(helper), message], env=env, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL, timeout=120, check=False)
            except subprocess.TimeoutExpired:
                stage = None
                observation_error(observer, 'mailer_helper_timeout')
                raise
            if completed.returncode:
                result['errors'] += 1
                observation_error(observer, 'mailer_helper_error')
                stage = None
                continue
            state['sent'].extend(keys)
            sent.update(keys)
            stage = 'mailer_journal_error'
            save_state(state_path, state)
            result['sent'] += 1
            stage = None
        success = result['errors'] == 0
        if success:
            observe(observer, 'decision', decision='observation',
                    condition=('mailer_scan_incomplete' if observer is not None and observer.dirty
                               else 'mailer_scan_complete' if seen else 'mailer_scan_empty'))
        else:
            observation_error(observer, 'mailer_scan_incomplete')
        unwinding = False
        return result
    except BaseException:
        if stage is not None:
            observation_error(observer, stage)
        elif observer is not None:
            try:
                observer.fail()
            except BaseException:
                pass
        raise
    finally:
        terminal(observer, success, unwinding=unwinding)


def main(argv=None, *, observer=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--base-url', default='https://hub.dtcdev.click')
    parser.add_argument('--cli-json', type=Path, required=True)
    parser.add_argument('--helper', type=Path, required=True)
    parser.add_argument('--state', type=Path,
                        default=Path.home() / '.local/state/hub-intake-recovery-alerts/sent.json')
    parser.add_argument('--alert-client', type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument('--alert-client-sha256', default=None, help=argparse.SUPPRESS)
    parser.add_argument('--alert-broker-socket', default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if observer is None and any(value is not None for value in
            (args.alert_client, args.alert_client_sha256, args.alert_broker_socket)):
        observer = AlertObserver(args)
    try:
        observe(observer, 'begin')
        token = json.loads(args.cli_json.read_text())['access_token']
        transport = Transport(args.base_url, token)
    except BaseException:
        observation_error(observer, 'mailer_input_error')
        terminal(observer, False, unwinding=True)
        raise
    result = deliver(transport, args.state, args.helper, observer=observer, _begun=True)
    print('intake recovery alerts: ' + json.dumps(result))
    return 1 if result['errors'] else 0


if __name__ == '__main__':
    sys.exit(main())
