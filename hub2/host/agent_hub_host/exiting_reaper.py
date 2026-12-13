"""Bound leaked descendants after a positively identified Hub workload exits.

Elapsed time authorizes a native containment stop, never an exit receipt or a
reservation release. Normal reconciliation must still prove containment empty.
"""
import json
import subprocess
import time

from .native_launch import same_workspace

EXITING_GRACE_MS = 60_000
_ERRORS = (RuntimeError, ValueError, OSError, subprocess.SubprocessError)


def initialize(journal):
    with journal.db as db:
        db.execute('CREATE TABLE IF NOT EXISTS exiting_windows('
                   'operation_id TEXT PRIMARY KEY, epoch INTEGER NOT NULL, '
                   'native_id TEXT NOT NULL, birth INTEGER NOT NULL, observed_at INTEGER NOT NULL)')


def reap(bridge, row, native=None):
    """Only a bound attempt with matching launch origin may stop its native UUID.

    Native workspace follows shell cd, and can be marked deleted. For those
    cases require the immutable launch cwd and exact Hub attempt labels as well
    as UUID/tag. Never infer ownership from a pid or a user-manager cgroup.
    """
    try:
        if native is None:
            result = bridge.native('status', row['native_id'], '--json', allow_failure=True, timeout=5)
            if result.returncode:
                return False
            native = json.loads(result.stdout)
        if not isinstance(native, dict):
            return False
        if native.get('id') != row['native_id'] or native.get('tag') != row['tag']:
            return False
        birth = native.get('created_at_ms')
        if type(birth) is not int or birth <= 0:
            return False
        if not same_workspace(native.get('workspace'), row['workspace']):
            labels = native.get('labels')
            cwd = native.get('cwd')
            origin = cwd[:-10] if isinstance(cwd, str) and cwd.endswith(' (deleted)') else cwd
            if (not (origin == row['workspace'] or same_workspace(origin, row['workspace'])) or not isinstance(labels, dict)
                    or labels.get('hub.managed') != 'true' or labels.get('hub.session') != row['session_id']
                    or labels.get('hub.attempt') != bridge.attempt_label(row['session_id'], row['operation_id'], row['epoch'])):
                return False
        db = bridge.journal.db
        if (native.get('phase') or native.get('state')) != 'exiting':
            with db:
                db.execute('DELETE FROM exiting_windows WHERE operation_id=?', (row['operation_id'],))
            return False
        now = int(time.time()*1000)
        with db:
            db.execute('INSERT INTO exiting_windows VALUES(?,?,?,?,?) ON CONFLICT(operation_id) DO UPDATE SET '
                       'epoch=excluded.epoch,native_id=excluded.native_id,birth=excluded.birth,observed_at=excluded.observed_at '
                       'WHERE epoch!=excluded.epoch OR native_id!=excluded.native_id OR birth!=excluded.birth',
                       (row['operation_id'], row['epoch'], row['native_id'], birth, now))
        window = db.execute('SELECT * FROM exiting_windows WHERE operation_id=?', (row['operation_id'],)).fetchone()
        if now - window['observed_at'] < EXITING_GRACE_MS:
            return False
        # Recheck the journal fence immediately before the only native mutation.
        current = db.execute('SELECT * FROM launches WHERE operation_id=?', (row['operation_id'],)).fetchone()
        if (db.execute('SELECT COUNT(*) FROM launches WHERE native_id=?', (row['native_id'],)).fetchone()[0] != 1
                or current is None or any(current[key] != row[key] for key in
                                  ('epoch', 'native_id', 'session_id', 'tag', 'workspace', 'digest', 'state'))):
            return False
        bridge.native('kill', row['native_id'], '--grace-ms', '1000', timeout=5)
        return True
    except _ERRORS:
        return False  # Failed observation/stop retains custody and retries later.
