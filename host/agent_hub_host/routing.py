"""Small stdlib client for approved, capability-routed tasks."""
import json
import base64
import os
import re
import uuid
from pathlib import Path
from urllib.parse import quote
from . import api, bus

# Matches the Hub2 server bound (hub2/src/intake-relations.ts ARTIFACT_MAX_BYTES): 6 MiB keeps the
# base64 download under the CLI's 10 MiB response cap; full-page screenshots fit.
ARTIFACT_MAX_BYTES = 6 * 1024 * 1024
ARTIFACT_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}')
PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'


class ArtifactCheckError(ValueError):
    """A local PNG check failed; the message names the check and never echoes file contents."""
    def __init__(self, check, detail):
        self.check = check
        super().__init__(f'PNG rejected ({check} check): {detail}')


def read_png(path):
    """Read a local PNG for upload, naming the exact failed check."""
    import stat
    source = Path(path)
    try:
        info = os.lstat(source)
    except FileNotFoundError:
        raise ArtifactCheckError('exists', 'file not found') from None
    except OSError:
        raise ArtifactCheckError('readable', 'file metadata is unreadable') from None
    if stat.S_ISLNK(info.st_mode):
        raise ArtifactCheckError('symlink', 'path is a symbolic link; pass the real file')
    if not stat.S_ISREG(info.st_mode):
        raise ArtifactCheckError('regular-file', 'path is not a regular file')
    if info.st_size == 0:
        raise ArtifactCheckError('size', 'file is empty')
    if info.st_size > ARTIFACT_MAX_BYTES:
        raise ArtifactCheckError('size', f'{info.st_size} bytes exceeds the {ARTIFACT_MAX_BYTES}-byte (6 MiB) limit')
    try:
        fd = os.open(source, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        with os.fdopen(fd, 'rb') as stream:
            data = stream.read(ARTIFACT_MAX_BYTES + 1)
    except PermissionError:
        raise ArtifactCheckError('readable', 'permission denied') from None
    except OSError:
        raise ArtifactCheckError('readable', 'file is unreadable') from None
    if len(data) > ARTIFACT_MAX_BYTES:
        raise ArtifactCheckError('size', f'file grew past the {ARTIFACT_MAX_BYTES}-byte (6 MiB) limit while reading')
    if not data.startswith(PNG_SIGNATURE) or data[12:16] != b'IHDR':
        raise ArtifactCheckError('type', 'not a PNG (missing PNG signature/IHDR header)')
    return data


def add_commands(sub):
    submit = sub.add_parser('submit', help='Submit one approved action or a batch to the task queue')
    submit.add_argument('--needs', default='', help='Comma-separated capabilities, e.g. browser:orin,phone-sms')
    submit.add_argument('--prompt-file')
    submit.add_argument('--approved-action-file', help='Exact authorized action; defaults to the self-contained prompt')
    submit.add_argument('--batch-file', help='JSON list of {prompt, approved_action}; all tasks share --needs')
    submit.add_argument('--workspace', default='tasks')
    submit.add_argument('--tier', help='deep/daily/quick or an alias; default daily')
    submit.add_argument('--model', help='Configured model alias or exact model id')
    submit.add_argument('--difficulty', choices=['hard','normal','concrete'])
    submit.add_argument('--runner', dest='preferred_runner')
    submit.add_argument('--machine', dest='preferred_machine')
    submit.add_argument('--key', help='Reuse this idempotency key for safe retries')
    sub.add_parser('device-pending', help='List pending host/agent device approvals (admin)')
    sub.add_parser('routing-machines', help='List capability advertisements, model routes and host health')
    goal = sub.add_parser('host-goal', help='Operator: set or inspect durable host bring-up state')
    goal.add_argument('--machine', required=True)
    goal.add_argument('--sha', help='Desired full main release SHA (omit to inspect)')
    goal.add_argument('--engine', action='append', default=[], help='Managed engine bundle label (repeatable)')
    goal.add_argument('--workspace', help='Workspace advertised by this host for verification sessions')
    goal.add_argument('--retry', action='store_true', help='Start a new verification generation after fixing a failed attempt')
    policy = sub.add_parser('model-policy', help='Show routing policy or save Grok preference (global policy keeps routing disabled)')
    policy.add_argument('provider', nargs='?', choices=['grok'])
    policy.add_argument('action', nargs='?', choices=['set'])
    policy.add_argument('mode', nargs='?', choices=['minimal', 'disabled', 'normal'])
    policy.add_argument('--reason')
    policy.add_argument('--json', action='store_true')
    release = sub.add_parser('host-release', help='Operator: pin the exact main commit a checkout-installed host updates itself to')
    release.add_argument('--machine', required=True, help='Machine id')
    target = release.add_mutually_exclusive_group(required=True)
    target.add_argument('--sha', help='Full 40-hex commit on origin/main')
    target.add_argument('--clear', action='store_true', help='Remove the pin; the host stays on its current commit')
    release = sub.add_parser('launcher-release', help='Operator: pin the exact main commit a checkout-installed launcher updates itself to')
    release.add_argument('--machine', required=True, help='Machine id')
    target = release.add_mutually_exclusive_group(required=True)
    target.add_argument('--sha', help='Full 40-hex commit on origin/main')
    target.add_argument('--clear', action='store_true', help='Remove the pin; the host stays on its current commit')
    sub.add_parser('jobs', help='List this client’s most recent 100 jobs')
    job = sub.add_parser('job', help='Get a job’s status, redacted report and artifacts')
    job.add_argument('id')
    upload = sub.add_parser('task-artifact', help='Attach, replace, or delete a reviewed, sanitized PNG (max 6 MiB) on an intake')
    upload.add_argument('id')
    upload.add_argument('--name', required=True)
    upload.add_argument('--file', help='Path to the PNG file to attach or replace')
    upload.add_argument('--sanitized', action='store_true', help='Confirm pixels and metadata contain no secrets')
    upload.add_argument('--replace', action='store_true', help='Replace an existing artifact with the same name')
    upload.add_argument('--delete', action='store_true', help='Delete an existing artifact with this name')
    download = sub.add_parser('artifact', help='Download an intake PNG to a new private file')
    download.add_argument('id')
    download.add_argument('name')
    download.add_argument('--output', required=True)
    result = sub.add_parser('task-result', help='Host-only: report progress or final result for a routed task')
    result.add_argument('id')
    result.add_argument('--status', required=True, choices=['running', 'waiting-on-human', 'stuck', 'done', 'failed'])
    result.add_argument('--report-file', required=True)
    result.add_argument('--artifacts-file', help='JSON list of {name,text}; sanitized text only')
    result.add_argument('--confirmed-exit', action='store_true')


def read_text(path):
    p = Path(path)
    if p.stat().st_size > 24000:
        raise ValueError('Input exceeds task size limit')
    return p.read_text(encoding='utf-8')


def execute(args):
    if args.cmd == 'host-goal':
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', args.machine):
            raise ValueError('Invalid machine id')
        path = '/api/fleet/routing/host-goal/' + quote(args.machine, safe='')
        if args.sha is None:
            if args.engine or args.workspace or args.retry:
                raise ValueError('Setting a goal requires --sha, --engine and --workspace')
            return bus._do_request('GET', path)
        if not re.fullmatch(r'[0-9a-fA-F]{40}', args.sha) or not args.engine or not args.workspace:
            raise ValueError('Setting a goal requires full --sha, --engine and --workspace')
        payload = {'sha': args.sha.lower(), 'engines': args.engine, 'workspace': args.workspace}
        if args.retry:
            payload['retry'] = True
        return bus._do_request('PUT', path, payload)
    if args.cmd == 'submit':
        payload = {'needs': [n.strip() for n in args.needs.split(',') if n.strip()], 'workspace': args.workspace,
                   'idempotency_key': args.key or str(uuid.uuid4())}
        if args.batch_file:
            if args.prompt_file or args.approved_action_file:
                raise ValueError('Choose prompt or batch')
            payload['tasks'] = json.loads(read_text(args.batch_file))
        else:
            if not args.prompt_file:
                raise ValueError('A self-contained prompt file is required')
            payload['prompt'] = read_text(args.prompt_file)
            payload['approved_action'] = read_text(args.approved_action_file) if args.approved_action_file else payload['prompt']
        for key in ('preferred_machine', 'preferred_runner', 'tier', 'model', 'difficulty'):
            if getattr(args, key):
                payload[key] = getattr(args, key)
        return bus._do_request('POST', '/api/fleet/tasks', payload)
    if args.cmd == 'model-policy' and args.provider:
        path = '/api/fleet/routing/policy/grok'
        if args.action == 'set':
            if not args.mode or not args.reason or not args.reason.strip():
                raise ValueError('Setting Grok policy requires mode and --reason TEXT')
            return bus._do_request('POST', path, {'mode': args.mode, 'reason': args.reason})
        if args.mode or args.reason:
            raise ValueError('Use grok set MODE --reason TEXT')
        return bus._do_request('GET', path)
    if args.cmd == 'model-policy' and (args.action or args.mode or args.reason):
        raise ValueError('Use model-policy grok set MODE --reason TEXT')
    if args.cmd == 'device-pending':
        return bus._do_request('GET', '/api/device/pending')
    if args.cmd in ('routing-machines', 'model-policy'):
        return api.replay_get(lambda: bus._do_request('GET', '/api/fleet/routing/' + ('machines' if args.cmd == 'routing-machines' else 'policy')))
    if args.cmd == 'host-release':
        return host_release(args)
    if args.cmd == 'launcher-release':
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', args.machine):
            raise ValueError('Invalid machine id')
        if args.sha is not None and not re.fullmatch(r'[0-9a-fA-F]{40}', args.sha):
            raise ValueError('A full 40-hex commit is required')
        return bus._do_request('PUT', '/api/fleet/routing/' + args.cmd + '/' + quote(args.machine, safe=''),
                               {'sha': None if args.clear else args.sha.lower()})
    if args.cmd == 'jobs':
        return bus._do_request('GET', '/api/fleet/tasks')
    if args.cmd in ('task-artifact', 'artifact'):
        return intake_artifact(args)
    if not re.fullmatch(r'[a-f0-9-]{36}', args.id):
        raise ValueError('Invalid job id')
    path = '/api/fleet/tasks/' + quote(args.id, safe='')
    if args.cmd == 'job':
        return bus._do_request('GET', path)
    payload = {'status': args.status, 'report': read_text(args.report_file),
               'artifacts': json.loads(read_text(args.artifacts_file)) if args.artifacts_file else [],
               'confirmed_exit': args.confirmed_exit}
    return bus._do_request('POST', path + '/result', payload)


HOST_RELEASE_DEPLOY_PATH = (
    "the 'Hub 2 production' workflow (.github/workflows/deploy.yml) publishes it automatically after "
    "green CI on a main push and triggers the Hetzner host updater; to roll out now: "
    "gh workflow run deploy.yml --ref main -f dry_run=false")


def _hub_base_url():
    from . import config
    base = os.environ.get('HUB_URL') or os.environ.get('HUB_BASE_URL') or config.load_config().get('base_url')
    if not base:
        raise ValueError('Not logged in. Base URL not configured.')
    return base.rstrip('/')


def host_release(args):
    """Hub2 has no per-machine host pin (the Hub1 PUT route answers 404).

    Hub2 hosts follow the published /cli/host-release.json. Report where the
    requested commit stands in that rollout, or name exactly why it is not live.
    """
    from .api import check_url, safe_http_json
    from .session_control import SessionInputError, diagnostic
    import urllib.request
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', args.machine):
        raise ValueError('Invalid machine id')
    base = _hub_base_url()
    check_url(base)
    manifest_url = base + '/cli/host-release.json'
    if args.clear:
        raise SessionInputError(
            'not_supported_on_hub2; Hub2 has no per-machine host-release pin to clear: '
            f'{args.machine} follows {manifest_url}')
    if not re.fullmatch(r'[0-9a-fA-F]{40}', args.sha):
        raise ValueError('A full 40-hex commit is required')
    sha = args.sha.lower()
    try:
        manifest = safe_http_json(urllib.request.Request(manifest_url, method='GET'))
    except Exception as exc:
        raise SessionInputError(
            f'host_release_manifest_unavailable; could not read {manifest_url}: {diagnostic(exc)}') from None
    published = manifest.get('host_version') if isinstance(manifest, dict) else None
    if not isinstance(published, str) or not re.fullmatch(r'[0-9a-f]{40}', published):
        raise SessionInputError(f'host_release_manifest_invalid; {manifest_url} has no 40-hex host_version')
    if published != sha:
        raise SessionInputError(
            f'host_release_not_published; Hub2 has no per-machine pin (the Hub1 route is gone, hence 404): '
            f'{args.machine} follows {manifest_url}, which publishes {published} not {sha} '
            f'(no action if {published[:12]} already contains {sha[:12]}); {HOST_RELEASE_DEPLOY_PATH}')
    result = {'machine': args.machine, 'requested_sha': sha, 'published_host_version': published,
              'machine_host_version': None, 'connected': None}
    try:
        machines = bus._do_request('GET', '/api/fleet/routing/machines').get('machines') or []
        entry = next((m for m in machines if isinstance(m, dict)
                      and (m.get('machine_id') == args.machine or m.get('id') == args.machine)), None)
    except Exception as exc:
        entry, result['machine_view_error'] = None, diagnostic(exc)
    if entry is not None:
        result['machine_host_version'] = entry.get('host_version')
        result['connected'] = entry.get('connected')
    elif 'machine_view_error' not in result:
        result['machine_view_error'] = 'machine_not_listed'
    if result['machine_host_version'] == sha:
        result['state'] = 'current'
    elif result['machine_host_version'] is None:
        result['state'] = 'published'
    else:
        result['state'] = 'published_pending_host_update'
        result['next_step'] = ('the host updater timer adopts it within its batching window; '
                               'run systemctl --user start agent-hub2-host-update.service on the host to adopt now')
    return result


def intake_artifact(args):
    """Intake PNG artifacts (Hub2 /api/intake/tasks/<id>/artifacts)."""
    from . import intake
    task_id = intake.safe_id(args.id)
    if not ARTIFACT_NAME.fullmatch(args.name):
        raise ArtifactCheckError('name', 'use 1-64 of A-Z a-z 0-9 _ . - starting with a letter or digit')
    path = intake.BASE + '/tasks/' + quote(task_id, safe='') + '/artifacts'
    if args.cmd == 'task-artifact':
        if getattr(args, 'delete', False):
            if args.file or getattr(args, 'replace', False):
                raise ArtifactCheckError('input', '--delete cannot be combined with --file or --replace')
            return intake.request('DELETE', path + '/' + quote(args.name, safe=''))
        if not args.file:
            raise ArtifactCheckError('input', '--file is required unless --delete is passed')
        if not args.sanitized:
            raise ArtifactCheckError('input', 'pass --sanitized after reviewing pixels and metadata')
        data = read_png(args.file)
        payload = {'key': 'artifact-' + args.name, 'name': args.name, 'media_type': 'image/png',
                   'data_base64': base64.b64encode(data).decode('ascii'), 'sanitized': args.sanitized}
        if getattr(args, 'replace', False):
            payload['replace'] = True
        return intake.request('POST', path, payload, max_request=len(payload['data_base64']) + 4096)
    result = intake.request('GET', path + '/' + quote(args.name, safe=''))
    try:
        data = base64.b64decode(result['data_base64'], validate=True)
    except (KeyError, TypeError, ValueError):
        raise ArtifactCheckError('type', 'Hub response carried no valid base64 PNG') from None
    if len(data) > ARTIFACT_MAX_BYTES:
        raise ArtifactCheckError('size', f'downloaded artifact exceeds {ARTIFACT_MAX_BYTES} bytes')
    if not data.startswith(PNG_SIGNATURE):
        raise ArtifactCheckError('type', 'downloaded artifact is not a PNG')
    try:
        fd = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise ArtifactCheckError('output', 'output file already exists; choose a new path') from None
    with os.fdopen(fd, 'wb') as stream:
        stream.write(data)
    return {'saved': True, 'media_type': 'image/png', 'bytes': len(data), 'sha256': result.get('sha256')}
