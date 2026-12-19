#!/usr/bin/env python3
"""Maintain quota receipts and monitor staleness, with opt-in Hub/host health.

Only recognized CLI stderr diagnostics go to the publisher journal. Alerts
contain no command output or quota details. Only a validated successful
`hub quota publish` receipt advances publication times.
"""
import argparse
import hashlib
import types
import contextlib
import fcntl
import json
import math
import multiprocessing
import re
import urllib.error
import urllib.parse
import urllib.request
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time

ACCOUNTS = frozenset(('claude', 'codex', 'gemini', 'grok', 'copilot', 'shared-go', 'go-orin', 'zai-central', 'grokbot'))
RECIPIENT = 'dev@dtcdev.click'
MAX_STATE_BYTES = 65536
DEFAULT_STALE_SECONDS = 840  # 14m + independent 5m cadence + bounded sink < 20m


class Failure(Exception):
    pass


def alert_client(path, expected_sha):
    """One immutable selected companion, read/hash once; no cwd/PATH import."""
    if (not isinstance(path, Path) or not path.is_absolute() or '..' in path.parts
            or type(expected_sha) is not str or not re.fullmatch('[0-9a-f]{64}', expected_sha)):
        raise Failure('observer_unavailable')
    directory = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    source = None
    try:
        for part in path.parts[1:-1]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
            os.close(directory); directory = nxt
            info = os.fstat(directory)
            if info.st_uid not in (0,os.getuid()) or info.st_mode & 0o002:
                raise Failure('observer_unavailable')
        source = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
        before = os.fstat(source)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid not in (0,os.getuid())
                or before.st_nlink != 1 or before.st_mode & 0o022 or not 0 < before.st_size <= 65536):
            raise Failure('observer_unavailable')
        data = os.read(source,65537)
        stamp = lambda s:(s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)
        if (len(data) != before.st_size or hashlib.sha256(data).hexdigest() != expected_sha
                or stamp(os.fstat(source)) != stamp(before)
                or stamp(os.stat(path.name,dir_fd=directory,follow_symlinks=False)) != stamp(before)):
            raise Failure('observer_unavailable')
    finally:
        try:
            if source is not None:
                os.close(source)
        finally:
            os.close(directory)
    module = types.ModuleType('selected_quota_alert_client')
    exec(compile(data,'<verified-quota-alert-client>','exec'),module.__dict__)
    return module


class AlertObserver:
    """Best-effort source claims; negative ACK never gates original work."""
    def __init__(self, args, role):
        self.child, self.dirty = None, False
        try:
            # Existing unit budgets, not a deadline extension or admission gate.
            deadline = time.monotonic() + (45 if args.check else 135)
            module = alert_client(args.alert_client, args.alert_client_sha256)
            self.child = module.positive_only_context(role, socket_path=args.alert_broker_socket,
                                                      deadline=deadline)
        except Exception:
            self.fail()

    def fail(self):
        self.dirty = True
        if self.child is not None:
            self.child.dirty = True

    def emit(self, phase, **fields):
        try:
            if self.child is None:
                self.fail(); return False
            self.child.dirty |= self.dirty
            if not self.child.emit(phase, **fields):
                self.fail(); return False
            return True
        except BaseException as error:
            self.fail()
            if not isinstance(error, Exception):
                raise
            return False


def observe(observer, decision, condition, recipient='none'):
    if observer is not None:
        observer.emit('decision',decision=decision,condition=condition,recipient_class=recipient)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def now_ms():
    value = time.time()
    if not math.isfinite(value) or value <= 0:
        raise Failure('clock_invalid')
    return int(value * 1000)


def account_set(raw):
    values = raw.split(',')
    if not values or len(values) != len(set(values)) or any(value not in ACCOUNTS for value in values):
        raise argparse.ArgumentTypeError('expected unique known account labels separated by commas')
    return sorted(values)


def absolute_path(raw):
    path = Path(raw)
    if not path.is_absolute() or '\x00' in raw or any(ord(c) < 32 for c in raw):
        raise argparse.ArgumentTypeError('absolute path required')
    return path


def fsync_state_dir(parent, create=False):
    if not parent.is_absolute():
        raise Failure('state_directory_untrusted')
    fds = []
    try:
        fds.append(os.open('/', os.O_RDONLY | os.O_DIRECTORY))
        for part in parent.parts[1:]:
            try:
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fds[-1])
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, 0o700, dir_fd=fds[-1])
                except FileExistsError:
                    pass
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fds[-1])
            fds.append(next_fd)
        info = os.fstat(fds[-1])
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Failure('state_directory_untrusted')
        target_dev = info.st_dev
        for fd in reversed(fds):
            if os.fstat(fd).st_dev != target_dev:
                break
            os.fsync(fd)
    finally:
        for fd in reversed(fds):
            os.close(fd)


@contextlib.contextmanager
def locked(path, timeout=1):
    fsync_state_dir(path.parent, create=True)
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
    fd = os.open(str(path) + '.lock', flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1:
            raise Failure('state_lock_untrusted')
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Failure('state_lock_timeout') from None
                time.sleep(0.02)
        yield
    finally:
        os.close(fd)


def empty_state():
    return {'version': 1, 'accounts': {}, 'alerted': []}


def read_state(path, now):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return empty_state()
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > MAX_STATE_BYTES:
            raise Failure('state_invalid')
        with os.fdopen(fd, 'r', encoding='utf-8') as stream:
            fd = None
            data = json.load(stream, object_pairs_hook=unique_object)
    except (ValueError, UnicodeError, RecursionError):
        raise Failure('state_invalid') from None
    finally:
        if fd is not None:
            os.close(fd)
    if (not isinstance(data, dict) or set(data) != {'version', 'accounts', 'alerted'} or type(data['version']) is not int or data['version'] != 1
            or not isinstance(data['accounts'], dict) or not isinstance(data['alerted'], list)
            or any(not isinstance(a, str) for a in data['alerted']) or len(data['alerted']) != len(set(data['alerted']))):
        raise Failure('state_invalid')
    if any(not isinstance(account, str) or type(at) is not int or at <= 0 or at > now + 5000 for account, at in data['accounts'].items()):
        raise Failure('state_invalid')
    # Prune retired/removed accounts (e.g. codex-orin) without invalidating
    # valid timestamps or triggering false alerts for active accounts.
    data['accounts'] = {account: at for account, at in data['accounts'].items() if account in ACCOUNTS}
    data['alerted'] = [account for account in data['alerted'] if account in ACCOUNTS]
    return data


def write_state(path, data):
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(data, stream, sort_keys=True, separators=(',', ':'))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        fsync_state_dir(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def receipt(raw):
    if len(raw.encode()) > MAX_STATE_BYTES:
        raise Failure('result_invalid')
    try:
        result = json.loads(raw, object_pairs_hook=unique_object)
    except ValueError:
        raise Failure('result_invalid') from None
    if not isinstance(result, dict) or set(result) != {'published', 'skipped'}:
        raise Failure('result_invalid')
    published, skipped = result['published'], result['skipped']
    if (not isinstance(published, list) or not published or not all(isinstance(a, str) and a in ACCOUNTS for a in published)
            or len(published) != len(set(published)) or not isinstance(skipped, dict)
            or any(a not in ACCOUNTS or not isinstance(reason, str) for a, reason in skipped.items())
            or set(published).intersection(skipped)):
        raise Failure('result_invalid')
    return published, skipped


SKIP_REASON = re.compile(r'quota_[a-z_]{1,40}')


def skipped_reasons(expected, published, skipped):
    """Fixed slugs for every expected account the receipt did not publish.

    Only `quota_*` slugs from the CLI pass through; anything else (provider or
    credential text) is replaced, and an account absent from both lists is
    reported as `not_reported`."""
    reasons = {}
    for account in sorted(set(expected).difference(published)):
        reason = skipped.get(account)
        if reason is None:
            reasons[account] = 'not_reported'
        elif isinstance(reason, str) and SKIP_REASON.fullmatch(reason):
            reasons[account] = reason
        else:
            reasons[account] = 'unreported_reason'
    return reasons


NO_PUBLISH_MARKER = 'quse reported no measured quota window for any account: '


def failed_skips(expected, text):
    """Safe per-account reasons when the CLI published nothing; {} if unparseable."""
    index = text.find(NO_PUBLISH_MARKER)
    if index < 0 or len(text) > MAX_STATE_BYTES:
        return {}
    try:
        skipped, _ = json.JSONDecoder().raw_decode(text[index + len(NO_PUBLISH_MARKER):])
    except ValueError:
        return {}
    if not isinstance(skipped, dict):
        return {}
    skipped = {a: r for a, r in skipped.items() if a in ACCOUNTS}
    return skipped_reasons(expected, [], skipped)


# Intake errors can include arbitrary server detail after the slug. Keep only
# statuses and error codes known to the quota publication path.
QUOTA_HTTP_ERRORS = frozenset((
    'forbidden', 'unauthorized', 'invalid_token', 'invalid_quota_evidence',
    'stale_quota_evidence', 'invalid_account', 'zai_central_account_required',
    'provider_change_requires_new_account', 'not_found', 'internal_error',
    'request_failed',
))


def log_cli_failure(result, skipped):
    prefix = 'Hub quota operation failed: '
    stderr = result.stderr[:MAX_STATE_BYTES]
    http = re.match(re.escape(prefix) + r'Intake HTTP ([45][0-9]{2}): ([a-z_]+);', stderr)
    quse = re.match(re.escape(prefix) + r'(quse (?:exited [0-9]{1,3}|'
                    r'failed: (?:FileNotFoundError|TimeoutExpired|PermissionError)|'
                    r'returned (?:invalid JSON|an unexpected shape)));', stderr)
    if http and http[2] in QUOTA_HTTP_ERRORS:
        diagnostic = f'Intake HTTP {http[1]}: {http[2]}'
    elif quse:
        diagnostic = quse[1]
    elif skipped:
        diagnostic = 'quse reported no measured quota window for any account'
    else:
        diagnostic = 'unrecognized CLI stderr'
    print(f'hub quota publish exited {result.returncode}: {diagnostic}', file=sys.stderr)


def publish(args, observer=None):
    # The subprocess does not own the state lock: an independent monitor remains
    # runnable if the publisher is blocked, killed or otherwise stopped.
    started = now_ms()
    try:
        # No observer channel/identity reaches the Hub/provider subprocess.
        env = {k: v for k, v in os.environ.items() if not k.startswith('HUB_ALERT_')}
        result = subprocess.run([str(args.hub), 'quota', 'publish'], capture_output=True, text=True, timeout=args.publish_timeout, env=env)
    except subprocess.TimeoutExpired:
        raise Failure('cli_timeout') from None
    except UnicodeError:
        raise Failure('result_invalid') from None
    except OSError:
        raise Failure('cli_unavailable') from None
    if result.returncode:
        failure = Failure('cli_failed')
        failure.skipped = failed_skips(args.accounts, result.stdout + '\n' + result.stderr)
        log_cli_failure(result, failure.skipped)
        raise failure
    published, skipped = receipt(result.stdout)
    with locked(args.state):
        current = now_ms()
        if current < started:
            raise Failure('clock_regressed')
        data = read_state(args.state, current)
        observe(observer, 'observation', 'quota_publication')
        for account in published:
            # Use invocation time: a slow or overlapping publisher cannot make
            # old evidence appear newer than it was, nor overwrite a newer receipt.
            data['accounts'][account] = max(data['accounts'].get(account, 0), started)
        retained_alerted = [account for account in data['alerted']
                            if account not in published or current - data['accounts'][account] > args.stale_seconds * 1000]
        if set(data['alerted']).difference(retained_alerted):
            observe(observer, 'recovery', 'quota_stale')
        data['alerted'] = retained_alerted
        write_state(args.state, data)
    # "published" means every expected account was published; otherwise name
    # each skipped account and the CLI's fixed reason slug.
    missing = skipped_reasons(args.accounts, published, skipped)
    if missing:
        return {'status': 'partial', 'accounts': sorted(published), 'skipped': missing}
    return {'status': 'published', 'accounts': sorted(published)}


def alert(args, accounts=(), message=None):
    message = message or 'quota_stale accounts=' + ','.join(sorted(accounts)) + '; inspect the maintained quota publisher.'
    env = {key: value for key, value in os.environ.items()
           if not any(word in key.upper() for word in ('TOKEN', 'SECRET', 'PASSWORD', 'CREDENTIAL', 'API_KEY', 'QUSE', 'HUB'))}
    env.update(PRINCIPAL_ALERT_TO=RECIPIENT, ALERT_TO=RECIPIENT, PING_ALERT_MESSAGE=message)
    try:
        result = subprocess.run([str(args.alert_command), message], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=args.alert_timeout)
        return result.returncode == 0
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return False


def check(args, observer=None):
    with locked(args.state):
        now = now_ms()
        try:
            data = read_state(args.state, now)
        except (Failure, OSError):
            data = empty_state()  # corrupt data proves no account fresh
        stale = {account for account in args.accounts if account not in data['accounts'] or now - data['accounts'][account] > args.stale_seconds * 1000}
        # Count the actual logical condition BEFORE incident dedupe or SMTP.
        decision = ('alert' if stale.difference(data['alerted']) else 'alert_dedup') if stale else ('recovery' if data['alerted'] else 'observation')
        observe(observer, decision, 'quota_stale' if stale else 'quota_fresh',
                'dev' if stale else 'none')
        # Recovery resets incident dedupe. Publication itself never marks an alert sent.
        data['alerted'] = sorted(set(data['alerted']).intersection(stale))
        unsent = stale.difference(data['alerted'])
        delivered = not unsent or alert(args, unsent)
        if unsent and delivered:
            data['alerted'] = sorted(set(data['alerted']).union(unsent))
        write_state(args.state, data)
    return {'status': 'quota_stale' if stale else 'fresh', 'accounts': sorted(stale), 'alert_sent': bool(unsent and delivered),
            'sink_failed': not delivered}


# The child alone loads the enrolled MACHINE credential. The parent receives
# only fixed slugs, never response/config/exception text. Killing this owned
# child bounds DNS, TLS and slow-drip reads as well as socket connection time.
HEALTH_REASONS = frozenset(('ok', 'config_invalid', 'origin_invalid', 'auth_expired',
    'http_rejected', 'response_invalid', 'not_ok', 'identity_mismatch',
    'disconnected', 'transport_failed', 'deadline', 'probe_failed'))
HEALTH_STAGES = frozenset(('config', 'public', 'host', 'probe'))


def private_json(path):
    # Walk from / with O_NOFOLLOW: a safe leaf behind a symlink is unsafe too.
    directory = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = next_fd
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > MAX_STATE_BYTES):
                raise Failure('config_invalid')
            with os.fdopen(fd, 'rb') as stream:
                fd = None
                raw = stream.read(MAX_STATE_BYTES + 1)
            if len(raw) > MAX_STATE_BYTES:
                raise Failure('config_invalid')
            try:
                value = json.loads(raw, object_pairs_hook=unique_object)
            except (ValueError, UnicodeError, RecursionError):
                raise Failure('config_invalid') from None
            if not isinstance(value, dict):
                raise Failure('config_invalid')
            return value
        finally:
            if fd is not None:
                os.close(fd)
    finally:
        os.close(directory)


def health_origin(raw, offline):
    if (not isinstance(raw, str) or len(raw) > 2048
            or not re.fullmatch(r'[!-~]+', raw) or any(c in raw for c in ('\\', '%', '?', '#'))):
        raise Failure('origin_invalid')
    try:
        url = urllib.parse.urlsplit(raw)
        port = url.port
        if (not url.hostname or url.username is not None or url.password is not None
                or url.path not in ('', '/') or (port is not None and not 1 <= port <= 65535)):
            raise ValueError()
        host = url.hostname
        label = r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?'
        if not (re.fullmatch(label + r'(?:\.' + label + r')*', host) or host == '::1'):
            raise ValueError()
        authority = ('[' + host + ']' if ':' in host else host) + (':' + str(port) if port is not None else '')
        if url.netloc.lower() != authority:
            raise ValueError()
        if url.scheme != 'https' and not (offline and url.scheme == 'http' and host in ('127.0.0.1', '::1')):
            raise ValueError()
    except ValueError:
        raise Failure('origin_invalid') from None
    return raw.rstrip('/')


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def health_get(opener, origin, path, token=None):
    headers = {'Accept': 'application/json', 'Accept-Encoding': 'identity'}
    if token is not None:
        headers['Authorization'] = 'Bearer ' + token
    request = urllib.request.Request(origin + path, headers=headers, method='GET')
    try:
        with opener.open(request, timeout=3) as response:
            if not 200 <= response.status < 300 or response.geturl() != origin + path:
                raise Failure('http_rejected')
            if response.headers.get_content_type() != 'application/json' or response.headers.get('Content-Encoding', 'identity') != 'identity':
                raise Failure('response_invalid')
            raw = response.read(MAX_STATE_BYTES + 1)
        if len(raw) > MAX_STATE_BYTES:
            raise Failure('response_invalid')
        body = json.loads(raw, object_pairs_hook=unique_object)
        if not isinstance(body, dict):
            raise Failure('response_invalid')
        return body
    except urllib.error.HTTPError:
        raise Failure('http_rejected') from None
    except (ValueError, UnicodeError, RecursionError):
        raise Failure('response_invalid') from None
    except (OSError, urllib.error.URLError):
        raise Failure('transport_failed') from None


def health_probe(pipe, config_path, offline):
    stage = 'config'
    try:
        try:
            config = private_json(config_path)
        except (OSError, ValueError, UnicodeError):
            raise Failure('config_invalid') from None
        origin = health_origin(config.get('server'), offline)
        machine, token = config.get('machine_id'), config.get('token')
        if (not isinstance(machine, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', machine)
                or not isinstance(token, str) or not re.fullmatch(r'[!-~]{1,8192}', token)):
            raise Failure('config_invalid')
        expires = config.get('expires_at')
        if expires is not None and (type(expires) not in (int, float) or not math.isfinite(expires) or expires <= time.time()):
            raise Failure('auth_expired')
        # Explicitly disable all environment proxies. Redirects are never followed,
        # including same-origin redirects, and public health never gets a token.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        stage = 'public'
        public = health_get(opener, origin, '/health')
        if public.get('ok') is not True or public.get('status') == 'bootstrap':
            raise Failure('not_ok')
        stage = 'host'
        body = health_get(opener, origin, '/api/fleet/routing/self', token)
        if body.get('machine_id') != machine:
            raise Failure('identity_mismatch')
        if body.get('connected') is not True:
            raise Failure('disconnected')
        pipe.send((stage, 'ok'))
    except Failure as error:
        pipe.send((stage, str(error) if str(error) in HEALTH_REASONS else 'probe_failed'))
    except Exception:
        pipe.send((stage, 'probe_failed'))
    finally:
        pipe.close()


def sample_health(args):
    context = multiprocessing.get_context('fork')
    reader, writer = context.Pipe(duplex=False)
    child = context.Process(target=health_probe, args=(writer, args.health_config, args.health_offline_loopback))
    deadline = time.monotonic() + args.health_timeout
    try:
        child.start()
        writer.close()
        child.join(max(0, deadline - time.monotonic()))
        if child.is_alive():
            return {'stage': 'probe', 'reason': 'deadline', 'healthy': False}
        try:
            stage, reason = reader.recv() if reader.poll() else ('probe', 'probe_failed')
        except (EOFError, ValueError, TypeError):
            stage, reason = 'probe', 'probe_failed'
        if stage not in HEALTH_STAGES or reason not in HEALTH_REASONS:
            stage, reason = 'probe', 'probe_failed'
        return {'stage': stage, 'reason': reason, 'healthy': reason == 'ok'}
    finally:
        if child.pid is not None:
            if child.is_alive():
                child.kill()
            child.join()
            child.close()
        writer.close()
        reader.close()


def check_health(args, observer=None):
    try:
        started = now_ms()
        # Serialize sample + transition + sink so overlapping/older invocations
        # cannot deliver a stale incident after a later recovery. Lock is bounded.
        with locked(args.health_state):
            sample = sample_health(args)
            try:
                data = private_json(args.health_state)
            except FileNotFoundError:
                data = {'version': 1, 'last_sample': 0, 'failures': 0, 'alerted': False}
            except (ValueError, UnicodeError, RecursionError):
                raise Failure('state_invalid') from None
            if (set(data) != {'version', 'last_sample', 'failures', 'alerted'}
                    or type(data['version']) is not int or data['version'] != 1
                    or type(data['last_sample']) is not int or data['last_sample'] < 0
                    or type(data['failures']) is not int or not 0 <= data['failures'] <= 2
                    or type(data['alerted']) is not bool
                    or (data['alerted'] and data['failures'] != 2)):
                raise Failure('state_invalid')
            if started <= data['last_sample']:
                raise Failure('clock_regressed')
            prior_alerted = data['alerted']
            data['last_sample'] = started
            data['failures'] = 0 if sample['healthy'] else min(2, data['failures'] + 1)
            if sample['healthy']:
                data['alerted'] = False
            decision = ('recovery' if prior_alerted else 'observation') if sample['healthy'] else (
                ('alert_dedup' if data['alerted'] else 'alert') if data['failures'] == 2 else 'observation')
            observe(observer, decision, 'health_critical',
                    'dev' if decision in ('alert', 'alert_dedup') else 'none')
            # Persist failure evidence before invoking the renderer. Sink failure
            # or process death leaves a retryable unsent incident.
            write_state(args.health_state, data)
            unsent = data['failures'] == 2 and not data['alerted']
            delivered = not unsent or alert(args, message='health_critical stage=' + sample['stage'] +
                ' reason=' + sample['reason'] + '; inspect Hub public health and the enrolled host daemon.')
            if unsent and delivered:
                data['alerted'] = True
                write_state(args.health_state, data)
            return {**sample, 'status': 'healthy' if sample['healthy'] else 'health_failed',
                    'failures': data['failures'], 'alert_sent': bool(unsent and delivered), 'sink_failed': not delivered}
    except (Failure, OSError):
        if observer is not None:
            observer.fail()
        observe(observer, 'observation', 'error')
        # Unsafe/unavailable durable state cannot prove recovery or dedupe.
        return {'status': 'health_unknown', 'healthy': False, 'stage': 'state',
                'reason': 'state_unavailable', 'alert_sent': False, 'sink_failed': False}


def main(argv=None, *, _managed_observer=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='independent staleness monitor; never invokes hub/quse')
    parser.add_argument('--alert-client', type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument('--alert-client-sha256', default=None, help=argparse.SUPPRESS)
    parser.add_argument('--alert-broker-socket', default=None, help=argparse.SUPPRESS)
    parser.add_argument('--accounts', type=account_set, default=sorted(ACCOUNTS), help='expected account labels, comma separated (default all known labels)')
    parser.add_argument('--state', type=absolute_path, default=Path.home() / '.local/state/agent-hub-quota-publisher/state.json')
    parser.add_argument('--hub', type=absolute_path, default=Path.home() / '.local/bin/hub')
    parser.add_argument('--alert-command', type=absolute_path, default=Path.home() / '.local/bin/principal-alert.sh')
    parser.add_argument('--stale-seconds', type=int, default=DEFAULT_STALE_SECONDS, help='1..900; default840 leaves delivery allowance within20min drill')
    parser.add_argument('--publish-timeout', type=int, default=120)
    parser.add_argument('--alert-timeout', type=int, default=30)
    parser.add_argument('--health-check', action='store_true', help='opt-in public and own enrolled host health; requires --check')
    parser.add_argument('--health-config', type=absolute_path, default=Path.home() / '.config/agent-hub/v2.json')
    parser.add_argument('--health-state', type=absolute_path, default=Path.home() / '.local/state/agent-hub-health-monitor/state.json')
    parser.add_argument('--health-timeout', type=int, default=8, help='1..8 seconds total child wall budget including DNS and reads')
    parser.add_argument('--health-offline-loopback', action='store_true', help='allow literal loopback HTTP for explicit offline fixtures')
    args = parser.parse_args(argv)
    if not 1 <= args.health_timeout <= 8 or (args.health_check and not args.check):
        parser.error('health requires --check and timeout1..8 seconds')
    if args.health_check and args.health_state == args.state:
        parser.error('health state must be separate from quota state')
    if args.health_check and args.alert_timeout > 8:
        parser.error('health monitor requires alert timeout1..8 seconds to retain 45s service budget')
    if not 1 <= args.stale_seconds <= 900 or not 1 <= args.publish_timeout <= 120 or not 1 <= args.alert_timeout <= 30:
        parser.error('bounds: stale1..900, publish timeout1..120, alert timeout1..30 seconds')
    role = 'quota_monitor' if args.check else 'quota_publish'
    observer = _managed_observer if _managed_observer is not None else AlertObserver(args, role)
    observer.emit('begin')
    try:
        health = check_health(args, observer) if args.health_check else None
        try:
            result = check(args, observer) if args.check else publish(args, observer)
        except (Failure, OSError) as error:
            # Only the publisher logs allowlisted CLI diagnostics.
            observer.fail()
            if args.check:
                observe(observer, 'alert', 'quota_stale', 'dev')
                delivered = alert(args, args.accounts)
                result = {'status': 'quota_stale', 'accounts': args.accounts, 'reason': 'state_unavailable',
                          'alert_sent': delivered, 'sink_failed': not delivered}
            else:
                slug = str(error) if isinstance(error, Failure) else 'operation_failed'
                result = {'status': 'publish_failed', 'reason': slug if slug in {
                    'clock_invalid', 'clock_regressed', 'state_invalid', 'state_directory_untrusted',
                    'state_lock_untrusted', 'result_invalid', 'cli_timeout', 'cli_unavailable', 'cli_failed'} else 'operation_failed'}
                if getattr(error, 'skipped', None):
                    result['skipped'] = error.skipped
        if health is not None:
            result['health'] = health
            if health['sink_failed']:
                result['sink_failed'] = True
        print(json.dumps(result, sort_keys=True))
        if health is not None and (not health['healthy'] or health['sink_failed']):
            return 3 if result.get('sink_failed') else 2
        if result['status'] in ('fresh', 'published', 'partial'):
            return 0
        return 3 if result.get('sink_failed') else 2 if result['status'] == 'quota_stale' else 1
    except BaseException:
        observer.fail()
        raise
    finally:
        if _managed_observer is not None and sys.exc_info()[0] is not None:
            try:
                observer.emit('terminal')
            except BaseException:
                pass  # Preserve original managed business/control exception.
        else:
            observer.emit('terminal')


if __name__ == '__main__':
    sys.exit(main())
