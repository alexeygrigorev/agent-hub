"""Bounded stdout capture for the exact local-profile launch attempt."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time


# Capture travels in durable HTTP receipts, never in a websocket frame.
CAPTURE_OUTPUT_BYTES = 64 * 1024
# A control byte can take six JSON bytes; leave room for the <=1KiB binding.
CAPTURE_RESULT_JSON_BYTES = 400 * 1024
CAPTURE_ACK_BODY_BYTES = 401 * 1024


def capture_tail(output, limit=CAPTURE_OUTPUT_BYTES):
    return output.encode('utf8', errors='replace')[-limit:].decode('utf8', errors='ignore')


def output_parts(task_id, operation_id, epoch):
    if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,100}", task_id):
        raise RuntimeError('task_output_identity_invalid')
    token = hashlib.sha256(json.dumps([task_id, operation_id, epoch], separators=(',', ':')).encode()).hexdigest()
    return ('.local', 'hub2-output', token)


def streaming_argv(argv):
    """True when the engine argv streams events (claude/agy stream-json, codex/zai --json, go --format json)."""
    if not isinstance(argv, list) or not all(isinstance(item, str) for item in argv):
        return False
    pairs = list(zip(argv, argv[1:]))
    return '--json' in argv or ('--output-format', 'stream-json') in pairs or ('--format', 'json') in pairs


def output_activity_ms(task_id, operation_id, epoch, workspace):
    """Newest stdout/stderr write of the exact launch attempt, in epoch ms.

    Headless engines stream to these logs, not to the PTY, so this is the
    progress signal the Hub watchdog trusts (intake 85929613). Links are never
    followed; any error means unknown (None)."""
    try:
        root = Path(workspace).resolve(strict=True) / Path(*output_parts(task_id, operation_id, epoch))
        # Only a streaming launch writes while it works; plain `-p` text output
        # appears once at exit, so its log age proves nothing (unknown).
        start = root / 'START.json'
        info = os.lstat(start)
        if _is_link(info) or not stat.S_ISREG(info.st_mode) or info.st_size > 262144:
            return None
        if not streaming_argv(json.loads(start.read_text(encoding='utf-8')).get('argv')):
            return None
        newest = None
        for name in ('stdout.log', 'stderr.log'):
            try:
                info = os.lstat(root / name)
            except FileNotFoundError:
                continue
            if _is_link(info) or not stat.S_ISREG(info.st_mode):
                continue
            newest = max(newest or 0, int(info.st_mtime * 1000))
        return newest
    except Exception:
        return None


# Processes started this long after the workload's first process are tool
# work (commands, builds, waits, background jobs); earlier ones are the engine
# and its launch-time helpers (MCP servers).
LAUNCH_GRACE_MS = 60_000


def _raise(error):
    raise error


def spawned_tool_process(cgroup, root='/sys/fs/cgroup', proc='/proc'):
    """True when the workload cgroup v2 tree (all nested cgroups) holds a live
    process started after the launch grace: an open or parallel tool call or
    background job (tests, build, `gh run watch`, `sleep`), however little CPU
    or output it produces (intake 85929613). False when only launch-time
    processes remain; None when unknown (never proves silence)."""
    if not isinstance(cgroup, str) or not cgroup.startswith('/') or '..' in cgroup.split('/'):
        return None
    path = cgroup if cgroup.startswith(root + '/') else root + cgroup
    try:
        ticks = os.sysconf('SC_CLK_TCK')
        pids = []
        for directory, _, files in os.walk(path, onerror=_raise, followlinks=False):
            with open(os.path.join(directory, 'cgroup.procs'), encoding='ascii') as handle:
                pids.extend(int(line) for line in handle if line.strip())
        starts = []
        for pid in pids:
            try:
                with open(os.path.join(proc, str(pid), 'stat'), encoding='ascii', errors='replace') as handle:
                    fields = handle.read().rsplit(')', 1)[1].split()
            except FileNotFoundError:
                continue  # exited between listing and reading
            # fields[0] is state (field 3); starttime is field 22.
            if fields[0] in ('Z', 'X'):
                continue
            starts.append(int(fields[19]) * 1000 // ticks)
        if not starts:
            return None
        return max(starts) - min(starts) > LAUNCH_GRACE_MS
    except (OSError, ValueError, IndexError):
        return None


# Stream logs are parsed whole (a tail could drop a still-open tool_use);
# larger logs are unknown rather than guessed.
OPEN_TOOL_MAX_BYTES = 32 * 1_048_576
# Engines whose stream format announces a tool call before it runs and its
# result after: claude stream-json (tool_use/tool_result) and codex-family
# --json (item.started/item.completed). Other formats (opencode emits a tool
# only once finished, agy unverified) are unknown, so never stopped.
PARSED_STREAM_ENGINES = {'claude': ('--output-format', 'stream-json'), 'codex': '--json', 'zcodex': '--json', 'zai': '--json'}


def open_stream_tool_call(task_id, operation_id, epoch, workspace):
    """True when the attempt's streaming stdout has a started tool call with
    no result yet (claude tool_use without tool_result, codex item.started
    without item.completed): an MCP or in-process call that spawns no process
    is still work. False when none; None when the format is not one we parse
    or anything is unreadable (never proves silence)."""
    try:
        root = Path(workspace).resolve(strict=True) / Path(*output_parts(task_id, operation_id, epoch))
        start = root / 'START.json'
        info = os.lstat(start)
        if _is_link(info) or not stat.S_ISREG(info.st_mode) or info.st_size > 262144:
            return None
        meta = json.loads(start.read_text(encoding='utf-8'))
        marker = PARSED_STREAM_ENGINES.get(meta.get('engine'))
        argv = meta.get('argv')
        if marker is None or not isinstance(argv, list):
            return None
        if (tuple(marker) not in list(zip(argv, argv[1:]))) if isinstance(marker, tuple) else (marker not in argv):
            return None
        path = root / 'stdout.log'
        info = os.lstat(path)
        if _is_link(info) or not stat.S_ISREG(info.st_mode) or info.st_size > OPEN_TOOL_MAX_BYTES:
            return None
        with open(path, 'rb') as handle:
            data = handle.read(OPEN_TOOL_MAX_BYTES + 1)
        if len(data) > OPEN_TOOL_MAX_BYTES:
            return None
    except Exception:
        return None
    started, finished = [], set()
    for raw in data.splitlines():
        try:
            event = json.loads(raw)
        except Exception:
            continue  # partial first line of the tail or non-JSON noise
        if not isinstance(event, dict):
            continue
        kind = event.get('type')
        if kind in ('item.started', 'item.completed') and isinstance(event.get('item'), dict):
            item_id = event['item'].get('id')
            if isinstance(item_id, str):
                (started.append(item_id) if kind == 'item.started' else finished.add(item_id))
            continue
        content = (event.get('message') or {}).get('content') if isinstance(event.get('message'), dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get('type') in ('tool_use', 'server_tool_use', 'mcp_tool_use') and isinstance(block.get('id'), str):
                started.append(block['id'])
            elif isinstance(block.get('tool_use_id'), str):
                finished.add(block['tool_use_id'])
    return any(item not in finished for item in started)


def _dirfd_supported():
    return os.open in os.supports_dir_fd and hasattr(os, 'O_NOFOLLOW')


def _is_link(info):
    # Symlinks and Windows reparse points (junctions, mount points) are never followed.
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & 0x400)


def portable_path_beneath(workspace, parts, create=False):
    """Windows/no-dir_fd variant of open_beneath: lstat every component, refuse links.

    Windows has no O_NOFOLLOW/dir_fd; ownership and mode bits are not meaningful
    there, so only the link/escape checks apply (a per-user profile ACL bounds access).
    """
    if not parts or any(not isinstance(p, str) or p in ('', '.', '..') or '/' in p or '\\' in p for p in parts):
        raise RuntimeError('task_output_path_invalid')
    root = Path(workspace).resolve(strict=True)
    current = root
    for index, part in enumerate(parts):
        current = current / part
        directory = create or index < len(parts) - 1
        if create:
            try:
                current.mkdir(mode=0o700)
            except FileExistsError:
                pass
        info = os.lstat(current)
        if _is_link(info) or (directory and not stat.S_ISDIR(info.st_mode)):
            raise RuntimeError('task_output_private_path_required')
    return current


def open_beneath(workspace, parts, create=False, private=False):
    """Open fixed relative components without following file/directory symlinks."""
    if not parts or any(not isinstance(p, str) or p in ('', '.', '..') or '/' in p or '\\' in p for p in parts):
        raise RuntimeError('task_output_path_invalid')
    root = Path(workspace).resolve(strict=True)
    if os.open not in os.supports_dir_fd or not hasattr(os, 'O_NOFOLLOW'):
        raise RuntimeError('task_output_platform_unsupported')
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0)
    fd = os.open(root, flags | os.O_DIRECTORY)
    try:
        for index, part in enumerate(parts):
            directory = create or index < len(parts) - 1
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags | (os.O_DIRECTORY if directory else 0), dir_fd=fd)
            if private and directory:
                info = os.fstat(child)
                # The retained attempt directory is the privacy boundary: task
                # stdout may be 0664, but must be unreachable outside this 0700
                # owner directory, with no hardlink elsewhere.
                # Existing owned ancestors may be group writable. Descriptor
                # traversal pins them without following links; privacy is
                # enforced at the exact 0700 attempt boundary and bound records.
                if (info.st_uid != os.geteuid()
                        or index < 2 and info.st_mode & 0o002
                        or index == 2 and stat.S_IMODE(info.st_mode) != 0o700):
                    os.close(child)
                    raise RuntimeError('task_output_private_path_required')
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_beneath(workspace, parts, limit, tail=False, private=False):
    if not _dirfd_supported():
        path = portable_path_beneath(workspace, parts)
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 and private:
            raise RuntimeError('task_output_file_invalid')
        if not tail and info.st_size > limit:
            raise RuntimeError('task_output_record_too_large')
        with open(path, 'rb') as handle:
            if tail:
                handle.seek(max(0, info.st_size - limit - 3))
                return capture_tail(handle.read(limit + 3).decode('utf8', errors='replace'), limit)
            return handle.read(limit).decode('utf8', errors='replace')
    fd = open_beneath(workspace, parts, private=private)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or private and (info.st_uid != os.geteuid() or info.st_nlink != 1
                or not tail and info.st_mode & 0o077):
            raise RuntimeError('task_output_file_invalid')
        if not tail and info.st_size > limit:
            raise RuntimeError('task_output_record_too_large')
        if tail:
            # Include enough preceding bytes to decode a split UTF-8 character
            # before taking the byte tail. Invalid interior bytes still replace.
            os.lseek(fd, max(0, info.st_size - limit - 3), os.SEEK_SET)
            return capture_tail(os.read(fd, limit + 3).decode('utf8', errors='replace'), limit)
        return os.read(fd, limit).decode('utf8', errors='replace')
    finally:
        os.close(fd)


def prepare_output(task_id, specification, profile, engine, prompt):
    parts = output_parts(task_id, specification.get('operation_id'), specification.get('epoch'))
    if not _dirfd_supported():
        # Windows (intake 42b42c9b): without retained output a headless session
        # had no capture at all (empty pane while running, task_output_unavailable after exit).
        if os.listdir(portable_path_beneath(specification['workspace'], parts, create=True)):
            raise RuntimeError('task_output_attempt_exists')
        fd = None
    else:
        fd = open_beneath(specification['workspace'], parts, create=True)
    try:
        if fd is not None and os.listdir(fd):
            raise RuntimeError('task_output_attempt_exists')
    finally:
        if fd is not None:
            os.close(fd)
    return {'parts': list(parts), 'profile': profile, 'engine': engine,
            'operation_id': specification.get('operation_id'), 'epoch': specification.get('epoch'),
            'prompt_sha256': hashlib.sha256(prompt.encode()).hexdigest()}


def same_path(value, expected):
    try:
        return isinstance(value, str) and Path(value).resolve() == Path(expected).resolve()
    except (ValueError, OSError):
        return False


def has_pty_work_output(output):
    # systemd-run writes this banner to the PTY before the command executes.
    scope_banner = r'Running as unit: aplexer-workload-[0-9a-f-]+\.scope(?:; invocation ID: [0-9a-f]+)?'
    return any(line and not re.fullmatch(scope_banner, line) for line in map(str.strip, output.splitlines()))


def has_agent_stream_activity(output):
    """Recognize work events in the stdout of a fenced headless attempt."""
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get('type')
        item = event.get('item')
        # Codex/ZCodex: ignore thread/turn setup, error and status items.
        if kind in ('item.started', 'item.updated', 'item.completed') and isinstance(item, dict):
            if item.get('type') in ('agent_message', 'reasoning', 'command_execution',
                                    'mcp_tool_call', 'web_search', 'file_change'):
                return True
        # Claude: ignore system/init, user input, and error/result messages.
        message = event.get('message')
        if kind == 'assistant' and isinstance(message, dict) and not event.get('error'):
            if message.get('content') and not message.get('error'):
                return True
        # OpenCode and Antigravity: model text and tool events, not step start.
        if kind in ('text', 'reasoning', 'tool_use', 'tool_call') and (event.get('part') or event.get('content') or event.get('tool_name')):
            return True
        if kind == 'message' and event.get('role') == 'assistant' and event.get('content'):
            return True
        # Antigravity (agy stream-json) has no `type`: {"event":"step_update",
        # "step_update":{"step_type":...}}. Without this, a running antigravity
        # session never reported first activity and Hub kept projecting it as
        # pending (intake f2b62801). Ignore user input, system and error steps.
        step = event.get('step_update')
        if event.get('event') == 'step_update' and isinstance(step, dict) and not step.get('error'):
            if step.get('step_type') in ('agent_response', 'tool'):
                return True
    return False


def capture_task_output(task_id, expected, native_id, limit=CAPTURE_OUTPUT_BYTES, *, retained_only=False):
    """None selects legacy/interactive PTY capture; empty means task not ready yet."""
    workspace = expected['workspace']
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise RuntimeError('task_output_record_invalid')
            value[key] = item
        return value
    try:
        record = json.loads(read_beneath(workspace, ('.local', 'launch-' + task_id + '.json'), 65536,
            private=retained_only), object_pairs_hook=unique)
    except FileNotFoundError:
        if retained_only:
            raise RuntimeError('task_output_unavailable') from None
        return None
    if not isinstance(record, dict):
        raise RuntimeError('task_output_record_invalid')
    binding = record.get('task_output')
    if binding is None:
        if retained_only:
            raise RuntimeError('task_output_unavailable')
        return None
    parts = output_parts(task_id, expected['operation_id'], expected['epoch'])
    if (record.get('session_id') != native_id or record.get('tag') != expected['tag']
            or not same_path(record.get('workspace'), workspace)
            or not isinstance(binding, dict) or binding.get('parts') != list(parts)
            or binding.get('operation_id') != expected['operation_id'] or type(binding.get('epoch')) is not int or binding.get('epoch') != expected['epoch']):
        raise RuntimeError('task_output_fence_conflict')
    try:
        start = json.loads(read_beneath(workspace, (*parts, 'START.json'), 131072, private=retained_only), object_pairs_hook=unique)
    except FileNotFoundError:
        if retained_only:
            raise RuntimeError('task_output_unavailable') from None
        return ''
    if not isinstance(start, dict):
        raise RuntimeError('task_output_record_invalid')
    parent = start.get('parent_session')
    created, started = record.get('created_at_ms'), start.get('started_ms')
    if (not isinstance(parent, dict) or parent.get('id') != native_id or parent.get('tag') != expected['tag']
            or not same_path(parent.get('workspace'), workspace)
            or not same_path(start.get('cwd'), workspace)
            or not same_path(start.get('output_dir'), Path(workspace).resolve().joinpath(*parts))
            or type(start.get('schema_version')) is not int or start.get('schema_version') != 1 or type(created) is not int or type(started) is not int
            or not created <= started <= time.time() * 1000 + 5000
            or start.get('profile') != binding.get('profile')
            or not isinstance(start.get('engine'), str) or not start['engine']
            or (binding.get('engine') is not None and start.get('engine') != binding['engine'])
            or not isinstance(binding.get('prompt_sha256'), str) or not re.fullmatch('[0-9a-f]{64}',binding['prompt_sha256'])
            or start.get('prompt_sha256') != binding.get('prompt_sha256')):
        raise RuntimeError('task_output_start_conflict')
    try:
        return read_beneath(workspace, (*parts, 'stdout.log'), min(CAPTURE_OUTPUT_BYTES, max(1, limit)), tail=True, private=retained_only)
    except FileNotFoundError:
        if retained_only:
            raise RuntimeError('task_output_unavailable') from None
        return ''


def bounded_capture(output, result_fields=None):
    # Keep raw UTF-8 and serialized JSON budgets independent, including escapes.
    if result_fields and len(json.dumps(result_fields,ensure_ascii=True).encode())>1024:
        raise RuntimeError('capture_fence_conflict')
    output = capture_tail(output)
    while len(json.dumps({**(result_fields or {}), 'output': output}, ensure_ascii=True).encode()) > CAPTURE_RESULT_JSON_BYTES:
        output = output[max(1, len(output) // 4):]
    return output
