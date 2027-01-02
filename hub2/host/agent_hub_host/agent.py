"""Native process receipts are journaled before delivery and replayed on reconnect."""
import collections
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
import time
from pathlib import Path

from .client import MAX_TASK_TIMEOUT_SECONDS, ApiError, private_file, save_config
from . import native_launch, launch_reaper, credential_delivery, github_auth, resource_admission, exiting_reaper
from .implement_workspace import prepare_workspace, _identity_and_ref, unwrap_hub_worktree_path
from .advertisement import Advertisement, INVENTORY_OVERFLOW_TAG
from .repository_identity import QUALIFIED_WORKSPACE, REPOSITORY_IDENTITY_CAPABILITY
from .repository_clone import REPOSITORY_CLONE_CAPABILITY, clone_repository
from .native_launch import (NativeLauncher, LOCAL_ROUTES, UUID_RE, canonical,
                            detect_antigravity_first_run_block, native_returncode,
                            probe_pgx_endpoint_health,
                            same_workspace, spawn_environment)
from .local_auth_readiness import EXPIRED, MISSING, _default_claude_auth_state, local_claude_missing_contexts, probe_local_claude_auth_status
from .git_salvage import salvage_branch

# Keep the live native-session census fresh for the global Hub session limit.
LIVE_SESSION_HEARTBEAT_SECONDS = 30
# A failure frame whose dispatch socket died waits this long for a reconnect.
HOST_ERROR_RESEND_SECONDS = 15
LAUNCH_BACKLOG_MAX = 512
# A queued start is re-reported to the Hub this often; the Hub leases it for 90s
# per report, so a live host never has its queued starts reaped as dead.
LAUNCH_QUEUE_REPORT_SECONDS = 30
# The claim ACK is re-sent (idempotent on the Hub) before it counts as
# unverified: a burst serializes claims in the machine Durable Object.
CLAIM_ACK_WAIT_SECONDS = 15
CLAIM_ACK_ATTEMPTS = 4
# RAM-headroom refusals during a burst wait for reservations to settle: the
# launch stays queued and retries until headroom frees, bounded by its own
# runtime deadline and by the Hub queue horizon below. The wait never
# converts scarce headroom into a host_launch_queue_full refusal (that used
# to fail the session and intake as launch_failed after 600 s); past the
# bound the ordinary expiry machinery owns the outcome. The horizon mirrors
# the Hub's HOST_LAUNCH_QUEUE_MAX_MS queue cap (30 min from session
# creation, machine-do.ts recordHostQueued): the Hub stops honouring queued
# reports past it and its ordinary launch timeout takes over, so a host
# thread must not out-wait it by hours while holding a launch slot.
ADMISSION_QUEUE_HORIZON_SECONDS = 30 * 60
ADMISSION_RETRY_SECONDS = 5


def offer_queued_frame(session, epoch, operation, depth, cause, admission=None):
    frame = {'type': 'offer_queued', 'session_id': session, 'epoch': epoch, 'operation_id': operation,
             'depth': depth, 'cause': cause}
    if isinstance(admission, dict):
        facts = {key: admission[key] for key in _ADMISSION_FACT_KEYS
                 if type(admission.get(key)) is int and 0 <= admission[key] <= 9999999}
        if facts:
            frame['admission'] = facts
    return json.dumps(frame, sort_keys=True, separators=(',', ':'))
_NATIVE_INVENTORY_START_LOCK = threading.Lock()
_NATIVE_OBSERVATION_REPORT_LOCK = threading.Lock()
_NATIVE_OBSERVATION_REPORT_LIMIT = 128


def run_heartbeat_loop(beat, stop, interval=LIVE_SESSION_HEARTBEAT_SECONDS):
    """Keep live native-session snapshots fresh while launch/reconcile work is busy."""
    while not stop.wait(interval):
        try:
            beat()
        except Exception:
            logging.getLogger(__name__).exception("Host heartbeat failed")



def _registered(row):
    try:
        return bool(row['registered'])
    except (KeyError, IndexError, TypeError):
        return False


class Journal:
    def __init__(self, path):
        path = Path(path)
        self.directory = path.parent
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        private_file(path.parent)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        private_file(path)
        self.path = path
        self._connections = threading.local()
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS launches(
            operation_id TEXT PRIMARY KEY, session_id TEXT UNIQUE NOT NULL,
            epoch INTEGER NOT NULL, digest TEXT NOT NULL, workspace TEXT NOT NULL,
            tag TEXT NOT NULL, native_id TEXT, state TEXT NOT NULL, interactive INTEGER NOT NULL DEFAULT 0);
          CREATE TABLE IF NOT EXISTS outbox(
            key TEXT PRIMARY KEY, path TEXT NOT NULL, payload TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS outbox_dead_letters(
            key TEXT PRIMARY KEY, path TEXT NOT NULL, payload TEXT NOT NULL,
            status INTEGER NOT NULL, reason TEXT NOT NULL, observed_at INTEGER NOT NULL);
          CREATE TABLE IF NOT EXISTS stop_fences(
            session_id TEXT PRIMARY KEY, epoch INTEGER NOT NULL);
          CREATE TABLE IF NOT EXISTS commands(
            id TEXT PRIMARY KEY, digest TEXT NOT NULL, state TEXT NOT NULL, result TEXT);
        """)
        if "interactive" not in {row[1] for row in self.db.execute("PRAGMA table_info(launches)")}:
            self.db.execute("ALTER TABLE launches ADD COLUMN interactive INTEGER NOT NULL DEFAULT 0")
        if "runtime_deadline" not in {row[1] for row in self.db.execute("PRAGMA table_info(launches)")}:
            self.db.execute("ALTER TABLE launches ADD COLUMN runtime_deadline INTEGER")
        if "native_dispatch_started" not in {row[1] for row in self.db.execute("PRAGMA table_info(launches)")}:
            self.db.execute("ALTER TABLE launches ADD COLUMN native_dispatch_started INTEGER")
        if "legacy_failure_json" not in {row[1] for row in self.db.execute("PRAGMA table_info(launches)")}:
            self.db.execute("ALTER TABLE launches ADD COLUMN legacy_failure_json TEXT")
        if "workspace_repair_digest" not in {row[1] for row in self.db.execute("PRAGMA table_info(launches)")}:
            self.db.execute("ALTER TABLE launches ADD COLUMN workspace_repair_digest TEXT")
        if "registered" not in {row[1] for row in self.db.execute("PRAGMA table_info(launches)")}:
            self.db.execute("ALTER TABLE launches ADD COLUMN registered INTEGER NOT NULL DEFAULT 0")
        if "stop_dispatched" not in {row[1] for row in self.db.execute("PRAGMA table_info(launches)")}:
            self.db.execute("ALTER TABLE launches ADD COLUMN stop_dispatched INTEGER NOT NULL DEFAULT 0")
        self.db.execute("CREATE INDEX IF NOT EXISTS launches_active ON launches(state,operation_id)")
        launch_reaper.initialize(self)
        exiting_reaper.initialize(self)
        resource_admission.initialize(self)

    @property
    def db(self):
        """A connection and transaction context belong to exactly one thread."""
        if not hasattr(self._connections, 'db'):
            connection = sqlite3.connect(self.path, timeout=10)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA synchronous=FULL")
            self._connections.db = connection
        return self._connections.db

    def close_thread(self):
        connection = getattr(self._connections, 'db', None)
        if connection is not None:
            connection.close()
            del self._connections.db

    def emit(self, key, path, payload):
        with self.db:
            self.enqueue(key, path, payload)

    def enqueue(self, key, path, payload):
        self.db.execute("INSERT INTO outbox VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET path=excluded.path,payload=excluded.payload",
                        (key, path, canonical(payload)))

    def flush(self, client, safety_only=False):
        query="SELECT * FROM outbox"
        if safety_only:
            query+=" WHERE path LIKE '/api/sessions/%/finish' OR path LIKE '/api/sessions/%/started' OR path LIKE '/api/sessions/%/commands/%/ack?safety=operator_stop'"
        for row in self.db.execute(query+" ORDER BY rowid LIMIT 100").fetchall():
            if safety_only and not re.fullmatch(r"/api/sessions/[A-Za-z0-9-]{1,80}/(?:finish|started|commands/[A-Za-z0-9-]{1,80}/ack\?safety=operator_stop)",row["path"]):
                continue
            try:
                client.request("POST", row["path"], json.loads(row["payload"]), row["key"])
            except ApiError as error:
                # Authentication, budget pauses, timeouts and server failures
                # can recover. A rejected payload/retired fence cannot: retain
                # its complete receipt privately without blocking the socket.
                if error.retry_at or error.status not in {400, 404, 409, 410, 422}:
                    raise
                reason = error.code or 'http_' + str(error.status)
                with self.db:
                    repaired = self.db.execute("SELECT 1 FROM launches WHERE 'finish:'||operation_id=? AND workspace_repair_digest IS NOT NULL", (row['key'],)).fetchone()
                    verb = 'IGNORE' if repaired else 'REPLACE'
                    self.db.execute(f"INSERT OR {verb} INTO outbox_dead_letters VALUES(?,?,?,?,?,?)",
                                    (row['key'], row['path'], row['payload'], error.status, reason, int(time.time()*1000)))
                    self.db.execute("DELETE FROM outbox WHERE key=? AND payload=?", (row['key'], row['payload']))
                logging.getLogger(__name__).error('Host receipt dead-lettered key=%s status=%s reason=%s',
                                                 row['key'], error.status, reason)
                continue
            with self.db:
                self.db.execute("DELETE FROM outbox WHERE key=? AND payload=?", (row["key"], row['payload']))
            if str(row["key"]).startswith("command:"):
                logging.getLogger(__name__).info('Host command ack delivered key=%s', row["key"])


def offer_ack_frame(session, epoch, workspace_binding=None):
    # Keep legal Unicode paths compact on the existing 8192 UTF-16-unit frame.
    return json.dumps({'type': 'offer_ack', 'session_id': session, 'epoch': epoch,
                       **({'workspace_binding': workspace_binding} if workspace_binding else {})},
                      sort_keys=True, separators=(',', ':'), ensure_ascii=False)


class OfferAcknowledgementInterrupted(RuntimeError):
    """The host cannot tell whether the Hub received its offer acknowledgement."""


class OfferAcknowledgement:
    """A claim ACK stays compatible; only an exact binding echo proves repair."""
    def __init__(self, binding):
        self.binding, self.binding_verified = binding, False
        self.ready = threading.Event()
        self.rejection = None

    def reject(self, event):
        # The server named why it will not claim this offer; fail now, not after 15s.
        if self.ready.is_set():
            return  # the first response wins
        self.rejection = str(event.get('error') or 'unknown')[:80]
        self.ready.set()

    def accept(self, event):
        if self.ready.is_set():
            return  # the first response wins
        self.binding_verified = self.binding is not None and event.get('workspace_binding') == self.binding
        self.ready.set()

    def wait(self, timeout):
        if not self.ready.wait(timeout):
            raise OfferAcknowledgementInterrupted('claim_ack_timeout')
        if self.rejection is not None:
            raise OfferAcknowledgementInterrupted('claim_ack_unverified')
        return self.binding_verified




HOST_FAILURE_DETAILS = {'access_lifetime_insufficient': 'Provider credential preparation was refused.',
 'account_unconfigured': 'Provider credential preparation was refused.',
 'active_native_bound_exceeded': 'Launch preparation was refused.',
 'antigravity_first_run_blocked': 'Antigravity is blocked on first-run onboarding or Terms of Service.',
 'antigravity_settings_unverified': 'Launch preparation was refused.',
 'antigravity_workspace_trust_unverified': 'Launch preparation was refused.',
 'capture_fence_conflict': 'Launch preparation was refused.',
 'capture_identity_unavailable': 'Launch preparation was refused.',
 'child_context_binding_unverified': 'Child context binding is unverified.',
 'child_context_path_untrusted': 'Child context path is untrusted.',
 'child_context_unverified': 'Child context is unverified.',
 'child_credential_unavailable': 'Provider credential preparation was refused.',
 'child_credential_unverified': 'Provider credential preparation was refused.',
 'claim_ack_unverified': 'Claim acknowledgement is unverified.',
 'claimed_offer_without_local_intent': 'Launch preparation was refused.',
 'claude_workspace_trust_unverified': 'Claude folder-trust prompt could not be answered.',
 'codex_launch_wrapper_unavailable': 'Codex launch wrapper is unavailable.',
 'command_fence_conflict': 'Launch preparation was refused.',
 'command_id_conflict': 'Launch preparation was refused.',
 'command_not_allowed': 'Launch preparation was refused.',
 'command_outcome_uncertain': 'Launch preparation was refused.',
 'credential_decryption_failed': 'Provider credential preparation was refused.',
 'credential_generation_conflict': 'Provider credential preparation was refused.',
 'credential_generation_rejected': 'Provider credential preparation was refused.',
 'credential_key_unavailable': 'Provider credential preparation was refused.',
 'credential_missing': 'Provider credential preparation was refused.',
 'credentials_unavailable': 'Provider credential preparation was refused.',
 'detached_worktree_requires_git_repository': 'Detached git worktree requires a git repository.',
 'detached_worktree_requires_launch_key': 'Detached git worktree requires a launch key.',
 'duplicate_receipt_field': 'Launch preparation was refused.',
 'duplicate_terminal_field': 'Launch preparation was refused.',
 'engine_auth_check_unavailable': 'Engine authentication check failed before the session started.',
 'engine_auth_expired': 'Engine login expired before the session started.',
 'quota_exhausted': 'The engine quota is exhausted; wait for reset or use another route.',
 'engine_binary_unavailable': 'Engine binary or managed launcher is unavailable on this host.',
 'engine_not_allowed': 'Engine is not allowed.',
 'generation_conflict': 'Provider credential preparation was refused.',
 'glm_model_route_refused': 'Launch preparation was refused.',
 'goal_brief_path_untrusted': 'Launch preparation was refused.',
 'goal_brief_pointer_not_single_line': 'Launch preparation was refused.',
 'goal_brief_pointer_too_large': 'Launch preparation was refused.',
 'goal_brief_too_large': 'Launch preparation was refused.',
 'headless_effort_unsupported': 'Launch preparation was refused.',
 'headless_send_refused': 'Launch preparation was refused.',
 'host_command_queue_full': 'Launch preparation was refused.',
 'host_identity_required': 'Host identity is required.',
 'host_launch_queue_full': 'Physical RAM headroom is below the launch admission floor.',
 'disk_below_floor': 'Disk free space is below the configured admission floor.',
 'host_gh_auth_timeout': 'The local GitHub CLI authentication check timed out.',
 'host_gh_auth_unavailable': 'GitHub CLI authentication is unavailable: the host has no GitHub token or login for managed workers.',
 'host_not_approved': 'Provider credential preparation was refused.',
 'host_operation_failed': 'Host operation failed.',
 'implement_worktree_branch_ambiguous': 'Launch preparation was refused.',
 'implement_worktree_branch_changed': 'Launch preparation was refused.',
 'implement_worktree_branch_in_use': 'Workspace intake branch is in use by another worktree.',
 'implement_worktree_branch_missing': 'Launch preparation was refused.',
 'implement_worktree_git_failed': 'Workspace git operation failed.',
 'implement_worktree_identity_required': 'Launch preparation was refused.',
 'implement_worktree_locked': 'Workspace intake worktree is locked.',
 'implement_worktree_owner_conflict': 'Launch preparation was refused.',
 'implement_worktree_owner_durability_failed': 'Launch preparation was refused.',
 'implement_worktree_owner_invalid': 'Launch preparation was refused.',
 'implement_worktree_path_untrusted': 'Launch preparation was refused.',
 'implement_worktree_preparation_busy': 'Launch preparation was refused.',
 'implement_worktree_provenance_invalid': 'Launch preparation was refused.',
 'implement_worktree_ref_mismatch': 'Launch preparation was refused.',
 'implement_worktree_tip_mismatch': 'Launch preparation was refused.',
 'interactive_adapter_shape_unverified': 'Launch preparation was refused.',
 'interactive_effort_unsupported': 'Launch preparation was refused.',
 'interactive_explicit_model_required': 'Launch preparation was refused.',
 'interactive_model_unverified': 'Launch preparation was refused.',
 'interactive_provider_unsupported': 'Launch preparation was refused.',
 'invalid_command_id': 'Launch preparation was refused.',
 'invalid_command_text': 'Launch preparation was refused.',
 'invalid_effort': 'Effort is invalid.',
 'invalid_goal_mode': 'Goal mode is invalid.',
 'invalid_managed_credential_route': 'Managed credential route is invalid.',
 'invalid_model': 'Model is invalid.',
 'invalid_native_command': 'Launch preparation was refused.',
 'invalid_native_send': 'Launch preparation was refused.',
 'invalid_native_status': 'Native status is invalid.',
 'invalid_offer_epoch': 'Offer epoch is invalid.',
 'invalid_offer_identity': 'Offer identity is invalid.',
 'invalid_prompt': 'Prompt is invalid.',
 'invalid_session_purpose': 'Launch preparation was refused.',
 'invalid_task_timeout': 'Task timeout is invalid.',
 'invalid_workspace': 'invalid workspace path',
 'launch_outcome_uncertain': 'Launch outcome is uncertain.',
 'launch_specification_required': 'Launch specification is required.',
 'launcher_capability_unavailable_headless': 'Engine is not advertised as headless-capable on this host.',
 'launcher_capability_unavailable_interactive': 'Engine is not advertised as interactive-capable on this host (e.g. shell supports headless only).',
 'launcher_capability_unavailable_goal': 'Engine does not advertise goal mode on this host.',
 'launcher_capability_unavailable_effort': 'Engine does not advertise effort selection on this host.',
 'launcher_capability_unavailable': 'Launcher capability is unavailable.',
 'legacy_launch_identity_unverified': 'Launch preparation was refused.',
 'managed_exec_unavailable': 'Managed execution is unavailable.',
 'native_abort_pending': 'Native abort is pending.',
 'native_census_stale': 'Launch preparation was refused.',
 'native_command_deadline': 'Launch preparation was refused.',
 'native_command_failed': 'Native command failed.',
 'native_command_outcome_uncertain': 'Native command outcome is uncertain.',
 'native_dispatch_fence_conflict': 'Native dispatch fence conflicts.',
 'native_dispatch_not_started': 'Native launch did not start.',
 'native_effort_mismatch': 'Launch preparation was refused.',
 'native_first_action_unverified': 'Launch preparation was refused.',
 'native_goal_delivery_unverified': 'Launch preparation was refused.',
 'native_goal_identity_unverified': 'Launch preparation was refused.',
 'native_goal_objective_conflict': 'Launch preparation was refused.',
 'native_goal_objective_invalid': 'Launch preparation was refused.',
 'native_goal_provider_unsupported': 'Launch preparation was refused.',
 'native_goal_registration_unverified': 'Launch preparation was refused.',
 'native_identity_mismatch': 'Native identity does not match.',
 'native_interactive_command_mismatch': 'Launch preparation was refused.',
 'native_launch_recovery_unverified': 'Launch preparation was refused.',
 'native_launch_route_missing': 'Native launch route is unavailable.',
 'native_mail_outcome_uncertain': 'Native mail outcome is uncertain.',
 'native_managed_engine_unverified': 'Launch preparation was refused.',
 'native_model_mismatch': 'Launch preparation was refused.',
 'native_observation_unverified': 'Native observation is unverified.',
 'native_outcome_unconfirmed': 'Native outcome is unconfirmed.',
 'native_profile_command_mismatch': 'Launch preparation was refused.',
 'native_prompt_invalid': 'Launch preparation was refused.',
 'native_reconciliation_required': 'Native reconciliation is required.',
 'native_recovery_evidence_too_large': 'Launch preparation was refused.',
 'native_recovery_mode_unverified': 'Launch preparation was refused.',
 'native_response_too_large': 'Launch preparation was refused.',
 'native_retirement_unverified': 'Launch preparation was refused.',
 'native_runtime_deadline_unverified': 'Launch preparation was refused.',
 'native_start_ambiguous': 'Launch preparation was refused.',
 'native_start_identity_invalid': 'Launch preparation was refused.',
 'native_start_refused': 'Launch preparation was refused.',
 'native_start_uncertain': 'Launch preparation was refused.',
 'native_target_identity_mismatch': 'Launch preparation was refused.',
 'native_target_managed': 'Launch preparation was refused.',
 'native_target_ownership_unavailable': 'Launch preparation was refused.',
 'native_target_unavailable': 'Launch preparation was refused.',
 'native_target_workspace_unavailable': 'Launch preparation was refused.',
 'offer_expired': 'Offer expired.',
 'offer_fence_conflict': 'Offer fence conflicts.',
 'prompt_delivery_uncertain': 'Prompt delivery is uncertain.',
 'prompt_path_untrusted': 'Launch preparation was refused.',
 'provider_access_lifetime_insufficient': 'Provider credential preparation was refused.',
 'provider_account_required': 'Provider credential preparation was refused.',
 'provider_auth_failed': 'Provider credential preparation was refused.',
 'provider_engine_bundle_invalid': 'Launch preparation was refused.',
 'provider_engine_bundle_unavailable': 'Launch preparation was refused.',
 'provider_engine_version_report_unverified': 'Launch preparation was refused.',
 'provider_fable_smoke_failed': 'Launch preparation was refused.',
 'provider_generation_ack_unverified': 'Provider credential preparation was refused.',
 'provider_materialization_refused': 'Provider credential preparation was refused.',
 'provider_refresh_access_denied': 'Provider credential preparation was refused.',
 'provider_refresh_invalid': 'Provider credential preparation was refused.',
 'provider_refresh_invalid_client': 'Provider credential preparation was refused.',
 'provider_refresh_invalid_grant': 'Provider credential preparation was refused.',
 'provider_refresh_invalid_request': 'Provider credential preparation was refused.',
 'provider_refresh_missing': 'Provider credential preparation was refused.',
 'provider_refresh_refused': 'Provider credential preparation was refused.',
 'provider_refresh_superseded': 'Provider credential preparation was refused.',
 'provider_route_mismatch': 'Provider credential preparation was refused.',
 'provider_route_unsupported': 'Launch preparation was refused.',
 'provider_sdk_install_refused': 'Launch preparation was refused.',
 'provider_sdk_native_binary_missing': 'Launch preparation was refused.',
 'provider_unauthorized': 'Provider credential preparation was refused.',
 'refresh_in_progress': 'Provider credential preparation was refused.',
 'refresh_invalid': 'Provider credential preparation was refused.',
 'refresh_outcome_uncertain': 'Provider credential preparation was refused.',
 'refresh_refused': 'Provider credential preparation was refused.',
 'repository_clone_failed': 'Repository clone under the enrolled root failed.',
 'repository_clone_target_conflict': 'Clone target under the enrolled root exists and is not this repository.',
 'repository_clone_url_invalid': 'Repository clone source is invalid.',
 'task_output_unavailable': 'Task output is unavailable.',
 'unsupported_opencode_model': 'Launch preparation was refused.',
 'unsupported_pgx_model': 'Launch preparation was refused.',
 'unverified_receipt': 'Launch preparation was refused.',
 'workspace_identity_unavailable': 'Workspace identity is unavailable.',
 'workspace_label_ambiguous': 'Workspace label is ambiguous.',
 'workspace_label_unavailable': 'Workspace label is unavailable.',
 'workspace_outside_allowlist': 'workspace is outside enrolled roots',
 'workspace_unavailable': 'path does not exist; Hub will not create it'}

# Closed facts a typed refusal may carry after its code ("code k=v ..."). Values
# are matched against fixed shapes; paths, argv and stderr are never forwarded.
HOST_FAILURE_FACTS = {
    'operation': re.compile(r'(?:rev-parse|fetch|worktree|for-each-ref|symbolic-ref|ls-remote|other)'),
    'exit_code': re.compile(r'-?[0-9]{1,6}'),
    'reason': re.compile(r'[a-z][a-z_]{0,39}'),
    'status': re.compile(r'[a-z][a-z_]{0,39}'),
    # Closed goal-delivery facts (intake 2699b8d7); Hub already accepts both
    # keys (machine-do.ts HOST_DETAIL_FACT).
    'step': re.compile(r'[a-z][a-z_]{0,39}'),
    'failure': re.compile(r'[a-z][a-z_]{0,39}'),
    'error_class': re.compile(r'(?:timeout|os_error|runtime_error|value_error|key_error|unclassified)'),
    'available_mb': re.compile(r'[0-9]{1,7}'),
    'floor_mb': re.compile(r'[0-9]{1,7}'),
    'charged_mb': re.compile(r'[0-9]{1,7}'),
    'allowance_mb': re.compile(r'[0-9]{1,7}'),
    'remaining_mb': re.compile(r'[0-9]{1,7}'),
    'total_mb': re.compile(r'[0-9]{1,7}'),
    'shortfall_mb': re.compile(r'[0-9]{1,7}'),
    # Workspace label candidates: comma-joined directory names, never paths.
    'candidates': re.compile(r'[A-Za-z0-9_.-]{1,40}(?:,[A-Za-z0-9_.-]{1,40}){0,7}'),
}
# At most this many closed facts follow a typed refusal code; the Hub accepts
# the same bound (machine-do.ts HOST_DETAIL_FACTS).
MAX_HOST_FAILURE_FACTS = 7

_ADMISSION_FACT_KEYS = resource_admission.ADMISSION_FACT_KEYS


def parse_admission_facts(message):
    """Closed admission headroom facts from a host_launch_queue_full message."""
    facts = {}
    if not isinstance(message, str):
        return facts
    parts = message.split(' ')
    if not parts or parts[0] != 'host_launch_queue_full':
        return facts
    for token in parts[1:]:
        key, sep, value = token.partition('=')
        if not sep or key not in _ADMISSION_FACT_KEYS:
            break
        pattern = HOST_FAILURE_FACTS.get(key)
        if pattern is None or not pattern.fullmatch(value):
            break
        facts[key] = int(value)
    return {key: facts[key] for key in _ADMISSION_FACT_KEYS if key in facts}


def _admission_log_facts(facts):
    """Fixed-order closed facts for the host log (missing keys print 0)."""
    return ' '.join('%s=%d' % (key, facts.get(key, 0)) for key in _ADMISSION_FACT_KEYS)


# Fixed JSON lines the managed engine bootstrap prints before it refuses to
# start an engine (agent_hub_host.opencode_auth). Their reason codes only.
ENGINE_PREFLIGHT_EVENTS = {'opencode_auth_check_unavailable': 'engine_auth_check_unavailable',
                           'opencode_auth_expired': 'engine_auth_expired'}
_CLAUDE_AUTH_FAILURE_PATTERNS = (
    'oauth session expired',
    'not logged in',
    'login expired',
    'please run /login',
    'run /login',
)
_CLAUDE_QUOTA_FAILURE_PATTERNS = (
    'quota_exhausted',
    'quota exhausted',
    'usage limit',
    'weekly limit',
    'weeklylimit',
    'limit to reset',
    'limit will reset',
    'you have hit your',
    "you've reached your limit",
    'you have reached your limit',
    'reached your limit',
    'rate limit',
    'rate_limit',
    'too many requests',
    'over quota',
    'quota exceeded',
    'credit balance is too low',
)
# Intake f4575aca: Antigravity reports its per-model exhaustion as
# "Individual quota reached", which matches none of the Claude-focused
# patterns above. Map it to quota_exhausted too, so Hub gates the engine on
# that machine instead of retrying it.
_ANTIGRAVITY_QUOTA_FAILURE_PATTERNS = (
    'individual quota',
    'individual_quota',
)


# Intake f488c75c AC3: an engine whose bootstrap refused to start (e.g. the go
# engine's OpenCode auth preflight on DESKTOP-FP4OP26) is gated out of this
# host's advertised engines until a real health check passes (no wall-clock
# auto-expiry). Re-probe held engines periodically in the background.
ENGINE_PREFLIGHT_HOLD_S = 30 * 60
ENGINE_PREFLIGHT_PROBE_INTERVAL_S = 5 * 60
PGX_PROBE_INTERVAL_S = 15
ENGINE_PREFLIGHT_EVENT_ENGINE = 'go'
_PREFLIGHT_FACT = re.compile(r'[a-z][a-z_]{0,39}')


def engine_preflight_facts(output):
    """Closed, secret-free facts (step/failure/exit_code) of the last bootstrap event."""
    for line in reversed((output or '').splitlines()[-64:]):
        line = line.strip()
        if not line.startswith('{"event"'):
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if not (isinstance(value, dict) and value.get('event') in ENGINE_PREFLIGHT_EVENTS):
            continue
        facts = [f'{key}={value[key]}' for key in ('step', 'failure')
                 if isinstance(value.get(key), str) and _PREFLIGHT_FACT.fullmatch(value[key])]
        if type(value.get('exit_code')) is int and -255 <= value['exit_code'] <= 255:
            facts.append(f"exit_code={value['exit_code']}")
        return facts
    return None


def engine_preflight_failure(output):
    """Typed engine auth/preflight refusal from a task's stdout, else None.

    Only a whole line that is exactly one bootstrap event object counts for
    structured events; Claude auth-expired/logged-out banners also map to
    engine_auth_expired, and Claude quota/usage-limit banners map to
    quota_exhausted (quota wins over auth). The line's other fields are never forwarded."""
    for line in reversed((output or '').splitlines()[-64:]):
        line = line.strip()
        lower = line.lower()
        if any(pattern in lower for pattern in _CLAUDE_QUOTA_FAILURE_PATTERNS) \
                or any(pattern in lower for pattern in _ANTIGRAVITY_QUOTA_FAILURE_PATTERNS):
            return 'quota_exhausted'
        if any(pattern in lower for pattern in _CLAUDE_AUTH_FAILURE_PATTERNS):
            return 'engine_auth_expired'
        if not line.startswith('{"event"'):
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and value.get('event') in ENGINE_PREFLIGHT_EVENTS:
            return ENGINE_PREFLIGHT_EVENTS[value['event']]
    return None


def closed_host_failure(error, fallback="host_operation_failed"):
    """Fixed typed codes only; never coerce exceptions or arbitrary attributes.

    A refusal raised as "<code> key=value ..." keeps its typed code and only the
    whitelisted facts, so the session detail names the real host error (fail
    loudly) instead of collapsing to the generic host_operation_failed.
    """
    code, facts = None, []
    if type(error) in (ValueError, RuntimeError) and len(error.args) == 1 and type(error.args[0]) is str:
        code, *rest = error.args[0].split(' ') or ['']
        if code in HOST_FAILURE_DETAILS and code != error.args[0]:
            # Facts lead the message; stop at the first other token so free
            # text after a path (spaces, lock reasons) can never supply facts.
            for token in rest:
                key, sep, value = token.partition('=')
                if not (sep and key in HOST_FAILURE_FACTS and HOST_FAILURE_FACTS[key].fullmatch(value)):
                    break
                facts.append(f'{key}={value}')
    elif type(error) is ApiError and type(error.code) is str:
        code = error.code
    reason = code if type(code) is str and code in HOST_FAILURE_DETAILS else fallback
    detail = HOST_FAILURE_DETAILS[reason]
    if reason == code and facts:
        detail = f"{detail} ({' '.join(facts[:MAX_HOST_FAILURE_FACTS])})"
    elif reason == fallback == 'host_operation_failed':
        # Exception text is private (5d97ab95); the class from a closed set is not.
        kind = next((name for name, cls in (('timeout', (subprocess.TimeoutExpired, TimeoutError)), ('os_error', OSError),
                                            ('runtime_error', RuntimeError), ('value_error', ValueError),
                                            ('key_error', (KeyError, IndexError, TypeError))) if isinstance(error, cls)), 'unclassified')
        detail = f"{detail} (error_class={kind})"
    return reason, detail

def native_control_error(error):
    """Closed metadata only; never stringify exception messages or attributes."""
    if isinstance(error, subprocess.TimeoutExpired):
        return 'timeout'
    if isinstance(error, json.JSONDecodeError):
        return 'invalid_response'
    if type(error) is RuntimeError and len(error.args) == 1 and type(error.args[0]) is str:
        return {'native_command_failed':'native_nonzero', 'invalid_native_status':'invalid_response',
                'native_identity_mismatch':'identity_mismatch', 'capture_fence_conflict':'identity_mismatch',
                'capture_identity_unavailable':'unavailable', 'task_output_unavailable':'unavailable'}.get(error.args[0], 'unknown')
    if isinstance(error, OSError):
        return 'os_error'
    return 'unknown'


def native_control_step(diagnostic, stage, operation, *args, **kwargs):
    if diagnostic is not None:
        diagnostic.update(native_control_stage=stage, native_control_error='unknown')
    try:
        return operation(*args, **kwargs)
    except Exception as error:
        if diagnostic is not None:
            diagnostic['native_control_error'] = native_control_error(error)
        raise


def _due_engine_probes(bridge, now):
    engines = bridge.preflight_held_engines()
    # The self-hosted endpoint can disappear independently of the launcher.
    # Keep checking it between launches and while recovering from a hold.
    if 'pgx' in getattr(bridge, 'engines', ()):
        engines.add('pgx')
    last = getattr(bridge, '_engine_preflight_last_probe', None) or {}
    return {engine for engine in engines if engine not in last or now - last[engine] >= (
        PGX_PROBE_INTERVAL_S if engine == 'pgx' else ENGINE_PREFLIGHT_PROBE_INTERVAL_S)}


class Bridge:
    admission_queue_horizon_seconds = ADMISSION_QUEUE_HORIZON_SECONDS

    def __init__(self, client, journal, roots, engines, executable="a", runner=subprocess.run, launcher_config=None,machine_id=None,capabilities=None,workspaces=None,alert_observer=None):
        self.client, self.journal, self.runner = client, journal, runner
        self._alert_observer_spec = alert_observer
        self.roots = [Path(root).resolve(strict=True) for root in roots]
        self.advertisement = Advertisement(self.roots, capabilities, workspaces)
        self.engines = set(engines) | {"shell"}
        if 'pgx' in self.engines:
            # Never advertise a cold endpoint before the first successful probe.
            self._engine_preflight_holds = {'pgx': time.monotonic()}
        # The Hub picks a route; the host spawns it directly through aplexer.
        # The external launcher runtime is not consulted for admission or spawn.
        self.launcher = NativeLauncher(launcher_config or {}, runner, aplexer=executable, journal=journal)
        if not self.launcher.config.get('private_provider_homes'):
            self.engines.add('antigravity')
            self.engines.add('copilot')
        self._session_locks = {}
        self._inflight = set()
        self._inflight_commands = set()
        self._inflight_lock = threading.Lock()
        self.machine_id=machine_id
        self.budget_paused_until=0
        self.budget_safety_paused_until=0
        # Production physical-RAM sampler; lifecycle fixtures inject synthetic
        # samples here instead of reading the real host's memory.
        self.resource_sample = None
        self._unavailable_workspace_warnings=set()
        self._runtime_failure_reasons={}
        self.executable = shutil.which(executable) or str(Path(executable).resolve(strict=True))

    def native(self, *args, input=None, allow_failure=False, timeout=30, cwd=None):
        result = self.runner([self.executable, *args], input=input, text=True, encoding='utf-8', errors='replace',
                             capture_output=True, timeout=timeout, check=False, **({'cwd':cwd} if cwd is not None else {}))
        if result.returncode and not allow_failure:
            raise RuntimeError("native_command_failed")
        if len(result.stdout) > 262144:
            raise RuntimeError("native_response_too_large")
        return result

    def lookup(self, selector, expected=None, *, timeout=30):
        result = self.native("status", selector, "--json", allow_failure=True, timeout=timeout)
        if result.returncode:
            return self.launcher.retired(selector, dict(expected)) if expected else None
        row = json.loads(result.stdout)
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise RuntimeError("invalid_native_status")
        if expected:
            workspace = expected["workspace"]
            # Linux can retain the exact UUID, tag and path of an exited
            # native after its checkout is deleted. Stop and finish still
            # require their existing independent exit-code evidence.
            exited_identity = (sys.platform == "linux" and isinstance(workspace, str)
                               and Path(workspace).is_absolute()
                               and row.get("workspace") in (workspace, workspace + " (deleted)")
                               and row.get("phase", row.get("state")) == "exited"
                               and row.get("worker_alive") is False
                               and row.get("containment_empty") is True
                               and native_returncode(row.get("exit")) is not None)
            if (row["id"] != selector or row.get("tag") != expected["tag"]
                    or not (exited_identity or same_workspace(row.get("workspace"), workspace))):
                raise RuntimeError("native_identity_mismatch")
        return row

    # Intake 4b6f6d3f AC1: on DESKTOP-FP4OP26 the post-start `aplexer status`
    # sometimes exceeded 30 s under load. The raw TimeoutExpired aborted a native
    # that had started and was reported as host_operation_failed
    # (stage=host_launch_uncertain error_class=timeout). Re-observe the started
    # native with growing bounds before giving up, and then give up typed.
    LAUNCH_CONFIRM_TIMEOUTS = (30, 60, 90)

    def confirm_launched(self, native_id, expected):
        for index, timeout in enumerate(self.LAUNCH_CONFIRM_TIMEOUTS):
            try:
                return (self.lookup(native_id, expected) if index == 0
                        else self.lookup(native_id, expected, timeout=timeout))
            except subprocess.TimeoutExpired:
                logging.getLogger(__name__).warning(
                    'Native status timed out after start native=%s attempt=%s timeout_s=%s',
                    native_id, index + 1, timeout)
        raise RuntimeError('launch_outcome_uncertain')

    def validate_launch(self, offer):
        if (not re.fullmatch(r"[A-Za-z0-9-]{1,80}", str(offer.get("session_id", "")))
                or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,120}", str(offer.get("operation_id", "")))):
            raise ValueError("invalid_offer_identity")
        epoch = offer.get("epoch")
        if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 1:
            raise ValueError("invalid_offer_epoch")
        if offer.get("claimed") is True:
            saved = self.journal.db.execute("SELECT session_id,epoch FROM launches WHERE operation_id=?", (offer["operation_id"],)).fetchone()
            if not saved or saved["session_id"] != offer["session_id"] or saved["epoch"] != epoch:
                raise ValueError("claimed_offer_without_local_intent")
        elif not isinstance(offer.get("expires_at"), (int, float)) or offer["expires_at"] <= time.time() * 1000:
            raise ValueError("offer_expired")
        launch = offer.get("launch")
        if not isinstance(launch, dict):
            raise ValueError("launch_specification_required")
        raw_workspace = launch.get("workspace")
        try:
            if (isinstance(raw_workspace, str) and raw_workspace.casefold() == "scratch"
                    and self.advertisement.resolve_alias(raw_workspace) is None):
                workspace = self.resolve_workspace(raw_workspace, session_id=offer.get("session_id"))
            else:
                clone_url = launch.get("repository_clone_url")
                workspace = (self.resolve_workspace(raw_workspace, clone_url=clone_url) if clone_url is not None
                             else self.resolve_workspace(raw_workspace))
        except ValueError as exc:
            if not (type(exc) is ValueError and len(exc.args) == 1
                    and type(exc.args[0]) is str and exc.args[0] == "workspace_unavailable"):
                raise
            workspace = self._unwrap_missing_implement_worktree(
                launch.get("workspace"),
                launch.get("purpose"),
                offer.get("intake_id"),
                offer.get("project_id"),
            )
            if workspace is None:
                raise
        engine = launch.get("engine")
        if engine not in self.engines:
            raise ValueError("engine_not_allowed")
        prompt = launch.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode()) > 16384:
            raise ValueError("invalid_prompt")
        model = launch.get("model")
        if model is not None and (not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9_./:-]{1,120}", model)):
            raise ValueError("invalid_model")
        timeout = launch.get("timeout_seconds", 1800)
        if isinstance(timeout, bool) or not isinstance(timeout, int) or not 60 <= timeout <= MAX_TASK_TIMEOUT_SECONDS:
            raise ValueError("invalid_task_timeout")
        memory = {}
        if 'memory_mb' in launch:
            memory_mb = launch['memory_mb']
            if type(memory_mb) is not int or not 1 <= memory_mb <= resource_admission.MAX_SESSION_MEMORY_MB:
                raise ValueError('invalid_session_memory')
            memory['memory_mb'] = memory_mb
        with_goal=launch.get('with_goal',False)
        effort=launch.get('effort')
        if type(with_goal) is not bool or (with_goal and not launch.get('interactive')):raise ValueError('invalid_goal_mode')
        if effort is not None and effort not in {'low','medium','high','xhigh','max'}:raise ValueError('invalid_effort')
        supported=self.launcher.capabilities().get(engine,set())
        if any(needed and capability not in supported for capability,needed in [('headless',not launch.get('interactive')),('interactive',launch.get('interactive')),('goal',with_goal),('effort',effort is not None)]):raise ValueError('launcher_capability_unavailable_'+next(c for c,n in [('headless',not launch.get('interactive')),('interactive',launch.get('interactive')),('goal',with_goal),('effort',effort is not None)] if n and c not in supported))
        managed = {}
        if 'managed_credential_label' in launch:
            if (launch['managed_credential_label'] != 'hub-claude' or engine != 'claude' or model != 'opus'
                    or effort != 'medium' or launch.get('interactive') or with_goal or offer.get('account_id') != 'claude'
                    or not isinstance(offer.get('request_digest'), str) or not re.fullmatch('[0-9a-f]{64}',offer['request_digest'])
                    or not isinstance(self.machine_id,str) or not self.machine_id):
                raise ValueError('invalid_managed_credential_route')
            try:
                ready = self.launcher.managed_claude_readiness()
            except Exception:
                ready = None
            if not ready:
                raise ValueError('managed_exec_unavailable')
            managed = {'managed_credential_label':'hub-claude','account_id':'claude',
                       'request_digest':offer['request_digest'],'machine_id':self.machine_id}
        return {"workspace": str(workspace), "engine": engine, "model": model,
                "prompt": prompt, "interactive": bool(launch.get("interactive", False)), "timeout_seconds": timeout,
                'with_goal':with_goal,'effort':effort,**memory,**managed}

    def _unwrap_missing_implement_worktree(self, value, purpose, intake_id, project_id):
        if (not isinstance(value, str)
                or purpose not in {None, "implement", "fix"}
                or not isinstance(intake_id, str)
                or not isinstance(project_id, str)):
            return None
        candidate = Path(value)
        if not (candidate.is_absolute() or re.match(r"^[A-Za-z]:[\\/]", value)):
            return None
        unwrapped = unwrap_hub_worktree_path(candidate)
        if unwrapped == candidate:
            return None
        try:
            _, expected_digest, _ = _identity_and_ref(intake_id, project_id)
            parent = unwrapped.resolve(strict=True)
        except (OSError, ValueError):
            return None
        # Keep the digest check for named intake worktrees so a foreign
        # 64-hex worktree path cannot be redirected; detached worktrees carry
        # per-launch hashes rather than the intake digest.
        if re.fullmatch(r"[0-9a-f]{64}", candidate.name) and candidate.name != expected_digest:
            return None
        if (parent.is_dir()
                and any(parent.is_relative_to(root) for root in self.roots)):
            return parent
        return None

    def _scratch_root(self):
        return (self.journal.directory / "scratch").resolve()

    def _is_allowed_workspace_path(self, workspace):
        if any(workspace.is_relative_to(root) for root in self.roots):
            return True
        scratch_root = self._scratch_root()
        return scratch_root.is_dir() and workspace.is_relative_to(scratch_root)

    def resolve_workspace(self, value, session_id=None, clone_url=None):
        if not isinstance(value, str) or not value or len(value) > 1024 or "\0" in value:
            raise ValueError("invalid_workspace")
        candidate = Path(value)
        if candidate.is_absolute() or re.match(r"^[A-Za-z]:[\\/]", value):
            try:
                workspace = candidate.resolve(strict=True)
            except OSError:
                raise ValueError("workspace_unavailable") from None
            if not workspace.is_dir():
                raise ValueError("workspace_unavailable")
            if not self._is_allowed_workspace_path(workspace):
                raise ValueError("workspace_outside_allowlist")
            return workspace
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value):
            raise ValueError("invalid_workspace")

        # New repository-only starts carry a reserved qualified token. The host
        # re-reads the checkout's Git metadata for every launch; older hosts
        # without this mapping cannot pass the server's strict workspace match.
        if QUALIFIED_WORKSPACE.fullmatch(value.lower()):
            if value != value.lower():
                raise ValueError("workspace_identity_unavailable")
            if clone_url is not None and self.advertisement.repository_missing(value):
                # repo-clone:v1: Hub placed this start here although no checkout
                # exists; clone the exact registry origin under the first root,
                # then resolve from a fresh observation like any other checkout.
                clone_repository(self.roots, value, clone_url,
                                 runner=getattr(self, 'repository_clone_runner', subprocess.run))
            return self.advertisement.resolve_repository(value)

        alias = self.advertisement.resolve_alias(value)
        if alias is not None:
            return alias

        if value.casefold() == "scratch":
            scratch_root = self._scratch_root()
            leaf = session_id if isinstance(session_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", session_id) else "shared"
            workspace = (scratch_root / leaf).resolve()
            if not workspace.is_relative_to(scratch_root):
                raise ValueError("invalid_workspace")
            workspace.mkdir(parents=True, exist_ok=True)
            return workspace

        # Enrolled roots may name one workspace directly or contain several
        # named workspace directories. Prefer an exact root label when present.
        exact = [root for root in self.roots if root.name.casefold() == value.casefold()]
        candidates = exact or [root / value for root in self.roots]
        matches = {}
        for path in candidates:
            try:
                workspace = path.resolve(strict=True)
            except OSError:
                continue
            if workspace.is_dir() and any(workspace.is_relative_to(root) for root in self.roots):
                matches[str(workspace)] = workspace
        def _names(paths):
            paths = list(paths)
            ok = lambda n: bool(re.fullmatch(r'[A-Za-z0-9_.-]{1,40}', n or ''))
            def label(p, depth):
                parts = list(p.parts)[-(depth + 1):]
                return '-'.join(parts)
            # Distinct paths sharing a label gain parent components until unique; leftovers get an ordinal.
            depth = 0
            labels = {str(p): label(p, 0) for p in paths}
            while depth < 4 and len(set(labels.values())) < len(labels):
                depth += 1
                dup = {v for v in labels.values() if list(labels.values()).count(v) > 1}
                labels = {str(p): (label(p, depth) if labels[str(p)] in dup else labels[str(p)]) for p in paths}
            seen = {}
            names = set()
            for p in sorted(paths, key=str):
                name = labels[str(p)]
                if list(labels.values()).count(name) > 1:
                    seen[name] = seen.get(name, 0) + 1
                    name = f"{name}-{seen[name]}"
                if ok(name):
                    names.add(name)
            return ','.join(sorted(names)[:8])
        if len(matches) > 1:
            names = _names(matches.values())
            raise ValueError("workspace_label_ambiguous" + (f" candidates={names}" if names else ""))
        if not matches:
            available = []
            for root in self.roots:
                available.append(root)
                try:
                    available.extend(child for child in sorted(root.iterdir()) if child.is_dir())
                except OSError:
                    pass
            names = _names(available)
            raise ValueError("workspace_label_unavailable" + (f" candidates={names}" if names else ""))
        return next(iter(matches.values()))

    def child_context(self,offer,launch):
        if not self.machine_id:raise RuntimeError('host_identity_required')
        expected={key:offer[key] for key in ('session_id','operation_id','epoch','intake_id','project_id')}
        expected.update(machine_id=self.machine_id,actor='session:'+offer['session_id'])
        root=Path(launch['workspace'])
        directory=root/'.local/hub2-contexts'
        if not directory.resolve().is_relative_to(root):raise RuntimeError('child_context_path_untrusted')
        path=directory/(offer['session_id']+'-'+str(offer['epoch'])+'.json')
        if path.is_symlink():raise RuntimeError('child_context_path_untrusted')
        if path.exists():
            with path.open('rb') as stream:raw=stream.read(16385)
            if len(raw)>16384:raise RuntimeError('child_context_unverified')
            config=json.loads(raw)
        else:
            reply=self.client.request('POST',f"/api/sessions/{offer['session_id']}/credentials",{'epoch':offer['epoch'],'operation_id':offer['operation_id']})
            if any(reply.get(key)!=value for key,value in expected.items()):raise RuntimeError('child_context_binding_unverified')
            config={'server':self.client.base_url,'token':reply.get('token'),'expires_at':reply.get('expires_at',0)/1000,'worker':expected}
        if config.get('server')!=self.client.base_url or config.get('worker')!=expected or not isinstance(config.get('token'),str) or not 32<=len(config['token'])<=256 or not time.time()<config.get('expires_at',0)<=time.time()+launch['timeout_seconds']+5:
            raise RuntimeError('child_context_unverified')
        save_config(path,config)
        return str(path)

    def is_session_dead(self, session_id):
        if not isinstance(session_id, str) or not session_id:
            return False
        row = self.journal.db.execute(
            'SELECT state FROM launches WHERE session_id=?', (session_id,)
        ).fetchone()
        if row is not None:
            state = row['state']
            if state in {'exited', 'stopped_before_dispatch', 'launch_failed_unconfirmed', 'launch_failed_reported'}:
                return True
            if state in {'pending_admission', 'launching', 'running', 'aborting', 'deadline_stopping'}:
                return False
        try:
            reply = self.client.request('GET', f'/api/sessions/{session_id}')
        except ApiError as err:
            return err.status == 404
        except Exception:
            return False
        session = reply.get('session') if isinstance(reply, dict) else None
        if isinstance(session, dict):
            state = session.get('state')
            if state in {'stopped', 'finished', 'failed', 'refused', 'cancelled', 'expired', 'dead'}:
                return True
            if state in {'queued', 'held', 'offered', 'claimed', 'starting', 'running', 'uncertain'}:
                return False
        return False

    def reconcile_offer_ack(self, offer, workspace_binding):
        session = offer['session_id']
        try:
            reply = self.client.request('GET', f'/api/sessions/{session}?claim_status=1', timeout=5)
        except (ApiError, OSError):
            reply = {}
        status = reply.get('session') if isinstance(reply, dict) else None
        if (isinstance(status, dict) and status.get('id') == session
                and status.get('operation_id') == offer['operation_id']
                and status.get('epoch') == offer['epoch']
                and (status.get('state') == 'claimed'
                     or (status.get('state') == 'running' and offer.get('recovery_native_id')
                         and status.get('native_id') == offer['recovery_native_id']))
                and status.get('claim_confirmed') is True
                and status.get('workspace_binding') == workspace_binding):
            logging.getLogger(__name__).info('Offer ACK recovered from Hub status session=%s', session)
            return workspace_binding is not None
        raise OfferAcknowledgementInterrupted('claim_ack_unverified')

    def offer(self, offer, acknowledge=None):
        db = self.journal.db
        session, epoch = offer.get('session_id'), offer.get('epoch')
        if 'recovery_native_id' in offer:
            prior = db.execute('SELECT * FROM launches WHERE operation_id=?', (offer.get('operation_id'),)).fetchone()
            recovery_native = offer.get('recovery_native_id')
            if (offer.get('claimed') is not True or not isinstance(recovery_native, str)
                    or not UUID_RE.fullmatch(recovery_native) or not prior
                    or prior['session_id'] != session or prior['epoch'] != epoch
                    or prior['native_id'] != recovery_native):
                raise ValueError('native_reconciliation_required')
        if isinstance(session, str) and type(epoch) is int and 1 <= epoch <= 2**63 - 1:
            if db.execute('SELECT 1 FROM stop_fences WHERE session_id=? AND epoch>=?', (session, epoch)).fetchone():
                return None
        launch = self.validate_launch(offer)
        prior = self.journal.db.execute('SELECT workspace,state FROM launches WHERE operation_id=?', (offer['operation_id'],)).fetchone()
        if prior and prior['state'] != 'pending_admission':
            # Reconciliation after an upgrade must never relocate a live worker.
            workspace = Path(prior['workspace'])
            source = Path(launch['workspace'])
            if workspace != source and not workspace.is_relative_to(source / '.local' / 'hub-worktrees'):
                raise ValueError('offer_fence_conflict')
        else:
            workspace = prepare_workspace(
                launch['workspace'],
                offer['launch'].get('purpose'),
                offer.get('intake_id'),
                offer.get('project_id'),
                session_is_dead=self.is_session_dead,
                allowed_roots=self.roots,
                intake_worktree=offer['launch'].get('intake_worktree'),
                exact_cwd=offer['launch'].get('exact_cwd') is True,
                launch_key=offer.get('session_id'),
                no_branch_projects=self._no_branch_projects(),
            )
        launch['workspace'] = str(workspace)
        requested_workspace = offer['launch']['workspace']
        workspace_binding = ({'version': 1, 'requested_workspace': requested_workspace,
                              'resolved_workspace': launch['workspace']}
                             if launch['workspace'] != requested_workspace or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', requested_workspace)
                             else None)
        def acknowledge_workspace():
            try:
                if workspace_binding is None:
                    return acknowledge(session, epoch)
                return acknowledge(session, epoch, workspace_binding)
            except OfferAcknowledgementInterrupted:
                return self.reconcile_offer_ack(offer, workspace_binding)
        digest = hashlib.sha256(canonical(launch).encode()).hexdigest()
        operation, session, epoch = offer["operation_id"], offer["session_id"], offer["epoch"]
        previous=db.execute('SELECT * FROM launches WHERE session_id=?',(session,)).fetchone()
        if previous and previous['operation_id']!=operation:
            if previous['state']!='pending_admission' or previous['native_id'] or epoch<=previous['epoch']:
                raise ValueError('native_reconciliation_required')
            with db:
                changed = db.execute(
                    "UPDATE launches SET operation_id=?,epoch=?,digest=?,workspace=?,tag=?,interactive=?,runtime_deadline=NULL "
                    "WHERE session_id=? AND operation_id=? AND epoch=? AND state='pending_admission' AND native_id IS NULL",
                    (operation, epoch, digest, launch['workspace'], 'task-hub2-'+session, int(launch['interactive']),
                     session, previous['operation_id'], previous['epoch']))
                if changed.rowcount != 1:
                    return None
        launch_reaper.remember(self.journal, operation, offer.get("expires_at"))
        prior = db.execute("SELECT * FROM launches WHERE operation_id=?", (operation,)).fetchone()
        if prior:
            if prior["session_id"] != session or prior["digest"] != digest or epoch < prior["epoch"]:
                raise ValueError("offer_fence_conflict")
            if epoch > prior["epoch"]:
                # A new fence cannot adopt a process under the old fence automatically.
                raise ValueError("native_reconciliation_required")
            if prior['state'] in {'stopped_before_dispatch', 'launch_failed_unconfirmed', 'launch_failed_reported'}:
                return None
            recovery_native = offer.get('recovery_native_id')
            if recovery_native is not None and recovery_native != prior['native_id']:
                raise ValueError('native_reconciliation_required')
            if prior['state']=='exited':
                if workspace_binding and acknowledge and recovery_native == prior['native_id']:
                    self.repair_label_finish(prior, workspace_binding, acknowledge_workspace, launch['timeout_seconds'])
                return prior['native_id']
            if prior['state'] == 'launching':
                if prior['native_dispatch_started'] == 0:
                    self.settle_undispatched_launch(prior)
                    return None
                self.abort_launch(operation)
                raise RuntimeError('native_abort_pending')
            if acknowledge and prior['state']!='pending_admission':
                acknowledge_workspace()
            native = None
            if prior['state']=='aborting':
                raise RuntimeError('native_abort_pending')
            if prior["state"] != "pending_admission" and prior["native_id"]:
                native = self.lookup(prior["native_id"], prior)
            if not native and prior["state"] != "pending_admission":
                raise RuntimeError("launch_outcome_uncertain")
        else:
            task_id = "hub2-" + session
            tag = "task-" + task_id
            with db:
                changed = db.execute(
                    "INSERT INTO launches(operation_id,session_id,epoch,digest,workspace,tag,native_id,state,interactive,runtime_deadline) "
                    "SELECT ?,?,?,?,?,?,NULL,'pending_admission',?,NULL "
                    "WHERE NOT EXISTS(SELECT 1 FROM stop_fences WHERE session_id=? AND epoch>=?)",
                    (operation, session, epoch, digest, launch["workspace"], tag, int(launch["interactive"]), session, epoch))
                if changed.rowcount != 1:
                    return None
        if not prior or prior["state"] == "pending_admission":
            task_id, tag = "hub2-" + session, "task-hub2-" + session
            launch['worker_context']={key:offer[key] for key in ('session_id','epoch','intake_id','project_id')}
            launch['worker_context']['machine_id']=self.machine_id
            routes = self.launcher.config.get('routes') or {}
            provider = routes.get(launch['engine'], {}).get('provider')
            no_auth_pgx = launch['engine'] == provider == offer.get('account_id') == 'pgx'
            if launch['engine']!='shell' and not no_auth_pgx and not launch.get('managed_credential_label'):
                if self.launcher.config.get('private_provider_homes', False):
                    from .providers import provision
                    launch['provider_home']=provision(self.client,offer,launch,self.journal.directory,routes)
                elif provider == 'claude' and self._central_claude_active():
                    from .providers import provision
                    launch['provider_home']=provision(self.client,offer,launch,self.journal.directory,routes,smoke=False)
            if acknowledge:
                acknowledge_workspace()
            # The accepted claim already admitted this generation. The worker
            # context carries the server-issued expiry; persist it for host-side
            # containment without an additional admission RPC or CLI flag.
            launch['child_config_file']=self.child_context(offer,launch)
            launch['runtime_deadline']=round(json.loads(Path(launch['child_config_file']).read_text(encoding='utf-8'))['expires_at']*1000)
            launch['client']=self.client
            launch['session_id']=session
            launch['operation_id']=operation
            launch['epoch']=epoch
            launch['attempt_label'] = self.attempt_label(session, operation, epoch)
            launch['before_native_dispatch'] = lambda: self.mark_native_dispatch(operation, session, epoch, launch)
            launch['native_dispatch_not_invoked'] = self.settle_pre_runner_refusal
            launch['native_host_admission_wait'] = lambda: self.wait_host_admission(operation, session, epoch)
            launch['native_identity_observed'] = lambda native_id: self.bind_dispatched_native(operation, session, epoch, native_id)
            with db:
                changed = db.execute(
                    "UPDATE launches SET state='launching',runtime_deadline=?,native_dispatch_started=0 "
                    "WHERE operation_id=? AND session_id=? AND epoch=? AND state='pending_admission' AND native_id IS NULL "
                    "AND NOT EXISTS(SELECT 1 FROM stop_fences WHERE session_id=? AND epoch>=?)",
                    (launch['runtime_deadline'], operation, session, epoch, session, epoch))
                if changed.rowcount != 1:
                    return None
            try:
                receipt = self.launcher.launch(task_id, launch)
                native = self.confirm_launched(receipt["session_id"], {"tag": tag, "workspace": launch["workspace"]})
                if not native or native["id"] != receipt["session_id"]:
                    raise RuntimeError("launch_outcome_uncertain")
            except Exception as error:
                current = db.execute("SELECT * FROM launches WHERE operation_id=? AND epoch=?", (operation,epoch)).fetchone()
                throttled = isinstance(error, ApiError) and error.retry_at
                if current and current['state']=='stopped_before_dispatch':
                    if throttled:
                        raise
                    return None
                reason, detail = closed_host_failure(error)
                # Raw exception text can embed native argv, credentials or prompts.
                logging.getLogger(__name__).error(
                    'Native launch failed session=%s error_type=%s reason=%s detail=%s\n'
                    'Traceback (most recent call last):\n%s',
                    session, type(error).__name__, reason, detail,
                    ''.join(traceback.format_tb(error.__traceback__)))
                if current and current['native_dispatch_started']==0:
                    self.settle_undispatched_launch(current, error)
                    if throttled:
                        raise
                    return None
                self.abort_launch(operation)
                raise
            with db:
                db.execute("UPDATE launches SET native_id=?,state='running' WHERE operation_id=?",
                           (native["id"], operation))
        row = db.execute("SELECT * FROM launches WHERE operation_id=?", (operation,)).fetchone()
        if row["state"] == "prompt_pending":
            raise RuntimeError("prompt_delivery_uncertain")
        if row["state"] == "exited":
            return native["id"]
        activity = self._first_activity_source(row, native['id'], native)
        self.journal.emit(f"started:{operation}:{epoch}", f"/api/sessions/{session}/started",
                          {"operation_id": operation, "epoch": epoch, "native_id": native["id"],
                           "first_activity_supported": True,
                           **({'first_activity_source': activity} if activity else {})})
        return native["id"]

    def repair_label_finish(self, row, binding, acknowledge, timeout_seconds):
        """One exact frozen terminal receipt, after a durable binding ACK echo.

        No native command is used: state=exited and this private receipt were
        committed together only after reconcile's native identity/retirement
        checks. The original body and idempotency key are never rewritten.
        """
        if row['workspace_repair_digest'] is not None:
            return
        native_id = row['native_id']
        if not isinstance(native_id, str) or not UUID_RE.fullmatch(native_id):
            return
        key, path = 'finish:' + row['operation_id'], f"/api/sessions/{row['session_id']}/finish"
        pending = self.journal.db.execute('SELECT * FROM outbox WHERE key=?', (key,)).fetchone()
        receipt = pending or self.journal.db.execute(
            "SELECT * FROM outbox_dead_letters WHERE key=? AND status=409 AND reason='unqualified_native_exit_evidence'", (key,)).fetchone()
        if not receipt or receipt['path'] != path or len(receipt['payload'].encode()) > 12288:
            return
        try:
            def unique_object(pairs):
                value = {}
                for key, item in pairs:
                    if key in value:
                        raise ValueError('duplicate_terminal_field')
                    value[key] = item
                return value
            body = json.loads(receipt['payload'], object_pairs_hook=unique_object)
            evidence = body['evidence']
            identity, exit_info, deadline = evidence['native_identity'], evidence['native_exit'], evidence['native_deadline']
            code, exited = native_returncode(exit_info), exit_info.get('exited_at_ms')
            now = int(time.time()*1000)
            if (body.get('operation_id') != row['operation_id'] or type(body.get('epoch')) is not int
                    or body['epoch'] != row['epoch'] or body.get('native_id') != native_id
                    or body.get('native_exit_confirmed') is not True or type(body.get('exit_code')) is not int
                    or ('launch_failed' in body and type(body['launch_failed']) is not bool)
                    or body['exit_code'] != code or evidence.get('source') not in {'aplexer_status', 'aplexer_retirement'}
                    or evidence.get('containment_empty') is not True or identity.get('id') != native_id
                    or identity.get('tag') != row['tag'] or row['tag'] != 'task-hub2-' + row['session_id']
                    or identity.get('workspace') != row['workspace'] or binding['resolved_workspace'] != row['workspace']
                    or type(exited) is not int or exited < 1 or exited > now + 5000
                    or type(row['runtime_deadline']) is not int or deadline.get('deadline_ms') != row['runtime_deadline']
                    or type(deadline.get('exceeded')) is not bool
                    or exited < row['runtime_deadline'] - timeout_seconds*1000
                    or (deadline['exceeded'] and row['runtime_deadline'] > now)
                    or (exited >= row['runtime_deadline'] and deadline['exceeded'] is not True)):
                return
        except (ValueError, KeyError, TypeError, AttributeError):
            return
        # Old/delayed claim ACKs can match session+epoch without confirming
        # metadata. They must not consume the durable one-shot repair marker.
        if acknowledge() is not True:
            return
        digest = hashlib.sha256(receipt['payload'].encode()).hexdigest()
        with self.journal.db as db:
            current = db.execute('SELECT * FROM launches WHERE operation_id=?', (row['operation_id'],)).fetchone()
            if (not current or current['session_id'] != row['session_id'] or current['epoch'] != row['epoch']
                    or current['native_id'] != native_id or current['state'] != 'exited'
                    or current['digest'] != row['digest'] or current['workspace'] != row['workspace']
                    or current['tag'] != row['tag'] or current['runtime_deadline'] != row['runtime_deadline']
                    or current['workspace_repair_digest'] is not None):
                return
            source = db.execute('SELECT * FROM outbox WHERE key=?', (key,)).fetchone()
            if source and (source['path'] != path or source['payload'] != receipt['payload']):
                return
            if not source:
                source = db.execute("SELECT * FROM outbox_dead_letters WHERE key=? AND status=409 AND reason='unqualified_native_exit_evidence'", (key,)).fetchone()
                if not source or source['path'] != path or source['payload'] != receipt['payload']:
                    return
            db.execute('UPDATE launches SET workspace_repair_digest=? WHERE operation_id=?', (digest, row['operation_id']))
            db.execute('INSERT OR IGNORE INTO outbox VALUES(?,?,?)', (key, path, receipt['payload']))

    def attempt_label(self, session, operation, epoch):
        return hashlib.sha256(canonical([self.machine_id, session, operation, epoch]).encode()).hexdigest()

    def report_launch_queued(self, socket, offer, depth, cause, admission=None):
        """Tell the Hub this start is queued here (backpressure), so it leases it instead of failing it."""
        if socket is None or not isinstance(offer.get('session_id'), str) or type(offer.get('epoch')) is not int:
            return
        try:
            socket.send(offer_queued_frame(offer['session_id'], offer['epoch'], offer.get('operation_id'), depth, cause, admission))
        except Exception:
            logging.getLogger(__name__).warning('Launch queue report not sent session=%s', offer.get('session_id'))

    def mark_native_dispatch(self, operation, session, epoch, specification=None):
        """RAM-headroom refusal during a burst is backpressure: wait, report queued, retry.

        Each retry is a complete fresh admission (a refusal commits nothing).
        The wait never converts scarce headroom into a host_launch_queue_full
        refusal: while the launch can still start, every wait is reported to
        the Hub (which leases it per report, so the session stays queued
        instead of failing the intake as launch_failed) with the real
        headroom facts, and the retry continues until headroom frees. The
        wait is bounded by the launch's own runtime deadline and by the Hub
        queue horizon: past session expiry the launch can never run, so the
        wait ends with an offer_expired settlement and the ordinary expiry
        machinery (Hub launch timeout, host reaper, reconcile) owns the
        outcome. Other refusals (stop fence, sampler failure, bad caps)
        propagate unchanged.
        """
        wait_started = time.monotonic()
        next_report = 0.0
        while True:
            try:
                return self._admit_native_dispatch(operation, session, epoch, specification)
            except RuntimeError as error:
                message = str(error)
                if not message.startswith('host_launch_queue_full'):
                    raise
                facts = parse_admission_facts(message)
                if self._admission_wait_expired(operation, wait_started):
                    logging.getLogger(__name__).warning(
                        'Launch wait expired while waiting for RAM headroom session=%s %s',
                        session, _admission_log_facts(facts))
                    raise RuntimeError('offer_expired') from error
                if time.monotonic() >= next_report:
                    if facts:
                        logging.getLogger(__name__).info(
                            'Launch waiting for RAM headroom session=%s %s', session, _admission_log_facts(facts))
                    else:
                        logging.getLogger(__name__).info('Launch waiting for RAM headroom session=%s', session)
                    self.report_launch_queued(getattr(self, '_managed_socket', None),
                                              {'session_id': session, 'epoch': epoch, 'operation_id': operation}, 0, 'ram_headroom',
                                              facts or None)
                    next_report = time.monotonic() + LAUNCH_QUEUE_REPORT_SECONDS
            time.sleep(min(ADMISSION_RETRY_SECONDS, max(0.0, self._admission_wait_remaining(operation, wait_started))))

    def wait_host_admission(self, operation, session, epoch):
        """Wait before retrying a start that aplexer's host-wide limits refused.

        Same backpressure as the RAM wait: the Hub keeps the session queued
        instead of failing it. Raises when the launch was stopped or expired,
        so the caller settles it as never dispatched."""
        row = self.journal.db.execute(
            'SELECT state,runtime_deadline,EXISTS(SELECT 1 FROM stop_fences WHERE session_id=? AND epoch>=?) AS fenced '
            'FROM launches WHERE operation_id=?', (session, epoch, operation)).fetchone()
        if row is None or row['state'] != 'launching' or row['fenced']:
            raise RuntimeError('native_dispatch_not_started')
        deadline = row['runtime_deadline']
        if type(deadline) is int and deadline / 1000.0 <= time.time():
            raise RuntimeError('offer_expired')
        logging.getLogger(__name__).info('Launch waiting for aplexer host limits session=%s', session)
        self.report_launch_queued(getattr(self, '_managed_socket', None),
                                  {'session_id': session, 'epoch': epoch, 'operation_id': operation}, 0, 'ram_headroom')
        time.sleep(ADMISSION_RETRY_SECONDS)

    def _admission_wait_remaining(self, operation, wait_started):
        """Seconds left before the RAM wait must end (horizon and session expiry)."""
        horizon_left = self.admission_queue_horizon_seconds - (time.monotonic() - wait_started)
        try:
            row = self.journal.db.execute('SELECT runtime_deadline FROM launches WHERE operation_id=?',
                                          (operation,)).fetchone()
        except Exception:
            row = None
        deadline = row['runtime_deadline'] if row is not None else None
        if type(deadline) is int:
            return min(horizon_left, deadline / 1000.0 - time.time())
        return horizon_left

    def _admission_wait_expired(self, operation, wait_started):
        """True when the RAM wait has outlived the launch (session expiry or Hub queue horizon)."""
        return self._admission_wait_remaining(operation, wait_started) <= 0

    def _admit_native_dispatch(self, operation, session, epoch, specification=None):
        """Admission and the durable 0->1 dispatch marker commit atomically.

        The physical available-RAM sample, the conservative uncovered inflight
        reservation sum, the attempt's reservation and the original marker CAS
        share one BEGIN IMMEDIATE transaction, so concurrent same-journal
        launches cannot spend the same headroom. Returns the short
        original-monotonic dispatch permit for the pre-runner freshness check."""
        return resource_admission.admit_dispatch(
            self, operation, session, epoch, (specification or {}).get('admission_caps'))

    def bind_dispatched_native(self, operation, session, epoch, native_id):
        with self.journal.db as db:
            changed = db.execute(
                "UPDATE launches SET native_id=? WHERE operation_id=? AND session_id=? AND epoch=? "
                "AND state='launching' AND native_dispatch_started=1 AND native_id IS NULL",
                (native_id, operation, session, epoch))
            if changed.rowcount != 1:
                raise RuntimeError('native_dispatch_fence_conflict')
            if db.execute('UPDATE resource_reservations SET native_id=? WHERE operation_id=? AND native_id IS NULL',
                          (native_id, operation)).rowcount != 1:
                raise RuntimeError('native_dispatch_fence_conflict')

    @staticmethod
    def _undispatched_failure_fields(error):
        if error is None:
            return {}
        reason, detail = closed_host_failure(error, 'native_dispatch_not_started')
        return {"failure_reason": reason, "detail": detail}

    def preflight_workspace(self, value):
        if not isinstance(value, str) or not value or len(value) > 1024 or "\0" in value:
            return {"ok": False, "reason": "invalid_workspace", "detail": "invalid workspace path"}
        candidate = Path(value)
        if candidate.is_absolute() or re.match(r"^[A-Za-z]:[\\/]", value):
            try:
                workspace = candidate.resolve(strict=True)
            except OSError:
                return {"ok": False, "reason": "workspace_unavailable", "detail": "path does not exist; Hub will not create it"}
            if not workspace.is_dir():
                return {"ok": False, "reason": "workspace_unavailable", "detail": "path does not exist; Hub will not create it"}
            if not self._is_allowed_workspace_path(workspace):
                return {"ok": False, "reason": "workspace_outside_allowlist", "detail": "workspace is outside enrolled roots"}
            return {"ok": True}
        return {"ok": True}

    def settle_pre_runner_refusal(self, permit, error):
        # NativeLauncher calls this only from the pre-runner verification
        # block. Keep the durable admission marker and settle the no-spawn
        # outcome in the same journal transaction that releases its allowance.
        self.settle_undispatched_launch({
            'operation_id': permit.operation_id, 'session_id': permit.session_id, 'epoch': permit.epoch,
        }, error, marker=1)

    def settle_undispatched_launch(self, row, error=None, *, marker=0):
        operation, session, epoch = row['operation_id'], row['session_id'], row['epoch']
        with self.journal.db as db:
            changed = db.execute(
                "UPDATE launches SET state='stopped_before_dispatch' WHERE operation_id=? AND session_id=? AND epoch=? "
                "AND state IN ('launching','aborting') AND native_dispatch_started=? AND native_id IS NULL",
                (operation, session, epoch, marker))
            if changed.rowcount != 1:
                return
            # Evidence-qualified no-dispatch settlement: release this exact
            # attempt's reservation in the same terminal transaction.
            resource_admission.release_reservation(db, operation, session, epoch)
            self.journal.enqueue(f"no-dispatch:{operation}:{epoch}", f"/api/sessions/{session}/finish",
                                 {"operation_id": operation, "epoch": epoch, "native_id": None,
                                  "launch_failed": True, "no_dispatch": True,
                                  **self._undispatched_failure_fields(error)})

    def settle_legacy_unobserved_launch(self, row, inventory):
        if (not isinstance(row['session_id'], str) or not re.fullmatch(r'[A-Za-z0-9-]{1,80}', row['session_id'])
                or not isinstance(row['operation_id'], str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,120}', row['operation_id'])
                or type(row['epoch']) is not int or row['epoch'] < 1 or row['tag'] != 'task-hub2-' + row['session_id']
                or not isinstance(row['workspace'], str) or len(row['workspace'].encode('utf-8')) > 1024):
            raise RuntimeError('legacy_launch_identity_unverified')
        evidence = inventory.absence_evidence(row['workspace'], row['tag'])
        if evidence is None:
            return
        operation, session, epoch = row['operation_id'], row['session_id'], row['epoch']
        payload = {'operation_id': operation, 'epoch': epoch, 'native_id': None,
                   'launch_failed': True, 'failure_kind': 'legacy_census_absent',
                   'native_outcome': 'unconfirmed', 'evidence': evidence}
        with self._inflight_lock:
            if session in self._inflight or not inventory.fresh():
                return
            with self.journal.db as db:
                changed = db.execute(
                    "UPDATE launches SET state='launch_failed_unconfirmed',legacy_failure_json=? "
                    "WHERE operation_id=? AND session_id=? AND epoch=? AND digest=? "
                    "AND workspace=? AND tag=? AND state=? AND state IN ('launching','aborting') "
                    "AND native_dispatch_started IS NULL AND native_id IS NULL",
                    (canonical(payload), operation, session, epoch, row['digest'], row['workspace'], row['tag'], row['state']))
                if changed.rowcount != 1:
                    return
                self.journal.enqueue(f"legacy-unobserved:{operation}:{epoch}", f"/api/sessions/{session}/finish", payload)

    def settle_legacy_census(self, inventory):
        rows = self.journal.db.execute("SELECT * FROM launches WHERE state='aborting' AND native_dispatch_started IS NULL "
                                       "AND native_id IS NULL LIMIT 1000").fetchall()
        for row in rows:
            try:
                self.settle_legacy_unobserved_launch(row, inventory)
            except (RuntimeError, OSError, subprocess.SubprocessError):
                logging.getLogger(__name__).warning('Native census unusable; legacy launches remain unresolved')
                return

    def abort_launch(self,operation):
        with self.journal.db:
            self.journal.db.execute("UPDATE launches SET state='aborting' WHERE operation_id=? AND state='launching'",(operation,))

    @staticmethod
    def _workspace_is_available(workspace):
        if not isinstance(workspace, str) or not workspace:
            return False
        try:
            path = Path(workspace)
            return path.is_absolute() and path.is_dir()
        except (OSError, RuntimeError, TypeError, ValueError):
            return False

    def _warn_unavailable_workspace(self, row):
        session_id = row["session_id"]
        warnings = getattr(self, "_unavailable_workspace_warnings", None)
        if warnings is None:
            warnings = set()
            self._unavailable_workspace_warnings = warnings
        if session_id in warnings:
            return
        warnings.add(session_id)
        logging.getLogger(__name__).warning(
            "Hub2 host journal session %s has an unavailable workspace; leaving native state unresolved",
            session_id,
        )

    def _report_native_observation(self, row):
        """Best-effort fixed diagnostic, bounded once per attempt/socket."""
        session, operation, epoch = row['session_id'], row['operation_id'], row['epoch']
        if (not isinstance(session, str) or not re.fullmatch(r'[A-Za-z0-9-]{1,80}', session)
                or not isinstance(operation, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,120}', operation)
                or type(epoch) is not int or not 1 <= epoch <= 9007199254740991):
            return
        socket = getattr(self, '_managed_socket', None)
        if socket is None:
            return  # Connection setup immediately reconciles again with its socket.
        with _NATIVE_OBSERVATION_REPORT_LOCK:
            if socket is not getattr(self, '_managed_socket', None):
                return
            state = getattr(self, '_native_observation_reports', None)
            if state is None or state[0] is not socket:
                state = self._native_observation_reports = (socket, set())
            key = (session, operation, epoch)
            if key in state[1] or len(state[1]) >= _NATIVE_OBSERVATION_REPORT_LIMIT:
                return
            state[1].add(key)  # Failed transport retries on the next connection.
        try:
            socket.send(canonical({'type': 'host.error', 'stage': 'host_observation',
                'reason': 'native_observation_unverified', 'detail': 'native_observation_unverified',
                'session_id': session, 'operation_id': operation, 'epoch': epoch}))
        except (RuntimeError, ValueError, OSError):
            pass  # Diagnostic transport never converts UNKNOWN into a resolved row.

    def reconcile(self):
        launch_reaper.reap_expired_launches(self)
        missing_bindings = []
        rows = self.journal.db.execute("SELECT * FROM launches WHERE state IN ('running','aborting','deadline_stopping','launching') LIMIT 1001").fetchall()
        if len(rows) > 1000:
            raise RuntimeError("active_native_bound_exceeded")
        # Give one historical unresolved attempt per pass a rotating chance
        # at late identity or exit proof. Unbound attempts without a guard
        # reservation still use their original legacy reconciliation path.
        cursor = getattr(self, '_late_exit_cursor', 0)
        late_query = (
            "SELECT l.rowid AS late_cursor, l.* FROM launches l "
            "WHERE l.state IN ('expired_unconfirmed','native_absent') AND l.rowid>? "
            "AND (l.native_id IS NOT NULL OR (l.state='expired_unconfirmed' AND l.native_dispatch_started=1 "
            "AND EXISTS(SELECT 1 FROM resource_reservations r WHERE r.operation_id=l.operation_id "
            "AND r.session_id=l.session_id AND r.epoch=l.epoch AND r.digest=l.digest AND r.native_id IS NULL))) "
            "ORDER BY l.rowid LIMIT 1"
        )
        late = self.journal.db.execute(late_query, (cursor,)).fetchone()
        if late is None and cursor:
            late = self.journal.db.execute(late_query, (0,)).fetchone()
        self._late_exit_cursor = late['late_cursor'] if late is not None else 0
        if late is not None:
            rows.append(late)
        for row in rows:
            observe_only = row['state'] in {'expired_unconfirmed', 'native_absent'}
            if row['session_id'] in getattr(self, '_inflight', set()):
                continue
            if row['state'] in {'launching','aborting'} and row['native_dispatch_started'] == 0 and not row['native_id']:
                self.settle_undispatched_launch(row)
                continue
            interrupted_bound = row['state']=='launching' and bool(row['native_id'])
            if row['state']=='launching' and not interrupted_bound:
                # In-flight launches were excluded above; this is an interrupted dispatch.
                with self.journal.db:
                    self.journal.db.execute("UPDATE launches SET state='aborting' WHERE operation_id=? AND state='launching'",(row['operation_id'],))
                row = self.journal.db.execute("SELECT * FROM launches WHERE operation_id=?", (row['operation_id'],)).fetchone()
            if row['state']=='aborting' and row['native_dispatch_started'] is None and not row['native_id']:
                # Census collection runs off this control loop (single in-flight);
                # the worker also settles legacy rows as soon as it completes.
                inventory = launch_reaper.request_census(self)
                if inventory is None and not callable(getattr(self.launcher, 'inventory', None)):
                    logging.getLogger(__name__).warning('Native census unavailable; legacy launches remain unresolved')
                if inventory is not None:
                    try:
                        self.settle_legacy_unobserved_launch(row, inventory)
                    except (RuntimeError, OSError, subprocess.SubprocessError):
                        logging.getLogger(__name__).warning('Native census unusable; legacy launches remain unresolved')
                continue
            workspace_available = self._workspace_is_available(row["workspace"])
            if not workspace_available and not row["native_id"]:
                self._warn_unavailable_workspace(row)
                continue
            if row['state'] in {'aborting','deadline_stopping','expired_unconfirmed'} and not row['native_id']:
                if row['native_dispatch_started'] != 1:
                    continue
                attempt = self.attempt_label(row['session_id'], row['operation_id'], row['epoch'])
                try:
                    options = {'timeout': 2} if observe_only else {}
                    identity = self.launcher.aborted_identity('hub2-'+row['session_id'],row['workspace'],attempt, **options)
                except (RuntimeError, ValueError, OSError, subprocess.SubprocessError):
                    identity = None
                if not identity:continue
                state = 'aborting' if observe_only else row['state']
                with self.journal.db:
                    changed = self.journal.db.execute(
                        'UPDATE launches SET native_id=?,state=? WHERE operation_id=? AND session_id=? AND epoch=? '
                        'AND digest=? AND workspace=? AND tag=? AND state=? AND native_dispatch_started=1 AND native_id IS NULL '
                        'AND NOT EXISTS(SELECT 1 FROM launches WHERE native_id=?)',
                        (identity, state, row['operation_id'], row['session_id'], row['epoch'], row['digest'],
                         row['workspace'], row['tag'], row['state'], identity),
                    )
                    if changed.rowcount != 1:
                        continue
                    self.journal.db.execute(
                        'UPDATE resource_reservations SET native_id=? WHERE operation_id=? AND session_id=? '
                        'AND epoch=? AND digest=? AND native_id IS NULL',
                        (identity, row['operation_id'], row['session_id'], row['epoch'], row['digest']),
                    )
                row=self.journal.db.execute('SELECT * FROM launches WHERE operation_id=?',(row['operation_id'],)).fetchone()
                observe_only = False
            try:
                if workspace_available:
                    native = (self.lookup(row["native_id"], row, timeout=3) if observe_only
                              else self.lookup(row["native_id"], row))
                else:
                    native = self.launcher.retired(row["native_id"], dict(row))
            except (RuntimeError, ValueError, OSError, subprocess.SubprocessError):
                # Shell cd can move the native display workspace. A separately
                # qualified launch origin may stop leaked exiting descendants;
                # it cannot manufacture a finish or weaken lookup identity.
                if not observe_only and not _registered(row):
                    exiting_reaper.reap(self, row)
                self._report_native_observation(row)
                continue
            if observe_only:
                pass  # Late-exit lookup is observation only: never a native mutation.
            elif _registered(row):
                pass  # Externally launched: Hub never reaps or alters its processes.
            elif native is None and not workspace_available:
                exiting_reaper.reap(self, row)
            elif native is not None and exiting_reaper.reap(self, row, native):
                continue  # Next sweep qualifies the resulting native retirement.
            if not native:
                # Only automatic reconciliation may join a positive tombstone
                # to the original host launch evidence. Never reuse this for a
                # live operation or a missing-process-as-exit inference.
                matches = self.journal.db.execute("SELECT COUNT(*) FROM launches WHERE native_id=?",
                                                  (row['native_id'],)).fetchone()[0]
                current = self.journal.db.execute("SELECT * FROM launches WHERE operation_id=?", (row['operation_id'],)).fetchone()
                if (matches == 1 and current is not None
                        and all(current[key] == row[key] for key in ('session_id','epoch','digest','native_id','workspace','tag','state'))
                        and callable(getattr(self.launcher, 'retired_origin', None))):
                    try:
                        native = self.launcher.retired_origin(row['native_id'], dict(row))
                    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError):
                        self._report_native_observation(row)
                        continue
            if not native:
                if not workspace_available:
                    self._warn_unavailable_workspace(row)
                if row['state'] == 'running' and row['native_id']:
                    missing_bindings.append(row)
                continue  # Missing process is uncertain, never a successful finish.
            if interrupted_bound:
                # Do not rewrite an interrupted bound row until identity qualifies.
                with self.journal.db:
                    self.journal.db.execute("UPDATE launches SET state='aborting' WHERE operation_id=? AND state='launching'",(row['operation_id'],))
                row = self.journal.db.execute("SELECT * FROM launches WHERE operation_id=?", (row['operation_id'],)).fetchone()
            phase = native.get("phase", native.get("state"))
            deadline = row['runtime_deadline']
            if row['state']=='running' and not _registered(row) and type(deadline) is int and int(time.time()*1000)>=deadline and phase!='exited':
                with self.journal.db:
                    self.journal.db.execute("UPDATE launches SET state='deadline_stopping' WHERE operation_id=? AND state='running'",
                                            (row['operation_id'],))
                row = self.journal.db.execute("SELECT * FROM launches WHERE operation_id=?",(row['operation_id'],)).fetchone()
            if phase != "exited":
                if observe_only:
                    continue
                if row['state'] == 'running' and not _registered(row) and self._check_antigravity_first_run_block(row, native):
                    row = self.journal.db.execute("SELECT * FROM launches WHERE operation_id=?", (row['operation_id'],)).fetchone()
                if row['state'] in {'aborting','deadline_stopping'}:
                    self.native('kill',row['native_id'],allow_failure=True)
                    try:
                        native=self.lookup(row['native_id'],row)
                    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError):
                        self._report_native_observation(row)
                        continue
                if not native or native.get('phase',native.get('state'))!='exited':continue
            if native.get("containment_empty") is not True:
                continue
            exit_info = native.get("exit") or {}
            code = native_returncode(exit_info)
            if code is None:
                continue
            if self._stop_in_flight(row['session_id']):
                # The signal that implements an in-flight STOP ends the workload. Its exit
                # receipt must not overtake the STOP ACK in the outbox: the server refuses a
                # STOP ACK for a session already finished (409 stale_command) and the stop
                # would stay pending. The next sweep reports the exit once the ACK is journaled.
                continue
            # A collected scope's memory.events can disappear before aplexer
            # reads it. Give the manager journal a moment to record the exact
            # unit's OOM before settling a possible SIGKILL exit.
            if sys.platform == 'linux' and code in (-9, 137) and exit_info.get('oom_killed') is not True:
                exited_at = exit_info.get('exited_at_ms')
                if type(exited_at) is int and 0 <= time.time() * 1000 - exited_at < 2000:
                    continue
                if native_launch.systemd_scope_oom(row['native_id'], exited_at):
                    exit_info = dict(exit_info, oom_killed=True, oom_source='systemd_scope')
            if exit_info.get('oom_killed') is True:
                exit_info = self._oom_exit_with_limit(row, native, exit_info)
            launcher_state = (
                "registered-finished" if _registered(row) else
                "retired-finished" if not workspace_available or native.get("retirement") == "verified_origin"
                else self.launcher.finalize(row["native_id"], {"tag": row["tag"], "workspace": row["workspace"]})
            )
            payload = {"operation_id": row["operation_id"], "epoch": row["epoch"],
                       "native_id": row["native_id"], "exit_code": code,
                       "native_exit_confirmed": True,
                       "evidence": {"source": "aplexer_retirement" if native.get("retirement") else "aplexer_status",
                                    # lookup/retired already qualified UUID/tag and
                                    # samefile (or exact deleted retirement). Use
                                    # the pinned spelling across Windows aliases.
                                    "native_identity": {"id": native['id'], "tag": native['tag'], "workspace": row['workspace']},
                                    "containment_empty": True, "native_exit": exit_info,"launcher_state":launcher_state}}
            if native.get('retirement_origin'):
                payload['evidence']['retirement_origin'] = native['retirement_origin']
            if type(row['runtime_deadline']) is int:
                exited_at = exit_info.get('exited_at_ms')
                exceeded = native.get('deadline_exceeded') is True or (type(exited_at) is int and exited_at >= row['runtime_deadline'])
                payload['evidence']['native_deadline']={'deadline_ms':row['runtime_deadline'],'exceeded':exceeded}
            elif type(native.get('deadline_ms')) is int:
                payload['evidence']['native_deadline']={'deadline_ms':native['deadline_ms'],'exceeded':native.get('deadline_exceeded') is True}
            if row['state']=='aborting':payload['launch_failed']=True
            runtime_failure = getattr(self, '_runtime_failure_reasons', {}).get((row['operation_id'], row['epoch']))
            if runtime_failure is None and code != 0 and workspace_available:
                runtime_failure = self._engine_preflight_refusal(row)
            if runtime_failure in HOST_FAILURE_DETAILS:
                payload['failure_reason'] = runtime_failure
                payload['detail'] = HOST_FAILURE_DETAILS[runtime_failure]
                preflight_details = getattr(self, '_engine_preflight_details', None)
                if isinstance(preflight_details, dict):
                    detailed = preflight_details.pop(row['session_id'], None)
                    if isinstance(detailed, str) and detailed.startswith(payload['detail']):
                        payload['detail'] = detailed
            if code != 0:
                diagnostic = self._exit_diagnostic(row, native, code, (payload['evidence'].get('native_deadline') or {}).get('exceeded') is True)
                if diagnostic:
                    payload['evidence']['host_diagnostic'] = diagnostic
                    if len(canonical(payload['evidence']).encode('utf8')) > 8192:
                        payload['evidence']['host_diagnostic'] = {'truncated': True, 'exit_code': code}
            # All verified exits (normal, deadline and explicit stop) converge
            # here. Preserve committed work before journaling the finish, so a
            # continuation cannot race ahead of its salvage receipt.
            salvage = (salvage_branch(row['workspace'], holds_fn=self._push_holds, no_branch_fn=self._no_branch_projects)
                       if workspace_available and not _registered(row) else None)
            if salvage is not None:
                payload['evidence']['git_salvage'] = salvage
            if native.get('retirement') == 'verified_origin' and len(canonical(payload['evidence']).encode('utf8')) > 8192:
                logging.getLogger(__name__).warning('Origin retirement evidence too large session=%s', row['session_id'])
                continue
            with self.journal.db:
                if observe_only or native.get('retirement') == 'verified_origin':
                    keys = ('operation_id','session_id','epoch','digest','native_id','workspace','tag','state')
                    changed = self.journal.db.execute("UPDATE launches SET state='exited' WHERE "
                        + ' AND '.join(key+'=?' for key in keys)
                        + ' AND (SELECT COUNT(*) FROM launches WHERE native_id=?)=1',
                        tuple(row[key] for key in keys)+(row['native_id'],))
                    if changed.rowcount != 1:
                        continue
                else:
                    self.journal.db.execute("UPDATE launches SET state='exited' WHERE operation_id=?", (row["operation_id"],))
                # Whole-attempt containment-empty terminal commit: release this
                # exact reservation together with the exit state and receipt.
                resource_admission.release_reservation(self.journal.db, row['operation_id'], row['session_id'], row['epoch'])
                self.journal.db.execute("INSERT OR REPLACE INTO outbox VALUES(?,?,?)",
                                       (f'finish:{row["operation_id"]}', f'/api/sessions/{row["session_id"]}/finish', canonical(payload)))
            getattr(self, '_runtime_failure_reasons', {}).pop((row['operation_id'], row['epoch']), None)
        if missing_bindings:
            launch_reaper.request_census(self, running=missing_bindings)

    def _oom_exit_with_limit(self, row, native, exit_info):
        limits = native.get('limits')
        limit = limits.get('memory_bytes') if isinstance(limits, dict) else None
        if type(limit) is not int or limit <= 0:
            # Retirement tombstones lack limits. The admission record used the
            # same validated value as aplexer's --memory argument.
            reservation = self.journal.db.execute(
                'SELECT allowance_bytes FROM resource_reservations '
                'WHERE operation_id=? AND session_id=? AND epoch=? AND digest=? AND native_id=?',
                (row['operation_id'], row['session_id'], row['epoch'], row['digest'], row['native_id'])).fetchone()
            limit = reservation['allowance_bytes'] if reservation else None
        return dict(exit_info, memory_limit_bytes=limit) if type(limit) is int and limit > 0 else exit_info

    def _push_holds(self):
        """Owner push holds from Hub (intake 925137a1); None when unreadable (callers fail closed)."""
        items = self.client.request('GET', '/api/push-holds').get('items')
        return items if isinstance(items, list) else None

    def _no_branch_projects(self):
        """No-branch / direct-to-main repo policy list from Hub (t4496u)."""
        try:
            items = self.client.request('GET', '/api/push-holds').get('no_branch_projects')
            return items if isinstance(items, list) else []
        except Exception:
            return []

    _DIAGNOSTIC_NATIVE_KEYS = ('error', 'last_error', 'failure', 'message', 'reason', 'stderr', 'stderr_tail')
    _DIAGNOSTIC_SECRET = re.compile(
        r'(?i)((?:token|secret|password|passwd|api[_-]?key|authorization|bearer)\S*?\s*[=:]?\s*)[^\s"\']{6,}'
        r'|\b(?:sk|ghp|gho|xox[bap])-?[A-Za-z0-9_\-]{16,}')

    @classmethod
    def _bounded_text(cls, value, limit=1536):
        text = cls._DIAGNOSTIC_SECRET.sub(lambda m: (m.group(1) or '') + '[redacted]', str(value))
        text = ''.join(ch if ch.isprintable() or ch in '\n\t' else '?' for ch in text)
        encoded = text.encode('utf8')
        return text if len(encoded) <= limit else '...' + encoded[-limit:].decode('utf8', 'ignore')

    def _exit_diagnostic(self, row, native, code, deadline_exceeded=False):
        """Real host/aplexer error for a non-zero native exit (fail loudly).

        A failed headless start used to reach Hub as a bare exit code with
        containment_empty and no cause (intake 8759991d). Attach the bounded,
        secret-scrubbed aplexer error fields and retained task output tail, and
        log them, so session evidence names the underlying error."""
        diagnostic = {'exit_code': code}
        for key in self._DIAGNOSTIC_NATIVE_KEYS:
            value = native.get(key)
            if isinstance(value, (str, int, float)) and not isinstance(value, bool) and str(value):
                diagnostic['native_' + key] = self._bounded_text(value, 512)
        exit_info = native.get('exit') or {}
        for key in ('signal', 'reason', 'error', 'message'):
            value = exit_info.get(key) if isinstance(exit_info, dict) else None
            if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value):
                diagnostic['exit_' + key] = self._bounded_text(value, 256)
        try:
            from .task_output import capture_task_output
            tail = capture_task_output('hub2-' + row['session_id'], row, row['native_id'], 4096, retained_only=True)
            if tail:
                diagnostic['output_tail'] = self._bounded_text(tail)
        except (RuntimeError, ValueError, OSError) as error:
            diagnostic['output_unavailable'] = str(error) if re.fullmatch(r'[a-z_]{1,80}', str(error)) else 'task_output_unavailable'
            if 'interactive' in row.keys() and row['interactive'] == 1:
                self._tombstone_evidence(row, diagnostic)
        if deadline_exceeded:
            # Hub's own hard-deadline kill ends the workload by signal (SIGHUP, exit_code -1).
            # That is an expected stop, not a host failure: say so and do not log it as an error.
            diagnostic['detail'] = 'native_deadline_exceeded'
            logging.getLogger(__name__).warning(
                'NATIVE EXIT AT DEADLINE session=%s operation=%s native=%s exit_code=%s diagnostic=%s',
                row['session_id'], row['operation_id'], row['native_id'], code, canonical(diagnostic)[:1500])
            return diagnostic
        stopped = False
        if code == 129 or diagnostic.get('exit_signal') in ('1', 'SIGHUP', 'HUP'):
            try:
                stopped = self.journal.db.execute(
                    'SELECT 1 FROM launches WHERE operation_id=? AND session_id=? AND epoch=? AND native_id=? '
                    'AND stop_dispatched=1',
                    (row['operation_id'], row['session_id'], row['epoch'], row['native_id'])).fetchone() is not None
            except (AttributeError, KeyError, TypeError, sqlite3.Error):
                stopped = False
        if stopped:
            diagnostic['detail'] = 'native_stopped_by_request'
            logging.getLogger(__name__).warning(
                'NATIVE EXIT AFTER STOP session=%s operation=%s native=%s exit_code=%s diagnostic=%s',
                row['session_id'], row['operation_id'], row['native_id'], code, canonical(diagnostic)[:1500])
            return diagnostic
        if set(diagnostic) <= {'exit_code', 'output_unavailable'}:
            diagnostic['detail'] = 'no_native_error_reported'
        logging.getLogger(__name__).error(
            'NATIVE EXIT NONZERO session=%s operation=%s native=%s exit_code=%s diagnostic=%s',
            row['session_id'], row['operation_id'], row['native_id'], code, canonical(diagnostic)[:1500])
        return diagnostic

    def _tombstone_evidence(self, row, diagnostic):
        """Failed interactive launch whose retained task output is unreadable:
        use the exact retired aplexer tombstone as proof. Raw PTY text stays
        local; Hub gets availability, size and closed classifications only."""
        launcher = getattr(self, 'launcher', None)
        try:
            found = native_launch.read_tombstone_output(
                row['native_id'], row['tag'], row['workspace'], getattr(launcher, 'state_dir', None))
        except native_launch.TombstoneOutputError as error:
            if str(error) == 'tombstone_oversize':
                diagnostic['tombstone_output'] = 'tombstone_oversize'
                facts = native_launch.tombstone_oversize_facts(
                    row['native_id'], getattr(launcher, 'state_dir', None))
                if facts:
                    diagnostic['output_evidence'] = {'source': 'aplexer_tombstone', **facts}
                return
            diagnostic['tombstone_output'] = str(error)
            return
        except (OSError, ValueError, KeyError):
            diagnostic['tombstone_output'] = 'tombstone_unreadable'
            return
        evidence = {'source': 'aplexer_tombstone', 'retained_bytes': found['retained_bytes']}
        reason = engine_preflight_failure(found['tail'])
        if reason:
            evidence['classification'] = reason
        facts = engine_preflight_facts(found['tail'])
        if facts:
            evidence['facts'] = facts
        diagnostic['tombstone_output'] = 'available'
        diagnostic['output_evidence'] = evidence

    def _engine_preflight_refusal(self, row):
        """An engine that refused to start on its auth/preflight check (intake 62ccfa1e).

        Hub retried the same broken engine because this exit looked like any
        other nonzero exit. Name it, so Hub marks the engine unhealthy on this
        machine and repicks. A worker that already proved it was live is a
        real session, never a preflight refusal."""
        try:
            if (Path(row['workspace']) / '.local' / f"first-action-hub2-{row['session_id']}.json").exists():
                return None
            from .task_output import capture_task_output
            output = capture_task_output(
                'hub2-' + row['session_id'], row, row['native_id'], 16384, retained_only=True)
            reason = engine_preflight_failure(output)
        except (RuntimeError, ValueError, OSError):
            return None
        if reason is None:
            return None
        if reason == 'engine_auth_expired':
            self._claude_auth_cache = None
        detail = HOST_FAILURE_DETAILS[reason]
        facts = engine_preflight_facts(output)
        if facts is not None:
            # The bootstrap event names its step and failure class; keep them so
            # the session detail says why the engine refused (fail loudly).
            if facts:
                detail = f"{detail} ({' '.join(facts)})"
            holds = getattr(self, '_engine_preflight_holds', None)
            if not isinstance(holds, dict):
                holds = self._engine_preflight_holds = {}
            now_mono = time.monotonic()
            holds[ENGINE_PREFLIGHT_EVENT_ENGINE] = now_mono
            last_probes = getattr(self, '_engine_preflight_last_probe', None)
            if not isinstance(last_probes, dict):
                last_probes = self._engine_preflight_last_probe = {}
            last_probes[ENGINE_PREFLIGHT_EVENT_ENGINE] = now_mono
            details = getattr(self, '_engine_preflight_details', None)
            if not isinstance(details, dict):
                details = self._engine_preflight_details = {}
            details[row['session_id']] = detail
        logging.getLogger(__name__).error(
            'ENGINE PREFLIGHT FAILED session=%s operation=%s stage=host_runtime reason=%s detail=%s',
            row['session_id'], row['operation_id'], reason, detail)
        socket = getattr(self, '_managed_socket', None)
        if socket is not None:
            try:
                socket.send(canonical({'type': 'host.error', 'session_id': row['session_id'],
                                       'operation_id': row['operation_id'], 'epoch': row['epoch'],
                                       'stage': 'host_runtime', 'reason': reason, 'detail': detail}))
            except Exception:
                pass
        return reason

    def _is_antigravity_native(self, native):
        if not isinstance(native, dict):
            return False
        if native.get('engine') == 'antigravity':
            return True
        command = native.get('command')
        if isinstance(command, list) and command and isinstance(command[0], str):
            base = Path(command[0]).name.lower()
            if base in {'agy', 'agy.exe', 'agy.cmd'}:
                return True
        return False

    def _check_antigravity_first_run_block(self, row, native):
        """Detect an Antigravity first-run/ToS hang and turn it into a named Hub alert + clean stop."""
        if not self._is_antigravity_native(native):
            return False
        key = (row['operation_id'], row['epoch'])
        reasons = getattr(self, '_runtime_failure_reasons', None)
        if reasons is None:
            reasons = self._runtime_failure_reasons = {}
        if key in reasons:
            return False
        try:
            fa_path = Path(row['workspace']) / '.local' / f"first-action-hub2-{row['session_id']}.json"
            if fa_path.exists():
                return False
        except OSError:
            pass
        try:
            captured = self.native('capture', row['native_id'], '--screen', '--plain', allow_failure=True, timeout=5)
        except (RuntimeError, OSError, subprocess.SubprocessError):
            return False
        if captured.returncode != 0 or not detect_antigravity_first_run_block(captured.stdout):
            return False
        reason = 'antigravity_first_run_blocked'
        detail = HOST_FAILURE_DETAILS[reason]
        reasons[key] = reason
        logging.getLogger(__name__).error(
            'FIRST-RUN BLOCKED session=%s operation=%s stage=host_runtime reason=%s detail=%s',
            row['session_id'], row['operation_id'], reason, detail)
        socket = getattr(self, '_managed_socket', None)
        if socket is not None:
            try:
                socket.send(canonical({
                    'type': 'host.error',
                    'session_id': row['session_id'],
                    'operation_id': row['operation_id'],
                    'epoch': row['epoch'],
                    'stage': 'host_runtime',
                    'reason': reason,
                    'detail': detail,
                }))
            except Exception:
                pass
        with self.journal.db:
            self.journal.db.execute(
                "UPDATE launches SET state='deadline_stopping' WHERE operation_id=? AND state='running'",
                (row['operation_id'],))
        return True

    def bound_capture(self, command, row, *, diagnostic=None):
        """Read only this exact attempt; a finished task never falls back to a pane."""
        from .task_output import capture_task_output, bounded_capture, capture_tail, CAPTURE_OUTPUT_BYTES
        binding = command.get('capture_binding')
        expected_digest = hashlib.sha256(json.dumps({'kind':'capture','text':None,'epoch':command['epoch']},
            separators=(',',':')).encode()).hexdigest()
        if (not isinstance(binding, dict) or set(binding) != {'native_id','operation_id','request_digest'}
                or type(command.get('epoch')) is not int or command.get('mode') is not None or row['interactive'] != 0
                or binding.get('native_id') != row['native_id'] or not row['native_id']
                or binding.get('operation_id') != row['operation_id'] or binding.get('request_digest') != expected_digest
                or row['state'] not in {'running','exited'}):
            raise ValueError('capture_fence_conflict')
        terminal = row['state'] == 'exited'
        metadata = {'capture_binding':binding,'capture_source':'retained_task_output'}
        try:
            try:
                # Use private retained-file guards even if completion races the
                # journal snapshot taken above.
                output = native_control_step(diagnostic,'capture_retained',capture_task_output,
                    'hub2-'+row['session_id'],row,row['native_id'],limit=CAPTURE_OUTPUT_BYTES,retained_only=True)
            except RuntimeError as exc:
                if not terminal and str(exc)=='task_output_unavailable':
                    output = None
                else:
                    raise
            if output is None:
                if diagnostic is not None:
                    diagnostic.update(native_control_stage='capture_qualification',native_control_error='unqualified')
                # Running legacy/central launches retain their existing native
                # capture path. Completion never reaches this branch.
                if not self._workspace_is_available(row['workspace']):
                    raise RuntimeError('task_output_unavailable')
                native_id,status = native_control_step(diagnostic,'capture_status',self.resolve_launch_native,row)
                if diagnostic is not None:
                    diagnostic.update(native_control_stage='capture_qualification',native_control_error='unqualified')
                current=self.journal.db.execute('SELECT state,epoch,native_id,operation_id FROM launches WHERE session_id=?',(row['session_id'],)).fetchone()
                if (not native_id or not status or status.get('phase',status.get('state'))!='running'
                        or not current or current['state']!='running' or current['epoch']!=row['epoch']
                        or current['native_id']!=row['native_id'] or current['operation_id']!=row['operation_id']):
                    raise RuntimeError('task_output_unavailable')
                output = capture_tail(native_control_step(diagnostic,'capture_rpc',self.native,
                    'capture',native_id,'--screen','--plain').stdout)
                metadata['capture_source'] = 'native_pane'
            return {**metadata,'output':bounded_capture(output,metadata)}
        except (OSError,ValueError,RuntimeError) as exc:
            if diagnostic is not None:
                diagnostic['native_control_error'] = native_control_error(exc)
            reason = str(exc) if isinstance(exc,RuntimeError) and re.fullmatch('[a-z_]{1,80}',str(exc)) else 'task_output_unavailable'
            return {**metadata,'error':reason,'reason':reason}

    def command(self, command, *, pre_dispatch_only=False):
        """Run one server command; a STOP marks its session in flight until its ACK is journaled."""
        session = command.get('session_id') if command.get('kind') in {'stop', 'cancel'} else None
        if not isinstance(session, str):
            return self._run_command(command)
        with self._stop_inflight_lock:
            counts = self.__dict__.setdefault('_stop_inflight', {})
            counts[session] = counts.get(session, 0) + 1
        try:
            if pre_dispatch_only:
                return self._run_command(command, pre_dispatch_only=True)
            return self._run_command(command)
        finally:
            with self._stop_inflight_lock:
                counts[session] -= 1
                if not counts[session]:
                    del counts[session]

    _stop_inflight_lock = threading.Lock()

    def _stop_in_flight(self, session_id):
        with self._stop_inflight_lock:
            return self.__dict__.get('_stop_inflight', {}).get(session_id, 0) > 0

    def _run_command(self, command, *, pre_dispatch_only=False):
        if command.get("target_kind") == "native":
            return self.native_command(command)
        identity = command.get("id")
        if not isinstance(identity, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,80}", identity):
            raise ValueError("invalid_command_id")
        digest = hashlib.sha256(canonical(command).encode()).hexdigest()
        db = self.journal.db
        if 'wake' in command:
            from . import wake_send
            result = wake_send.execute(self, command, digest)
            if result.get('wake_pending') is True:
                self.journal.emit('command:'+identity, f"/api/sessions/{command['session_id']}/commands/{identity}/ack",
                                  {'epoch':command['epoch'], 'result':result})
            return result
        old = db.execute("SELECT * FROM commands WHERE id=?", (identity,)).fetchone()
        if old:
            if old["digest"] != digest:
                # A server upgrade annotates legacy stop envelopes with their
                # original deadline. Match only that exact old envelope; never
                # repeat an executing stop or weaken any other identity field.
                legacy = {key: value for key, value in command.items() if key != 'deadline_ms'}
                legacy_digest = hashlib.sha256(canonical(legacy).encode()).hexdigest()
                if not (command.get('kind') == 'stop' and type(command.get('deadline_ms')) is int
                        and old['digest'] == legacy_digest):
                    raise ValueError("command_id_conflict")
            if old["state"] != "done":
                if old['state']=='executing' and command.get('kind')=='capture':
                    # Capture is read-only. Resolve interruption as failure, never
                    # repeat the read or weaken input/stop uncertainty fences.
                    result=self.capture_failure(command,'capture_outcome_uncertain')
                    with db:
                        self.finish_command(identity,command,result)
                    logging.getLogger(__name__).warning('Capture interrupted command_id=%s',identity)
                    return result
                if old['state']=='executing' and command.get('kind')=='send':
                    # Delivery may have happened. Settle transport negatively,
                    # never retry input or claim delivery/exit from uncertainty.
                    result={'error':'command_outcome_uncertain','reason':'command_outcome_uncertain'}
                    with db:
                        self.finish_command(identity,command,result)
                    return result
                raise RuntimeError("command_outcome_uncertain")
            result = json.loads(old["result"])
            if (command.get('kind')=='send' and 'wake' not in command
                    and result=={'error':'command_outcome_uncertain','reason':'command_outcome_uncertain'}):
                return result  # Existing host.error transport, never a normal ACK.
            self.journal.emit(f"command:{identity}", f"/api/sessions/{command['session_id']}/commands/{identity}/ack"+("?safety=operator_stop" if command.get("kind") in {"stop","cancel"} else ""),
                              {"epoch": command["epoch"], "result": result})
            return result
        kind = command.get("kind")
        if kind not in {"capture", "send", "stop", "cancel"}:
            raise ValueError("command_not_allowed")
        row = db.execute("SELECT * FROM launches WHERE session_id=?", (command.get("session_id"),)).fetchone()
        if not row:
            if kind in {"stop", "cancel"} and command.get("pre_native") is True:
                return self.stop_pre_native_command(command, identity, digest)
            raise ValueError("command_fence_conflict")
        if row["epoch"] != command.get("epoch"):
            raise ValueError("command_fence_conflict")
        pre_dispatch = (row['state'] == 'stopped_before_dispatch'
                        or row['state'] == 'pending_admission' and row['native_dispatch_started'] != 1
                        or row['state'] in {'launching','aborting'} and row['native_dispatch_started'] == 0)
        if kind in {'stop', 'cancel'} and not row['native_id'] and pre_dispatch:
            with db:
                changed = db.execute(
                    "UPDATE launches SET state='stopped_before_dispatch' "
                    "WHERE operation_id=? AND session_id=? AND epoch=? AND native_id IS NULL "
                    "AND (state='stopped_before_dispatch' "
                    "OR (state='pending_admission' AND native_dispatch_started IS NOT 1) "
                    "OR (state IN ('launching','aborting') AND native_dispatch_started=0))",
                    (row['operation_id'], row['session_id'], row['epoch']))
                if changed.rowcount != 1:
                    if kind == 'stop' and pre_dispatch_only:
                        return None  # Dispatch won. Follow ordinary command ordering.
                else:
                    resource_admission.release_reservation(db, row['operation_id'], row['session_id'], row['epoch'])
                    result = {'stopped': True, 'evidence': 'dispatch_fenced'}
                    self.begin_command(identity, digest)
                    self.finish_command(identity, command, result)
                    return result
        if kind == 'cancel':
            result = {'stopped': False, 'error': 'session_not_cancellable', 'reason': 'session_not_cancellable'}
            with db:
                self.begin_command(identity, digest)
                self.finish_command(identity, command, result)
            return result
        if pre_dispatch_only:
            return None
        if kind == 'capture':
            if not row['native_id']:
                try:
                    native_id,_status=self.resolve_launch_native(row)
                except RuntimeError as identity_error:
                    if not (type(identity_error) is RuntimeError and identity_error.args == ('native_identity_mismatch',)):
                        raise
                    # A native whose worktree was deleted can never qualify a
                    # capture: finish with a closed result instead of retrying
                    # forever. A foreign identity on a live workspace raises.
                    if self._workspace_is_available(row['workspace']):
                        raise
                    result=self.capture_failure(command,'capture_failed')
                    with db:
                        self.begin_command(identity,digest)
                        self.finish_command(identity,command,result)
                    return result
                if not native_id:
                    raise ValueError('command_fence_conflict')
                current=db.execute('SELECT * FROM launches WHERE session_id=?',(command['session_id'],)).fetchone()
                if not current or any(current[key]!=row[key] for key in ['epoch','operation_id']) or current['native_id']!=native_id:
                    raise ValueError('command_fence_conflict')
                row=current
            # This envelope is frozen at enqueue, so a completion race cannot
            # change the command digest on replay or introduce a native effect.
            with db:
                self.begin_command(identity,digest)
            diagnostic = {'native_control_stage':'capture_binding','native_control_error':'unknown'}
            try:
                result = (self.bound_capture(command,row,diagnostic=diagnostic) if command.get('capture_binding') is not None
                          else self.legacy_capture(command,row,diagnostic=diagnostic))
            except Exception as error:
                diagnostic['native_control_error'] = native_control_error(error)
                result = self.capture_failure(command,'capture_failed')
                logging.getLogger(__name__).warning('Capture failed command_id=%s',identity)
            if result.get('error') is not None:
                result = {**result, **diagnostic}
            with db:
                self.finish_command(identity,command,result)
            return result
        diagnostic = {'native_control_stage':'stop_status','native_control_error':'unknown'}
        deadline = command.get('deadline_ms')
        bounded_stop = kind == 'stop' and type(deadline) is int
        until = time.monotonic() + min(5, max(0, (deadline - time.time() * 1000) / 1000)) if bounded_stop else None

        def remaining_stop():
            left = min(until - time.monotonic(), (deadline - time.time() * 1000) / 1000)
            if left <= 0:
                raise subprocess.TimeoutExpired('native_stop', 0)
            return left

        def unconfirmed_stop():
            return {'stopped': False, 'error': 'stop_unconfirmed', 'reason': 'stop_unconfirmed', 'stage': 'host_stop', **diagnostic}

        try:
            native_id, _status = (native_control_step(diagnostic,'stop_status',self.resolve_launch_native,row,timeout=remaining_stop())
                                  if bounded_stop else native_control_step(diagnostic,'stop_status',self.resolve_launch_native,row))
            if bounded_stop:
                remaining_stop()
        except subprocess.TimeoutExpired:
            if not bounded_stop:
                raise
            diagnostic['native_control_error'] = 'timeout'
            result = unconfirmed_stop()
            with db:
                self.begin_command(identity, digest)
                self.finish_command(identity, command, result)
            return result
        except RuntimeError as identity_error:
            if not (type(identity_error) is RuntimeError and identity_error.args == ('native_identity_mismatch',)):
                raise
            # Intake 7051a7c4: a native whose worktree was deleted can never
            # qualify, so raising here retries the same command forever.
            # Finish it with a closed, bounded result instead: stops stay
            # unconfirmed (the server reaps), while a send reports the fenced
            # identity and never claims delivery. A foreign identity on a
            # live workspace still raises: that guard stands.
            if self._workspace_is_available(row['workspace']):
                raise
            if kind == 'stop':
                result = unconfirmed_stop()
            else:
                result = {'error': 'native_identity_mismatch', 'reason': 'native_identity_mismatch', **diagnostic}
            with db:
                self.begin_command(identity, digest)
                self.finish_command(identity, command, result)
            return result
        if not native_id and kind == 'stop' and row['state'] in {'launching', 'aborting', 'deadline_stopping'}:
            diagnostic['native_control_error'] = 'unavailable'
            result = unconfirmed_stop()
            with db:
                self.begin_command(identity, digest)
                self.finish_command(identity, command, result)
            return result
        if not native_id:
            raise ValueError("command_fence_conflict")
        if (kind == 'stop' and _status is None and row['native_id'] == native_id
                and row['state'] in {'running', 'native_absent', 'expired_unconfirmed'}):
            try:
                inventory = self.launcher.inventory()
                absence = inventory.absence_evidence(row['workspace'], row['tag'], native_id=native_id)
                containment = launch_reaper.missing_containment(db, row) if absence else None
                if bounded_stop:
                    remaining_stop()
            except (RuntimeError, ValueError, OSError, AttributeError, subprocess.SubprocessError):
                absence = None
            if absence and containment:
                with db:
                    if launch_reaper.release_absent_binding(db, row, inventory, containment):
                        result = {'stopped': True, 'evidence': 'native_absent', 'native_id': native_id,
                                  'absence': absence, 'containment': containment}
                        self.begin_command(identity, digest)
                        self.finish_command(identity, command, result)
                        return result
        if kind == "send" and row["interactive"] != 1:
            raise ValueError("headless_send_refused")
        # A qualified exit from the initial status already satisfies STOP.
        # Killing an exited session can retire the native status and leave
        # a tombstone without the containment proof it just supplied.
        if (kind == "stop" and _status and _status.get("phase", _status.get("state")) == "exited"
                and _status.get("containment_empty") is True
                and native_returncode(_status.get("exit")) is not None):
            result = {"stopped": True, "evidence": "native_exit", "native_id": native_id}
            with db:
                self.begin_command(identity, digest)
                self.finish_command(identity, command, result)
            return result
        with db:
            self.begin_command(identity, digest)
            if kind == "stop":
                db.execute(
                    'UPDATE launches SET stop_dispatched=1 WHERE operation_id=? AND session_id=? AND epoch=? AND native_id=?',
                    (row['operation_id'], row['session_id'], row['epoch'], native_id))
        if kind == "stop":
            diagnostic.update(native_control_stage='stop_kill',native_control_error='unknown')
            try:
                # The native may already be gone (it exited on its own, so the
                # registry holds only its aplexer tombstone and `kill` refuses):
                # a failed kill is then reconciled from that tombstone below,
                # never reported as an unconfirmed stop or a command failure.
                try:
                    if bounded_stop:
                        native_control_step(diagnostic,'stop_kill',self.native,"kill",native_id,timeout=remaining_stop())
                    else:
                        native_control_step(diagnostic,'stop_kill',self.native,"kill",native_id)
                except RuntimeError as exc:
                    if str(exc) != 'native_command_failed':
                        raise
                if bounded_stop:
                    remaining_stop()
                birth = (_status or {}).get('created_at_ms')
                while True:
                    diagnostic.update(native_control_stage='stop_verify',native_control_error='unknown')
                    status = (native_control_step(diagnostic,'stop_verify',self.lookup,native_id,row,timeout=remaining_stop())
                              if bounded_stop else native_control_step(diagnostic,'stop_verify',self.lookup,native_id,row))
                    if bounded_stop:
                        remaining_stop()
                    if (status and status.get("phase", status.get("state")) == "exited"
                            and status.get("containment_empty") is True and native_returncode(status.get('exit')) is not None):
                        observed_birth = status.get('created_at_ms')
                        if type(birth) is int and status.get('retirement') == 'verified_finished':
                            tombstone = native_launch.read_tombstone(native_id, state_dir=self.launcher.state_dir)
                            observed_birth = (tombstone or {}).get('created_at_ms')
                        if type(birth) is int and observed_birth != birth:
                            raise RuntimeError('native_identity_mismatch')
                        if bounded_stop:
                            remaining_stop()
                        result = {'stopped': True, 'evidence': 'native_exit', 'native_id': native_id}
                        break
                    diagnostic.update(native_control_stage='stop_qualification',native_control_error='unqualified')
                    if not bounded_stop:
                        result = unconfirmed_stop()
                        break
                    time.sleep(min(.1, remaining_stop()))
            except subprocess.TimeoutExpired:
                diagnostic['native_control_error'] = 'timeout'
                result = unconfirmed_stop()
        else:
            text = command.get("text")
            if not isinstance(text, str) or len(text.encode()) > 16384:
                raise ValueError("invalid_command_text")
            self.wait_until_ready(native_id)
            try:
                self.native("send", native_id, "--stdin", "--enter", input=text, timeout=60)
            except Exception:
                # The durable executing row precedes this one native attempt.
                # Errors after it cannot prove that no input was delivered.
                result={'error':'command_outcome_uncertain','reason':'command_outcome_uncertain'}
            else:
                # Engines such as Antigravity accept typed text while a turn is running and park it
                # in a composer queue; a native ack then does not mean the prompt was submitted
                # (intake 42b42c9b). Verify, and fail loudly instead of reporting delivery.
                observed = self.observe_input_queue(native_id)
                if observed == 'queued':
                    observed = self.flush_queued_input(native_id)
                if observed == 'clear':
                    result = {"delivery": "native_acknowledged"}
                elif observed == 'queued':
                    result = {'error': 'native_input_queued', 'reason': 'native_input_queued'}
                else:
                    # Unreadable/empty screen: submission is unproven, so never report delivery.
                    result = {'error': 'command_outcome_uncertain', 'reason': 'command_outcome_uncertain'}
        with db:
            self.finish_command(identity, command, result)
        return result

    QUEUED_INPUT_MARKERS = ('Press up to edit queued messages', 'alt+m to send immediately')

    INPUT_OBSERVE_SECONDS = 8.0
    INPUT_POLL_SECONDS = 1.0
    # Keep pre-send busy wait bounded well below the 60s operator-visible ack
    # expectation (intake 0852bf19): post-send queue observation + Alt+M flush
    # remain the delivery guarantee when a turn runs longer than this window.
    BUSY_WAIT_SECONDS = 15.0

    def observe_input_queue(self, native_id, window_seconds=None, poll_seconds=None, clear_frames=2):
        """Bounded observation of whether the just-sent text sits in the engine's composer queue.

        Returns 'queued' (a queue marker is on the final readable frame), 'clear' (at least
        `clear_frames` consecutive non-empty frames without any marker) or 'unknown' (capture
        failed, or only empty/premature frames were seen). Only 'clear' may be reported as delivered.
        """
        window_seconds = self.INPUT_OBSERVE_SECONDS if window_seconds is None else window_seconds
        poll_seconds = self.INPUT_POLL_SECONDS if poll_seconds is None else poll_seconds
        deadline = time.monotonic() + window_seconds
        clear = 0
        last = 'unknown'
        while True:
            try:
                screen = self.native('capture', native_id, '--screen', '--plain', timeout=10).stdout or ''
            except Exception:
                screen = None
            if screen is None or not screen.strip():
                clear, last = 0, 'unknown'
            elif any(marker in screen for marker in self.QUEUED_INPUT_MARKERS):
                clear, last = 0, 'queued'
            else:
                clear += 1
                last = 'clear' if clear >= clear_frames else 'unknown'
                if last == 'clear':
                    return 'clear'
            if time.monotonic() >= deadline:
                return last
            time.sleep(poll_seconds)

    BUSY_MARKERS = ('esc to interrupt', 'ctrl+c to interrupt', 'esc to cancel')

    def wait_until_ready(self, native_id, max_seconds=None, poll_seconds=None):
        """Bounded wait while the engine shows a running-turn indicator (e.g. the bootstrap turn).

        Best effort: an unreadable screen or an unknown UI never blocks delivery; the
        post-send queue check and Alt+M retry remain the guarantee. Returns True when ready.
        """
        max_seconds = self.BUSY_WAIT_SECONDS if max_seconds is None else max_seconds
        poll_seconds = self.INPUT_POLL_SECONDS if poll_seconds is None else poll_seconds
        deadline = time.monotonic() + max_seconds
        while True:
            try:
                screen = (self.native('capture', native_id, '--screen', '--plain', timeout=10).stdout or '').lower()
            except Exception:
                return True
            if not any(marker in screen for marker in self.BUSY_MARKERS):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(poll_seconds)

    def flush_queued_input(self, native_id):
        """Ask the engine to submit its queued composer text now (Alt+M = ESC m), then re-observe.

        Returns the new observation ('clear', 'queued' or 'unknown'); a failed key send is 'unknown'.
        """
        try:
            self.native('send', native_id, '--hex', '1b6d', timeout=10)
        except Exception:
            return 'unknown'
        return self.observe_input_queue(native_id)

    def native_command(self, command):
        identity, native_id = command.get('id'), command.get('native_id')
        target = command.get('identity')
        if (command.get('protocol') != 1 or not isinstance(identity, str) or not UUID_RE.fullmatch(identity)
                or not isinstance(native_id, str) or not UUID_RE.fullmatch(native_id)
                or command.get('machine_id') != self.machine_id
                or not isinstance(target, dict) or set(target) != {'id', 'tag', 'workspace'}
                or target.get('id') != native_id or not isinstance(target.get('tag'), str)
                or not target['tag'] or len(target['tag'].encode()) > 512
                or not isinstance(target.get('workspace'), str) or not Path(target['workspace']).is_absolute()
                or len(target['workspace'].encode()) > 8192 or '\0' in target['workspace']
                or type(command.get('deadline_ms')) is not int
                or command.get('kind') not in {'stop', 'capture', 'send'}):
            raise ValueError('invalid_native_command')
        if command['kind'] == 'send':
            native_launch.native_submission(command)
        digest = hashlib.sha256(canonical(command).encode()).hexdigest()
        path = f"/api/machines/{self.machine_id}/native/{native_id}/commands/{identity}/ack"
        db = self.journal.db
        # Serialize on the command UUID even when socket deliveries overlap.
        with self._inflight_lock:
            lock = self._session_locks.setdefault('native-command:' + identity, threading.RLock())
        with lock:
            old = db.execute('SELECT * FROM commands WHERE id=?', (identity,)).fetchone()
            if old and old['digest'] != digest:
                raise ValueError('command_id_conflict')
            def finish(result):
                payload = {'native_id': native_id, 'deadline_ms': command['deadline_ms'], 'result': result}
                with db:
                    db.execute("UPDATE commands SET state='done',result=? WHERE id=?", (canonical(result), identity))
                    self.journal.enqueue('command:' + identity, path, payload)
                return result
            if old:
                # No redispatch after a process died between native effect and receipt.
                return finish(json.loads(old['result']) if old['state'] == 'done'
                              else {'error': 'native_command_outcome_uncertain'})
            with db:
                self.begin_command(identity, digest)
            if command['deadline_ms'] <= time.time()*1000 or command['deadline_ms'] > time.time()*1000+90000:
                return finish({'error': 'native_command_deadline'})
            if db.execute('SELECT 1 FROM launches WHERE native_id=?', (native_id,)).fetchone():
                return finish({'error': 'native_target_managed'})
            try:
                return finish(self.launcher.native_control(command))
            except Exception as exc:
                reason = str(exc)
                if not re.fullmatch(r'[a-z_]{1,80}', reason):
                    reason = 'native_command_outcome_uncertain'
                return finish({'error': reason})

    def stop_pre_native_command(self, command, identity, digest):
        session = command.get('session_id')
        epoch = command.get('epoch')
        if (not isinstance(session, str) or not re.fullmatch(r'[A-Za-z0-9-]{1,80}', session)
                or type(epoch) is not int or epoch < 1 or command.get('tag') != 'task-hub2-' + session):
            raise ValueError('command_fence_conflict')
        # A lost journal row cannot attest to an older dispatch. Fence any
        # queued offer for this epoch without killing a process by an unbound tag.
        result = {'stopped': False, 'error': 'stop_unconfirmed', 'reason': 'stop_unconfirmed', 'stage': 'host_stop'}
        db = self.journal.db
        with db:
            changed = db.execute(
                'INSERT INTO stop_fences(session_id,epoch) SELECT ?,? '
                'WHERE NOT EXISTS(SELECT 1 FROM launches WHERE session_id=?) '
                'ON CONFLICT(session_id) DO UPDATE SET epoch=MAX(stop_fences.epoch,excluded.epoch)',
                (session, epoch, session))
            if changed.rowcount != 1:
                raise ValueError('command_fence_conflict')
            self.begin_command(identity, digest)
            self.finish_command(identity, command, result)
        return result

    def legacy_capture(self, command, row, *, diagnostic=None):
        from .task_output import capture_task_output, bounded_capture, capture_tail, CAPTURE_OUTPUT_BYTES
        native_id, _status = native_control_step(diagnostic,'capture_status',self.resolve_launch_native,row)
        if not native_id:
            raise RuntimeError('capture_identity_unavailable')
        output = (None if command.get('mode') == 'screen' else
                  native_control_step(diagnostic,'capture_retained',capture_task_output,'hub2-' + row['session_id'],row,native_id,limit=CAPTURE_OUTPUT_BYTES))
        if output is None:
            output = capture_tail(native_control_step(diagnostic,'capture_rpc',self.native,'capture',native_id,'--screen','--plain').stdout)
        return {'output': bounded_capture(output)}

    @staticmethod
    def capture_failure(command, reason):
        result={'error':reason,'reason':reason}
        if command.get('capture_binding') is not None:
            result.update(capture_binding=command['capture_binding'],capture_source='unavailable')
        return result

    def finish_command(self, identity, command, result):
        self.journal.db.execute("UPDATE commands SET state='done',result=? WHERE id=?", (canonical(result), identity))
        if (command.get('kind')=='send' and 'wake' not in command
                and result=={'error':'command_outcome_uncertain','reason':'command_outcome_uncertain'}):
            return  # Old servers must never project this as delivered/acked.
        self.journal.enqueue(f"command:{identity}", f"/api/sessions/{command['session_id']}/commands/{identity}/ack"
                             + ("?safety=operator_stop" if command.get("kind") in {"stop","cancel"} else ""),
                             {"epoch": command["epoch"], "result": result})

    def begin_command(self, identity, digest):
        self.journal.db.execute("INSERT INTO commands VALUES(?,?,'executing',NULL)", (identity, digest))

    def _flush_tolerant(self):
        """Flush receipts; a transient Hub failure (HTTP 502, timeout) keeps them
        in the durable outbox for the next pass instead of dropping the live
        websocket, which used to strand pending command acks (intake 8759991d).
        Budget pauses and non-API failures still propagate."""
        try:
            self.journal.flush(self.client)
        except ApiError as error:
            if error.retry_at:
                raise
            logging.getLogger(__name__).warning('Receipt flush deferred status=%s code=%s; outbox retained, socket kept',
                                                error.status, error.code)

    def drain(self, acknowledge=None):
        self.journal.flush(self.client)
        self.reconcile()
        response = self.client.request("GET", "/api/offers")
        for offer in response.get("offers", []):
            self.offer(offer, acknowledge)
        self.journal.flush(self.client)

    def dispatch(self, event, socket, acknowledge):
        try:
            if event.get("type") == "session.command":
                command=event['command']
                result=self.command(command)
                if (command.get('kind')=='send' and 'wake' not in command
                        and command.get('target_kind')!='native'
                        and result=={'error':'command_outcome_uncertain','reason':'command_outcome_uncertain'}):
                    row=self.journal.db.execute('SELECT * FROM launches WHERE session_id=?',(command['session_id'],)).fetchone()
                    if row and row['epoch']==command['epoch'] and row['native_id']:
                        # Journal done-negative precedes this replayable existing
                        # diagnostic transport. Old servers leave it pending.
                        socket.send(canonical({'type':'host.error','stage':'host_command',
                            'reason':'command_outcome_uncertain','session_id':command['session_id'],
                            'message_id':command['id'],'epoch':command['epoch'],
                            'operation_id':row['operation_id'],'native_id':row['native_id'],
                            'command_kind':'send','command_state':'done'}))
            elif event.get("type") == "mailbox.deliver":
                from .messages import deliver
                deliver(self, event["message"])
            elif event.get("type") == "session.offer":
                self.offer(event["offer"], acknowledge)
            elif event.get("type") == "engine.update":
                threading.Thread(target=self.run_engine_update, args=(event["job"],), daemon=True).start()
            elif event.get("type") == "resync":
                self.reconcile()
                self.journal.flush(self.client)
        except OfferAcknowledgementInterrupted:
            offer = event['offer']
            logging.getLogger(__name__).warning(
                'Offer ACK interrupted; awaiting Hub replay session=%s operation=%s',
                offer['session_id'], offer['operation_id'])
            return False
        except Exception as error:
            command=event.get('command')
            command_id=command.get('id') if event.get('type')=='session.command' and isinstance(command,dict) else None
            if not isinstance(command_id,str) or not re.fullmatch('[A-Za-z0-9-]{1,80}',command_id):
                command_id=None
            logging.getLogger(__name__).exception('Host event failed command_id=%s error_type=%s', command_id, type(error).__name__)
            if isinstance(error,ApiError) and error.retry_at:
                self.budget_paused_until = max(getattr(self, 'budget_paused_until', 0), error.retry_at)
                raise
            reason, detail = closed_host_failure(error)
            target = event.get("command") or event.get("message") or event.get("offer") or {}
            stage = 'host_command'
            if event.get('type') == 'session.offer':
                stage = 'host_launch'
                row = self.journal.db.execute(
                    "SELECT state,native_dispatch_started FROM launches WHERE operation_id=? AND session_id=? AND epoch=?",
                    (target.get('operation_id'),target.get('session_id'),target.get('epoch'))).fetchone()
                if row and row['state'] in {'launching','running','aborting','deadline_stopping'} and row['native_dispatch_started'] != 0:
                    stage = 'host_launch_uncertain'
            frame = {"type": "host.error", "reason": reason, "stage": stage, "detail": detail,
                     "session_id": target.get("session_id"), "operation_id": target.get("operation_id"),
                     "message_id": target.get("id")}
            if event.get('type') == 'mailbox.deliver':
                frame['stage'] = 'host_mailbox'
                frame['message_epoch'] = target.get('epoch')
                # Quarantine must bind the actual durable running native, not a
                # session/launch epoch or an ID reported by message input.
                launches = self.journal.db.execute(
                    "SELECT native_id FROM launches WHERE session_id=? AND state='running'",
                    (target.get('session_id'),)).fetchall()
                if len(launches) == 1:
                    frame['native_id'] = launches[0]['native_id']
            if stage == 'host_launch' and target.get("epoch") is not None:
                frame["epoch"] = target.get("epoch")
            # Systems fail loudly (t1801u, intake 41ef7048): every refusal names
            # its session, stage and typed reason in serve.log, not only on the wire.
            logging.getLogger(__name__).error(
                '%s session=%s operation=%s stage=%s reason=%s detail=%s',
                'LAUNCH REFUSED' if frame['stage'] == 'host_launch' else 'HOST EVENT FAILED',
                target.get('session_id'), target.get('operation_id'), frame['stage'], reason, detail)
            self.send_host_error(socket, canonical(frame))

    def send_host_error(self, socket, frame, wait_seconds=HOST_ERROR_RESEND_SECONDS):
        """Deliver a typed failure frame even when its dispatch socket was replaced.

        A launch runs for minutes; if the Hub connection dropped and reconnected
        meanwhile, the offer's socket is dead. Intake 5d958e2d: DESKTOP-FP4OP26
        lost native_goal_delivery_unverified this way (websocket_send_unavailable)
        and the Hub could only report launch_timeout_no_native. Resend once on
        the current socket, waiting briefly for a reconnect.
        """
        try:
            socket.send(frame)
            return
        except RuntimeError as error:
            if str(error) != 'websocket_send_unavailable':
                raise
        deadline = time.monotonic() + wait_seconds
        while True:
            current = getattr(self, '_managed_socket', None)
            if current is not None and current is not socket:
                try:
                    current.send(frame)
                    logging.getLogger(__name__).warning('Host error frame resent on the reconnected socket')
                    return
                except RuntimeError as error:
                    if str(error) != 'websocket_send_unavailable':
                        raise
                    socket = current
            if time.monotonic() >= deadline:
                raise RuntimeError('websocket_send_unavailable')
            time.sleep(0.5)

    def run_engine_update(self, job):
        job_id = job.get("id")
        version_command = job.get("version_command", "")
        update_command = job.get("update_command", "")
        version_re = re.compile(r"(\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?)")

        def _probe_version():
            if not version_command:
                return None
            try:
                proc = subprocess.run(version_command, shell=True, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)
                out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
                m = version_re.search(out)
                return m.group(1) if m else (out.splitlines()[0][:80] if proc.returncode == 0 and out else None)
            except Exception:
                return None

        old_version = _probe_version()
        ok = False
        exit_code = None
        err_text = None
        output = None
        try:
            proc = subprocess.run(update_command, shell=True, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=300)
            exit_code = proc.returncode
            combined = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
            output = combined[-1500:] if combined else None
            if proc.returncode == 0:
                ok = True
            else:
                err_text = f"exit_code_{proc.returncode}" + (f": {combined.splitlines()[-1][:200]}" if combined else "")
        except subprocess.TimeoutExpired:
            err_text = "update_command_timeout"
        except Exception as exc:
            err_text = f"{type(exc).__name__}: {exc}"[:300]

        new_version = _probe_version()
        if self.machine_id and job_id:
            try:
                self.client.request(
                    "POST",
                    f"/api/machines/{self.machine_id}/engine-updates/{job_id}/ack",
                    {
                        "ok": ok,
                        "old_version": old_version,
                        "new_version": new_version,
                        "exit_code": exit_code,
                        "error": err_text,
                        "output": output,
                    },
                )
            except Exception:
                logging.getLogger(__name__).exception("Failed to ack engine update job_id=%s", job_id)
    def _native_progress(self,row,status,activity):
        """Newest real work signal for the Hub progress watchdog: PTY activity,
        agent-hook events and the attempt's stdout/stderr log writes (headless
        engines stream there, so PTY activity alone stays at launch time)."""
        if _registered(row):
            # An externally launched session streams to its own terminal, not to a Hub task log:
            # its PTY activity and agent-hook events are the progress signal.
            values=[value for value in (activity,(status or {}).get('reported_state_event_ms')) if type(value) is int and value>0]
            return max(values,default=None)
        from .task_output import output_activity_ms
        try:
            output=output_activity_ms('hub2-'+row['session_id'],row['operation_id'],row['epoch'],row['workspace'])
        except Exception:
            output=None
        # Without a streaming output log silence cannot be proven: report nothing.
        if type(output) is not int:return None
        # A long tool call (test suite, build, CI wait, sleep, MCP call) writes
        # nothing to the stream until it ends: an unanswered tool call in the
        # stream or a process the engine spawned after launch (an open,
        # parallel or background tool) is work now. Unknown means silence
        # cannot be proven, so nothing is reported.
        from .task_output import open_stream_tool_call, spawned_tool_process
        tool_open=open_stream_tool_call('hub2-'+row['session_id'],row['operation_id'],row['epoch'],row['workspace'])
        spawned=spawned_tool_process((status or {}).get('containment_cgroup') or (status or {}).get('workload_cgroup'))
        if tool_open is None or spawned is None:return None
        busy=int(time.time()*1000) if tool_open or spawned else None
        values=[value for value in (activity,(status or {}).get('reported_state_event_ms'),output,busy) if type(value) is int and value>0]
        return max(values,default=None)
    def _first_activity_source(self, row, native_id, status):
        """Use work observations for this exact native attempt."""
        if not native_id or not isinstance(status, dict):
            return None
        created = status.get('created_at_ms')
        if type(created) is not int:
            return None
        from .task_output import capture_task_output, has_agent_stream_activity, has_pty_work_output
        try:
            output = capture_task_output('hub2-' + row['session_id'], row, native_id)
        except (OSError, RuntimeError, ValueError):
            return None
        if output is not None:
            return 'agent_output' if has_agent_stream_activity(output) else None
        activity_at = status.get('last_activity_ms')
        if type(activity_at) is not int or not created < activity_at <= int(time.time() * 1000) + 5000:
            return None
        try:
            captured = self.native('capture', native_id, '--bytes', '8192', timeout=2, allow_failure=True)
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            return None
        if captured.returncode == 0 and has_pty_work_output(captured.stdout):
            return 'pty_output'
        return None

    def live_sessions(self):
        rows=self.journal.db.execute("SELECT session_id,operation_id,epoch,native_id,tag,workspace,state,native_dispatch_started,registered FROM launches WHERE state IN ('launching','running','aborting','deadline_stopping') ORDER BY session_id LIMIT 100").fetchall()
        result=[]
        prior_activity = getattr(self, '_first_activity_sources', {})
        current_activity = {}
        for row in rows:
            if row['session_id'] in self._inflight and row['state']=='launching':
                native_id,status,phase=None,None,'launching'
            elif not self._workspace_is_available(row['workspace']):
                self._warn_unavailable_workspace(row)
                native_id,status,phase=row['native_id'],None,'unknown'
            else:
                try:
                    native_id,status=self.resolve_launch_native(row)
                except Exception as error:
                    # Never let one launch's resolution failure kill the host loop.
                    # Intake 7051a7c4: sessions 0be0c42d and 41f44e5e mismatched
                    # forever (deleted worktree suffix), logging an ERROR every
                    # few seconds. Bound it: count consecutive mismatches per
                    # session, keep reporting the observation, but drop to a
                    # throttled warning after 5 so the loop cannot spin loudly
                    # forever; a reconciled (exited/absent) native ends it.
                    counts=getattr(self,'_mismatch_counts',None)
                    if not isinstance(counts,dict):
                        counts=self._mismatch_counts={}
                    last_warn=getattr(self,'_mismatch_last_warn',None)
                    if not isinstance(last_warn,dict):
                        last_warn=self._mismatch_last_warn={}
                    mismatch=type(error) is RuntimeError and len(error.args)==1 and error.args[0]=='native_identity_mismatch'
                    if mismatch:
                        counts[row['session_id']]=int(counts.get(row['session_id'],0))+1
                    else:
                        counts.pop(row['session_id'],None)
                    count=int(counts.get(row['session_id'],0)) if mismatch else 0
                    if mismatch and count>5:
                        now_ms=int(time.time()*1000)
                        if now_ms-int(last_warn.get(row['session_id'],0))>=300_000:
                            last_warn[row['session_id']]=now_ms
                            logging.getLogger(__name__).warning(
                                "resolve_launch_native still mismatched session_id=%s %d times; throttling further reports",row['session_id'],count)
                        # Beyond the bound, stop re-reporting the same
                        # observation every sweep: the report channel is
                        # once-per-attempt-per-socket, so re-sending cannot
                        # reconcile a deleted worktree. The loop ends when the
                        # session is reconciled or its commands complete.
                    else:
                        logging.getLogger(__name__).exception(
                            "resolve_launch_native failed session_id=%s; marking launch observation failed", row['session_id'])
                        self._report_native_observation(row)
                    continue
                else:
                    counts=getattr(self,'_mismatch_counts',None)
                    if isinstance(counts,dict):
                        counts.pop(row['session_id'],None)
                phase=str((status or {}).get('phase',(status or {}).get('state',
                    'launching' if row['state']=='launching' else 'missing')))
                if phase == 'running' and (status or {}).get('worker_alive') is False:
                    phase = 'missing'
            activity=(status or {}).get('last_activity_ms',(status or {}).get('updated_at_ms',(status or {}).get('created_at_ms')))
            if type(activity) is not int:activity=None
            exit_code=native_returncode((status or {}).get('exit') or {}) if phase=='exited' else None
            entry={'session_id':row['session_id'],'native_id':native_id,'phase':phase,
                   'last_activity_at':activity,'exit_code':exit_code,
                   'containment_empty':(status or {}).get('containment_empty') is True}
            progress=self._native_progress(row,status,activity)
            # Relative age on the host clock: Hub never compares host and hub clocks.
            if progress is not None:entry['progress_age_ms']=max(0,int(time.time()*1000)-progress)
            if phase == 'running':
                key = (row['session_id'], row['operation_id'], row['epoch'], native_id)
                first_activity = prior_activity.get(key) or (None if _registered(row) else self._first_activity_source(row, native_id, status))
                if first_activity:
                    current_activity[key] = first_activity
                    entry.update(first_activity_source=first_activity, operation_id=row['operation_id'], epoch=row['epoch'])
            result.append(entry)
        self._first_activity_sources = current_activity
        return result

    def resolve_launch_native(self,row, *, timeout=None):
        expected={'tag':row['tag'],'workspace':row['workspace']}
        timeout_args = {} if timeout is None else {'timeout': timeout}
        if row['native_id']:
            return row['native_id'],self.lookup(row['native_id'],expected, **timeout_args)
        if not self._workspace_is_available(row['workspace']):
            self._warn_unavailable_workspace(row)
            return None,None
        if row['native_dispatch_started'] != 1:
            return None,None
        selector=f"{row['workspace']}:{row['tag']}"
        status=self.launcher.status(selector,workspace=row['workspace'], **timeout_args)
        native_id=status.get('id') if isinstance(status,dict) else None
        if (not isinstance(native_id,str) or not UUID_RE.fullmatch(native_id)
                or not isinstance(status.get('labels'),dict)
                or status['labels'].get('hub.attempt') != self.attempt_label(row['session_id'],row['operation_id'],row['epoch'])
                or status.get('tag')!=row['tag']
                or not same_workspace(status.get('workspace'),row['workspace'])):
            return None,None
        with self.journal.db:
            self.journal.db.execute("UPDATE launches SET native_id=? WHERE session_id=? AND epoch=? AND native_id IS NULL",
                                    (native_id,row['session_id'],row['epoch']))
        return native_id,status

    def publish_managed_readiness(self, socket=None):
        """Bind optional code readiness to this daemon's actual current socket."""
        socket = socket if socket is not None else getattr(self, '_managed_socket', None)
        ready = getattr(self, '_managed_code_ready', False)
        if socket is None or not (ready or getattr(self, '_managed_ready_published', False)):
            return
        try:
            socket.send(canonical({'type':'managed.claude.ready','protocol':'hub2-managed-claude-exec-v1','ready':ready}))
            self._managed_ready_published = ready
        except Exception:
            pass  # A reconnect/observation failure never blocks normal host work.

    def strict_wake_supported(self):
        # Optional transport negotiation only. No provider, config or start gate.
        if sys.platform != 'linux' or not isinstance(getattr(self,'executable',None),str):
            return False  # Native strict receipt support is explicitly Linux-only.
        try:
            path = Path(self.executable).resolve(strict=True)
            def identity():
                item = path.stat()
                return (str(path),item.st_dev,item.st_ino,item.st_size,item.st_mtime_ns,item.st_ctime_ns)
            before = identity()
            cached = getattr(self,'_strict_wake_capability',None)
            if cached is not None and cached[0] == before:
                return cached[1]
            response = self.native('send','--help',allow_failure=True,timeout=2)
            required = {'--strict','--enter','--expect-tag','--expect-workspace',
                        '--expect-created-at-ms','--idempotency-key','--deadline-ms'}
            supported = (response.returncode == 0 and len(response.stdout) <= 16384
                         and required <= set(re.findall(r'--[a-z][a-z-]*',response.stdout)))
            if identity() != before:
                return False
            self._strict_wake_capability = (before,supported)
            return supported
        except (OSError,ValueError,RuntimeError,subprocess.SubprocessError):
            return False

    def _central_claude_active(self):
        """True when local-mode or hub-hub-claude profile Claude launches should materialize central hub-claude."""
        configuration = getattr(self.launcher, 'config', {})
        if configuration.get('private_provider_homes', False) or 'claude' not in self.engines:
            return False
        claude_route = configuration.get('routes', {}).get('claude')
        if claude_route not in (LOCAL_ROUTES['claude'], {'provider': 'claude', 'profile': 'hub-hub-claude'}):
            return False
        if credential_delivery.delivered(self) is not None or getattr(self, '_managed_code_ready', False):
            return True
        try:
            return bool(self.launcher.managed_claude_readiness())
        except Exception:
            return False

    def _claude_auth_status_cached(self):
        """Return cached local Claude auth status ('ok'|'expired'|'unknown') without blocking."""
        now = time.monotonic()
        cached = getattr(self, '_claude_auth_cache', None)
        if cached is not None and now - cached[1] < 60.0:
            return cached[0]
        if not getattr(self, '_claude_auth_probing', False):
            self._claude_auth_probing = True
            def _refresh():
                try:
                    status = probe_local_claude_auth_status(spawn_environment(False))
                    self._claude_auth_cache = (status, time.monotonic())
                finally:
                    self._claude_auth_probing = False
            threading.Thread(target=_refresh, name='hub2-claude-auth-probe', daemon=True).start()
        return cached[0] if cached is not None else 'unknown'

    def preflight_held_engines(self, now=None):
        """Engines gated out of placement until a real health check passes (AC3)."""
        holds = getattr(self, '_engine_preflight_holds', None)
        held = set(holds) if isinstance(holds, dict) else set()
        hub_unhealthy = getattr(self, '_hub_unhealthy_engines', None)
        if isinstance(hub_unhealthy, set):
            held |= hub_unhealthy
        return held

    def probe_engine_health(self, engine):
        """Run a real health check for one gated engine. Returns (ok, reason)."""
        if engine == 'go':
            from . import opencode_accounts
            return opencode_accounts.probe_go_engine_health(getattr(self.launcher, 'config', None))
        if engine == 'pgx':
            return probe_pgx_endpoint_health()
        if engine == 'claude':
            status = probe_local_claude_auth_status(spawn_environment(False))
            return (status != EXPIRED, None if status != EXPIRED else 'engine_auth_expired')
        available = self.launcher.capabilities()
        return (bool(available.get(engine)), None if available.get(engine) else 'engine_unavailable')

    def check_held_engines_once(self, now=None, wall_now_ms=None):
        """Refresh PGX availability and clear held engines only on a real pass."""
        now = time.monotonic() if now is None else now
        wall_now_ms = int(time.time() * 1000) if wall_now_ms is None else wall_now_ms
        last_probes = getattr(self, '_engine_preflight_last_probe', None)
        if not isinstance(last_probes, dict):
            last_probes = self._engine_preflight_last_probe = {}
        cleared = []
        for engine in sorted(_due_engine_probes(self, now)):
            last_probes[engine] = now
            try:
                res = self.probe_engine_health(engine)
                ok = res[0] if isinstance(res, tuple) else bool(res)
            except Exception:
                ok = False
            if not ok and engine == 'pgx':
                holds = getattr(self, '_engine_preflight_holds', None)
                if not isinstance(holds, dict):
                    holds = self._engine_preflight_holds = {}
                holds[engine] = now
                (getattr(self, '_engine_health_passed', None) or {}).pop(engine, None)
            if ok and engine in self.preflight_held_engines():
                holds = getattr(self, '_engine_preflight_holds', None)
                if isinstance(holds, dict):
                    holds.pop(engine, None)
                hub_unhealthy = getattr(self, '_hub_unhealthy_engines', None)
                if isinstance(hub_unhealthy, set):
                    hub_unhealthy.discard(engine)
                passed = getattr(self, '_engine_health_passed', None)
                if not isinstance(passed, dict):
                    passed = self._engine_health_passed = {}
                passed[engine] = {'ok': True, 'checked_at': wall_now_ms}
                cleared.append(engine)
                logging.getLogger(__name__).info('ENGINE HEALTH RESTORED engine=%s', engine)
        return cleared

    def _schedule_held_engine_probes(self):
        if getattr(self, '_engine_health_probing', False) or not _due_engine_probes(self, time.monotonic()):
            return
        self._engine_health_probing = True

        def _run():
            try:
                self.check_held_engines_once()
            finally:
                self._engine_health_probing = False

        threading.Thread(target=_run, name='hub2-engine-health-probe', daemon=True).start()

    def heartbeat(self,labels,include_native_sessions=True):
        self._schedule_held_engine_probes()
        available=self.launcher.capabilities()
        held=self.preflight_held_engines()
        engines=sorted(engine for engine in self.engines.intersection(available) if available[engine] and engine not in held)
        # One complete mode declaration per engine; old generic/scoped hints keep
        # their meaning for consumers and hosts that do not know this declaration.
        modes = ['modes:v1:'+engine+':'+''.join(short for mode,short in
                 (('headless','h'),('interactive','i')) if mode in available[engine])
                 for engine in engines if re.fullmatch(r'[A-Za-z0-9_.-]{1,48}',engine)
                 and available[engine].intersection({'headless','interactive'})]
        # A complete modes:v1 declaration supersedes the legacy interactive:<engine>
        # hint (Hub reads the declaration first). Repeating it spent one of the 32
        # legacy slots per engine and, with zai/zcodex enrolled, evicted
        # repo-identity:v1 and every workspace:repo-* token (intake a59390a6).
        declared = {mode.split(':')[2] for mode in modes}
        capabilities=['headless']+modes+[cap+':'+engine for engine in engines for cap in sorted(available[engine]-{'headless'})
                                          if not (cap == 'interactive' and engine in declared)]
        advertisement = getattr(self, 'advertisement', None)
        resource_tags = advertisement.tags() if advertisement is not None else []
        workspace_tags = [tag for tag in resource_tags if tag.startswith('workspace:')]
        resource_tags = [tag for tag in resource_tags if not tag.startswith('workspace:')]
        # Accepted configuration leads the payload: when derived engine hints
        # overflow the 32-slot heartbeat they are shed by the bound below,
        # never an accepted tag, and never with an exception before the
        # socket/heartbeat connection.
        capabilities = list(dict.fromkeys(resource_tags + capabilities))
        # Intake 2a10faf7: repo-identity:v1 and workspace-preflight:v1 are
        # reserved protocol markers, not opportunistic fills. They join the
        # payload before the sheddable credential/auth hints below, so a
        # 32-slot overflow sheds those hints instead of dropping the markers
        # and every workspace:repo-* token (which made the Hub refuse
        # repo-only starts with 503 repository_workspace_unavailable).
        if REPOSITORY_IDENTITY_CAPABILITY not in capabilities:
            capabilities.append(REPOSITORY_IDENTITY_CAPABILITY)
        if 'workspace-preflight:v1' not in capabilities:
            capabilities.append('workspace-preflight:v1')
        configuration = getattr(self.launcher, 'config', {})
        central_claude = self._central_claude_active()
        # Known-negative default local Claude auth (no access AND no refresh
        # material, no alternate source for the effective home/profile/env)
        # must not be promoted into authenticated eligibility. The installed
        # binary and configured local-delivery route stay advertised as
        # engine/mode support; only the credentials:local source hint is
        # withdrawn. Unknown cases (refresh material, overrides, keychain or
        # non-linux platforms, unreadable files) stay unverified, never
        # rejected on expiry alone. No network probes, refreshes or writes.
        try:
            claude_default_missing = (_default_claude_auth_state(spawn_environment(False)) == MISSING)
        except Exception:
            claude_default_missing = False
        claude_local_expired = (
            not central_claude
            and not configuration.get('private_provider_homes', False)
            and 'claude' in engines
            and configuration.get('routes', {}).get('claude') == LOCAL_ROUTES['claude']
            and claude_default_missing
            and self._claude_auth_status_cached() == EXPIRED
        )
        if claude_local_expired:
            capabilities.append('auth:expired:l:claude')
        if not configuration.get('private_provider_homes', False):
            # Execution-source hints only, never login/account health proof.
            # Custom routes cannot inherit a canonical account association.
            accounts = {'codex': 'codex', 'claude': 'claude', 'go': 'shared-go',
                        'zai': 'zai-central', 'antigravity': 'gemini', 'copilot': 'copilot'}
            go_accounts_configured = set()
            if 'go' in engines and configuration.get('routes', {}).get('go') == LOCAL_ROUTES['go']:
                try:
                    from . import opencode_accounts
                    go_accounts_configured = set(opencode_accounts.load_go_account_auths(configuration))
                except Exception:
                    go_accounts_configured = set()
            for engine in engines:
                if engine not in accounts or configuration.get('routes', {}).get(engine) != LOCAL_ROUTES[engine]:
                    continue
                if engine == 'claude' and (claude_local_expired or claude_default_missing):
                    continue
                engine_accounts = ['shared-go'] + ([a for a in ('go-orin',) if a in go_accounts_configured]) if engine == 'go' else [accounts[engine]]
                for acct in engine_accounts:
                    for mode in ('headless', 'interactive'):
                        if mode in available[engine]:
                            capabilities.append('credentials:local:' + mode + ':' + engine + ':' + acct)
        capabilities = capabilities[:32]
        missing_markers = [marker for marker in (REPOSITORY_IDENTITY_CAPABILITY, 'workspace-preflight:v1')
                           if marker not in capabilities]
        if missing_markers:
            # Resource tags plus engine declarations alone overflow the bound:
            # evict the lowest-priority engine tail to restore the reserved
            # markers rather than silently losing repo-only placement.
            capabilities = capabilities[:32 - len(missing_markers)] + missing_markers
        if (len(capabilities) < 32 and 'claude' in engines and not central_claude
                and not configuration.get('private_provider_homes', False)
                and configuration.get('routes', {}).get('claude') == LOCAL_ROUTES['claude']):
            try:
                # Bounded known contexts only; a cold/label context stays unknown.
                contexts = []
                journal = getattr(self, 'journal', None)
                if journal is not None:
                    contexts = [row[0] for row in journal.db.execute(
                        'SELECT workspace FROM launches ORDER BY rowid DESC LIMIT 16').fetchall()]
                contexts += [str(root) for root in getattr(self, 'roots', [])[:4]]
                contexts = list(dict.fromkeys(value for value in contexts if isinstance(value, str) and value.startswith('/')))[:4]
                modes = [short for mode, short in (('headless', 'h'), ('interactive', 'i')) if mode in available['claude']]
                markers = local_claude_missing_contexts(contexts, modes, spawn_environment(False))
                capabilities.extend(markers[:32-len(capabilities)])
            except Exception:
                pass  # Read-only observation is never a heartbeat/start gate.
        self._managed_code_ready = False
        if len(capabilities) < 32 and 'claude' in engines:
            try:
                if self.launcher.managed_claude_readiness():
                    capabilities.append('managed:hub-claude:opus:medium:v1')
                    self._managed_code_ready = True
            except Exception:
                pass  # Code readiness is an optional observation, never a heartbeat gate.
        # The reserved markers above are always present here, so qualified
        # repo-only tokens always ride along in the workspace allowance
        # (intake 2a10faf7). Only a defensive failure to reserve falls back
        # to dropping them with an explicit overflow signal.
        if REPOSITORY_IDENTITY_CAPABILITY in capabilities and 'workspace-preflight:v1' in capabilities:
            if len(capabilities) < 32:
                # Intake 6b3b340c (operation 35e2b548:0): hosts with the
                # orchestrate workspace fix advertise it. Routing selects only
                # capable hosts for purpose=orchestrate and otherwise fails
                # closed with orchestrate_capability_unavailable instead of
                # dispatching to an old host that refuses invalid_session_purpose.
                capabilities.append('purpose:orchestrate:v1')
        else:
            # Preserve the 32 non-workspace capability bound and every legacy
            # label. Without a marker slot, repo-only placement is unavailable.
            qualified = [tag for tag in workspace_tags if tag.startswith('workspace:')
                         and QUALIFIED_WORKSPACE.fullmatch(tag[len('workspace:'):])]
            if qualified:
                qualified_set = set(qualified)
                workspace_tags = [tag for tag in workspace_tags if tag not in qualified_set]
                if INVENTORY_OVERFLOW_TAG not in workspace_tags:
                    workspace_tags.append(INVENTORY_OVERFLOW_TAG)
        # Optional wake negotiation never evicts an existing resource, mode,
        # credential, auth or repository observation from the legacy budget.
        # A full host truthfully defers wakes while ordinary work stays usable.
        if len(capabilities) < 32:
            capabilities.append('session-wakes:strict-inbox:v1' if self.strict_wake_supported() else 'session-wakes:v1')
        # Clone-on-start for repo-only launches; it extends repo-identity:v1 and
        # takes only a free slot, never evicting an existing observation.
        if len(capabilities) < 32 and REPOSITORY_IDENTITY_CAPABILITY in capabilities and getattr(self, 'roots', None):
            capabilities.append(REPOSITORY_CLONE_CAPABILITY)
        # Workspace inventory has its own protocol allowance; repository count
        # must never evict engine/credential hints or silently lose clone labels.
        capabilities.extend(workspace_tags)
        passed_checks = dict(getattr(self, '_engine_health_passed', None) or {})
        hb_kwargs = {'engine_health_checks': passed_checks} if passed_checks else {}
        if include_native_sessions:
            hb_response = self.client.heartbeat(labels,engines,capabilities,native_sessions=self.live_sessions(),**hb_kwargs)
            self._apply_heartbeat_health_response(hb_response, passed_checks)
            self.publish_managed_readiness()
            try:
                credential_delivery.request(self)  # Bounded single-inflight daemon worker; never waits.
            except Exception:
                pass
            # Observation transport is independent of managed lifecycle/admission.
            # Failed/unsupported collection never publishes an empty replacement.
            inventory = getattr(self.launcher, 'inventory', None)
            publish = getattr(self.client, 'publish_native_inventory', None)
            if self.machine_id and callable(inventory) and callable(publish):
                # One observational worker per bridge; collection/upload must not
                # delay connection, offers, managed heartbeats or safety stops.
                with _NATIVE_INVENTORY_START_LOCK:
                    stopped = getattr(self, '_native_inventory_stop', None)
                    if stopped is None:
                        stopped = self._native_inventory_stop = threading.Event()
                    if stopped.is_set():
                        return
                    previous = getattr(self, '_native_inventory_thread', None)
                    if previous is None or not previous.is_alive():
                        machine_id = self.machine_id
                        def publish_observation():
                            try:
                                observation = inventory()
                                if not stopped.is_set():
                                    publish(machine_id, observation, stop_event=stopped)
                            except Exception:
                                logging.getLogger(__name__).warning('Native inventory publication unavailable')
                        self._native_inventory_thread = threading.Thread(target=publish_observation, name='hub2-native-inventory', daemon=True)
                        self._native_inventory_thread.start()
        else:
            hb_response = self.client.heartbeat(labels,engines,capabilities,**hb_kwargs)
            self._apply_heartbeat_health_response(hb_response, passed_checks)
            self.publish_managed_readiness()

    def adopt_registered(self, entries):
        """Intake 36f9e4b5: journal an already-running session the Hub registered.
        The native is only observed (aplexer status); it is never started, stopped or written to.
        From here the ordinary reconcile loop reports its verified exit like any Hub session."""
        if not isinstance(entries, list):
            return
        db = self.journal.db
        for entry in entries[:50]:
            try:
                if (not isinstance(entry, dict) or not isinstance(entry.get('session_id'), str)
                        or not isinstance(entry.get('operation_id'), str) or type(entry.get('epoch')) is not int
                        or not isinstance(entry.get('native_id'), str) or not UUID_RE.fullmatch(entry['native_id'])
                        or not isinstance(entry.get('workspace'), str) or not isinstance(entry.get('tag'), str)
                        or type(entry.get('runtime_deadline')) is not int or len(entry['operation_id']) > 200):
                    continue
                if db.execute('SELECT 1 FROM launches WHERE session_id=? OR operation_id=? OR native_id=?',
                              (entry['session_id'], entry['operation_id'], entry['native_id'])).fetchone():
                    continue
                if self.lookup(entry['native_id'], {'tag': entry['tag'], 'workspace': entry['workspace']}, timeout=10) is None:
                    continue
                digest = hashlib.sha256(canonical({k: entry[k] for k in ('session_id', 'operation_id', 'epoch', 'native_id', 'workspace', 'tag')}).encode()).hexdigest()
                with db:
                    db.execute(
                        "INSERT OR IGNORE INTO launches(operation_id,session_id,epoch,digest,workspace,tag,native_id,state,interactive,runtime_deadline,native_dispatch_started,registered) "
                        "VALUES(?,?,?,?,?,?,?,'running',1,?,1,1)",
                        (entry['operation_id'], entry['session_id'], entry['epoch'], digest, entry['workspace'], entry['tag'],
                         entry['native_id'], entry['runtime_deadline']))
                logging.getLogger(__name__).info('Adopted registered session=%s native=%s tag=%s', entry['session_id'], entry['native_id'], entry['tag'])
            except Exception:
                logging.getLogger(__name__).warning('Registered session adoption deferred session=%s', entry.get('session_id') if isinstance(entry, dict) else None, exc_info=True)

    def _apply_heartbeat_health_response(self, response, sent_checks):
        if isinstance(response, dict) and response.get('registered_sessions'):
            self.adopt_registered(response['registered_sessions'])
        if sent_checks:
            passed = getattr(self, '_engine_health_passed', None)
            if isinstance(passed, dict):
                for engine, item in sent_checks.items():
                    if passed.get(engine) == item:
                        passed.pop(engine, None)
        if isinstance(response, dict):
            unhealthy = response.get('unhealthy_engines')
            if isinstance(unhealthy, list):
                self._hub_unhealthy_engines = {e for e in unhealthy if isinstance(e, str)}
            elif 'ok' in response:
                self._hub_unhealthy_engines = set()

    def safety_pause(self,machine_id):
        self.reconcile()
        if time.time()*1000 < self.budget_safety_paused_until:
            time.sleep(min(5,max(0.01,self.budget_safety_paused_until/1000-time.time())))
            return
        self.journal.flush(self.client,safety_only=True)
        with self.client.socket(machine_id,safety=True) as socket:
            while time.time()*1000 < self.budget_paused_until:
                active=self.journal.db.execute("SELECT 1 FROM launches WHERE state IN ('running','aborting','deadline_stopping','launching') LIMIT 1").fetchone()
                try:
                    event=json.loads(socket.recv(timeout=min(5 if active else 60,max(0.01,self.budget_paused_until/1000-time.time()))))
                    if event.get('type')=='session.command' and event.get('command',{}).get('kind') in {'stop','cancel'}:
                        self.command(event['command'])
                except TimeoutError:
                    pass
                self.reconcile()
                self.journal.flush(self.client,safety_only=True)

    def serve(self, machine_id, labels):
        logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
        try:
            github_ok, github_source = github_auth.bootstrap_status()
            if github_ok:
                logging.getLogger(__name__).info('GitHub auth ready source=%s', github_source)
            else:
                logging.getLogger(__name__).error(
                    'ALERT hub2-host: GitHub authentication status check failed (finding=%s)',
                    github_source)
        except Exception:
            logging.getLogger(__name__).warning('GitHub auth bootstrap probe failed')
        with _NATIVE_INVENTORY_START_LOCK:
            previous_stop = getattr(self, '_native_inventory_stop', None)
            if previous_stop is not None:
                previous_stop.set()
            self._native_inventory_stop = threading.Event()
        credential_delivery.start(self)
        self._launch_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix='hub2-launch')
        self._command_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='hub2-command')
        self._worker_slots = threading.BoundedSemaphore(32)
        stop = threading.Event()
        def beats():
            try:
                from .dapier_credentials import request_maintenance
                request_maintenance()
                def tick():
                    self.heartbeat(labels)
                    request_maintenance()
                run_heartbeat_loop(tick, stop)
            finally:
                self.journal.close_thread()
        thread = threading.Thread(target=beats, name='hub2-live-session-heartbeat', daemon=True)
        thread.start()
        observer = None
        observer_spec = getattr(self, '_alert_observer_spec', None)
        if observer_spec is not None:
            try:
                from . import alert_broker
                observer = alert_broker.start_optional(observer_spec)
            except Exception:
                pass  # Optional observation never gates the primary host.
        try:
            self._serve(machine_id, labels)
        finally:
            with _NATIVE_INVENTORY_START_LOCK:
                self._native_inventory_stop.set()
            if observer is not None:
                alert_broker.stop_optional(observer)
            credential_delivery.stop(self)
            stop.set()
            thread.join(timeout=1)
            self._launch_pool.shutdown(wait=False)
            self._command_pool.shutdown(wait=False)

    def _serve(self, machine_id, labels):
        self.machine_id=machine_id
        stop_slots = threading.BoundedSemaphore(4)
        if not hasattr(self, '_inflight'):
            self._inflight, self._inflight_lock = set(), threading.Lock()
        if not hasattr(self, '_inflight_commands'):
            self._inflight_commands = set()
        self._session_locks = getattr(self, '_session_locks', {})
        self._command_busy = 0
        # Offers that arrive while every worker slot is busy wait here, unacked,
        # and launch as slots free; a full queue is backpressure, never a
        # disconnect (which would fail every in-flight claim ack).
        pending = collections.deque()
        resync_offers = threading.Event()
        delay = 1
        while True:
            safety=time.time()*1000 < self.budget_paused_until
            try:
                if safety:
                    self.safety_pause(machine_id)
                    continue
                self._managed_socket = None
                self.heartbeat(labels)
                with self.client.socket(machine_id) as socket:
                    self._managed_socket = socket
                    self.publish_managed_readiness(socket)
                    logging.getLogger(__name__).info('Host connected machine=%s', machine_id)
                    waiters, waiter_lock = {}, threading.Lock()
                    pool, commands, slots = self._launch_pool, self._command_pool, self._worker_slots
                    def acknowledge(session, epoch, workspace_binding=None, _socket=socket, _waiters=waiters, _lock=waiter_lock):
                        ready = OfferAcknowledgement(workspace_binding)
                        with _lock:
                            _waiters[(session, epoch)] = ready
                        try:
                            frame = offer_ack_frame(session, epoch, workspace_binding)
                            for attempt in range(CLAIM_ACK_ATTEMPTS):
                                try:
                                    _socket.send(frame)
                                except RuntimeError as error:
                                    if str(error) != 'websocket_send_unavailable':
                                        raise
                                    raise OfferAcknowledgementInterrupted('websocket_send_unavailable') from None
                                if ready.ready.wait(CLAIM_ACK_WAIT_SECONDS):
                                    break
                                # Unanswered is not refused: the Hub answers a
                                # repeated ACK for an already-claimed offer as a duplicate.
                                logging.getLogger(__name__).warning('Claim ack unanswered; resending session=%s attempt=%d', session, attempt + 1)
                            return ready.wait(0)
                        finally:
                            with _lock:
                                _waiters.pop((session, epoch), None)
                    def execute(event, session, _socket=socket, _acknowledge=acknowledge, _slots=slots):
                        is_command = event.get('type') == 'session.command'
                        command_obj = event.get('command') if is_command and isinstance(event.get('command'), dict) else None
                        command_id = command_obj.get('id') if command_obj and isinstance(command_obj.get('id'), str) else None
                        is_readonly_capture = bool(command_obj and command_obj.get('kind') == 'capture' and command_obj.get('target_kind') != 'native')
                        needs_resync = False
                        try:
                            if is_command:
                                with self._inflight_lock:
                                    self._command_busy += 1
                            logging.getLogger(__name__).info('Host event type=%s session=%s', event.get('type'), session)
                            lock_key = ('capture:' + command_id) if (is_readonly_capture and command_id) else session
                            with self._inflight_lock:
                                lock = self._session_locks.setdefault(lock_key, threading.RLock())
                            if command_obj and command_obj.get('kind') == 'cancel':
                                self.dispatch(event, _socket, _acknowledge)
                            elif (command_obj and command_obj.get('kind') == 'stop'
                                  and command_obj.get('pre_native') is True
                                  and self.command(command_obj, pre_dispatch_only=True) is not None):
                                pass  # The journal fenced dispatch without waiting for the launch.
                            else:
                                with lock:
                                    needs_resync = self.dispatch(event, _socket, _acknowledge) is False
                            if needs_resync:
                                return
                            self._flush_tolerant()
                            if is_command:
                                # Distinct from the per-offer line: a command is not a launch result.
                                logging.getLogger(__name__).info('Host command complete kind=%s command_id=%s session=%s',
                                    event['command'].get('kind'), event['command'].get('id'), session)
                            else:
                                logging.getLogger(__name__).info('Host event complete session=%s', session)
                        except Exception:
                            logging.getLogger(__name__).exception('Host worker failed session=%s', session)
                        finally:
                            if is_command:
                                # Let the receive loop reconcile promptly (e.g. a confirmed
                                # stop's exit receipt) instead of idling in a long recv.
                                with self._inflight_lock:
                                    self._command_busy -= 1
                                    if command_id:
                                        self._inflight_commands.discard(command_id)
                                self._command_settled_at = time.monotonic()
                            with self._inflight_lock:
                                if event.get('type') == 'session.offer':
                                    self._inflight.discard(session)
                                if is_readonly_capture and command_id:
                                    self._session_locks.pop('capture:' + command_id, None)
                            if needs_resync:
                                resync_offers.set()
                            _slots.release()
                            self.journal.close_thread()
                    next_live_session_heartbeat = time.monotonic() + LIVE_SESSION_HEARTBEAT_SECONDS
                    next_queue_report = time.monotonic() + LAUNCH_QUEUE_REPORT_SECONDS
                    next_offer_resync = 0
                    self._flush_tolerant()
                    self.reconcile()
                    delay = 1
                    while True:
                        if time.time() * 1000 < self.budget_paused_until:
                            break
                        now = time.monotonic()
                        if now >= next_live_session_heartbeat:
                            self.heartbeat(labels)
                            next_live_session_heartbeat = time.monotonic() + LIVE_SESSION_HEARTBEAT_SECONDS
                        if resync_offers.is_set() and now >= next_offer_resync:
                            # Replay on the current socket after releasing in-flight deduplication.
                            resync_offers.clear()
                            try:
                                socket.send(canonical({'type': 'resync'}))
                            except RuntimeError:
                                resync_offers.set()
                                raise
                            next_offer_resync = now + 5
                        active = self.journal.db.execute("SELECT 1 FROM launches WHERE state IN ('running','aborting','deadline_stopping','launching') LIMIT 1").fetchone()
                        while pending and slots.acquire(blocking=False):
                            entry = pending.popleft()
                            offer = entry['event'].get('offer') if entry['kind'] == 'offer' else None
                            if (offer is not None and offer.get('claimed') is not True
                                    and isinstance(offer.get('expires_at'), (int, float))
                                    and offer['expires_at'] <= time.time() * 1000):
                                # The Hub stopped leasing it; it re-offers or reaps, never this host.
                                slots.release()
                                with self._inflight_lock:
                                    self._inflight.discard(entry['session'])
                                logging.getLogger(__name__).warning('Queued offer expired before a launch slot freed session=%s', entry['session'])
                                continue
                            entry['pool'].submit(execute, entry['event'], entry['session'])
                        if pending and time.monotonic() >= next_queue_report:
                            for depth, entry in enumerate(pending, 1):
                                if entry['kind'] == 'offer':
                                    self.report_launch_queued(socket, entry['event'].get('offer') or {}, depth, 'launch_slots')
                            next_queue_report = time.monotonic() + LAUNCH_QUEUE_REPORT_SECONDS
                        outbox_waiting = self.journal.db.execute("SELECT 1 FROM outbox LIMIT 1").fetchone() is not None
                        command_hot = (self._command_busy > 0
                                       or time.monotonic() - getattr(self, '_command_settled_at', -10) < 3)
                        recv_timeout = 0.25 if pending or command_hot else 1 if outbox_waiting else 5 if (active or resync_offers.is_set()) else min(
                            LIVE_SESSION_HEARTBEAT_SECONDS,
                            max(0.01, next_live_session_heartbeat - now),
                        )
                        try:
                            event = json.loads(socket.recv(timeout=recv_timeout))
                            if event.get('type') == 'offer_queued':
                                # The Hub extended a queued offer's lease; launch it under that expiry.
                                for entry in pending:
                                    offer = entry['event'].get('offer') if entry['kind'] == 'offer' else None
                                    if (offer is not None and offer.get('session_id') == event.get('session_id')
                                            and offer.get('epoch') == event.get('epoch')
                                            and isinstance(event.get('expires_at'), int)):
                                        offer['expires_at'] = max(offer.get('expires_at') or 0, event['expires_at'])
                            elif event.get('type') == 'ack':
                                with waiter_lock:
                                    ready = waiters.get((event.get('session_id'), event.get('epoch')))
                                    if ready:
                                        ready.accept(event)
                            elif event.get('type') == 'error' and (event.get('session_id'), event.get('epoch')) in waiters:
                                logging.getLogger(__name__).error('Hub refused offer claim session=%s epoch=%s error=%s',
                                                                  event.get('session_id'), event.get('epoch'), str(event.get('error'))[:80])
                                with waiter_lock:
                                    ready = waiters.get((event.get('session_id'), event.get('epoch')))
                                    if ready:
                                        ready.reject(event)
                            elif event.get('type') == 'workspace.preflight':
                                result = self.preflight_workspace(event.get('workspace'))
                                socket.send(json.dumps({
                                    'type': 'workspace.preflight.result',
                                    'request_id': event.get('request_id'),
                                    **result,
                                }))
                            elif event.get('type') == 'session.offer':
                                session = event.get('offer', {}).get('session_id')
                                with self._inflight_lock:
                                    if session in self._inflight:
                                        continue
                                    if pending or not slots.acquire(blocking=False):
                                        if len(pending) >= LAUNCH_BACKLOG_MAX:
                                            # Hub re-offers an unclaimed attempt; never drop the connection.
                                            logging.getLogger(__name__).warning('Launch backlog full; deferring offer session=%s', session)
                                            continue
                                        self._inflight.add(session)
                                        self._session_locks.setdefault(session, threading.RLock())
                                        pending.append({'kind': 'offer', 'event': event, 'session': session, 'pool': pool})
                                        logging.getLogger(__name__).info('Launch queued on host session=%s depth=%d', session, len(pending))
                                        self.report_launch_queued(socket, event.get('offer') or {}, len(pending), 'launch_slots')
                                        continue
                                    self._inflight.add(session)
                                    self._session_locks.setdefault(session, threading.RLock())
                                pool.submit(execute, event, session)
                            elif event.get('type') == 'session.command' and event.get('command', {}).get('target_kind') == 'native':
                                session = 'native:' + str(event['command'].get('native_id'))
                                with self._inflight_lock:
                                    self._session_locks.setdefault(session, threading.RLock())
                                if pending or not slots.acquire(blocking=False):
                                    # Backpressure, never a disconnect that fails every pending claim ACK.
                                    pending.append({'kind': 'command', 'event': event, 'session': session, 'pool': commands})
                                    continue
                                commands.submit(execute, event, session)
                            elif event.get('type') == 'session.command' and isinstance(event.get('command'), dict) and isinstance(event['command'].get('session_id'), str):
                                # Never run a command on the receive loop: a 28s
                                # send would starve recv/heartbeats and delay every
                                # later ack. The per-session lock keeps ordering for
                                # mutating commands; read-only captures run on their
                                # own lock; in-flight command IDs are deduplicated so
                                # redeliveries cannot saturate the command pool.
                                session = event['command']['session_id']
                                command_id = event['command'].get('id') if isinstance(event['command'].get('id'), str) else None
                                with self._inflight_lock:
                                    if command_id and command_id in self._inflight_commands:
                                        continue
                                    if command_id:
                                        self._inflight_commands.add(command_id)
                                    self._session_locks.setdefault(session, threading.RLock())
                                logging.getLogger(__name__).info('Host command received kind=%s command_id=%s session=%s',
                                    event['command'].get('kind'), command_id, session)
                                if (event['command'].get('kind') in {'stop', 'cancel'}
                                        and event['command'].get('pre_native') is True
                                        and stop_slots.acquire(blocking=False)):
                                    commands.submit(execute, event, session, _slots=stop_slots)
                                    continue
                                if pending or not slots.acquire(blocking=False):
                                    pending.append({'kind': 'command', 'event': event, 'session': session, 'command_id': command_id, 'pool': commands})
                                    continue
                                commands.submit(execute, event, session)
                            else:
                                self.dispatch(event, socket, acknowledge)
                        except TimeoutError:
                            pass
                        now = time.monotonic()
                        if now >= next_live_session_heartbeat:
                            self.heartbeat(labels)
                            next_live_session_heartbeat = time.monotonic() + LIVE_SESSION_HEARTBEAT_SECONDS
                        self.reconcile()
                        self._flush_tolerant()
            except Exception as error:
                self._managed_socket = None
                with self._inflight_lock:
                    while pending:
                        entry = pending.popleft()
                        if entry['kind'] == 'offer':
                            self._inflight.discard(entry['session'])
                        elif entry.get('command_id'):
                            self._inflight_commands.discard(entry['command_id'])
                logging.getLogger(__name__).exception('Host disconnected machine=%s', machine_id)
                if isinstance(error,ApiError) and error.retry_at:
                    self.budget_paused_until=max(self.budget_paused_until,error.retry_at)
                    if safety:self.budget_safety_paused_until=max(self.budget_safety_paused_until,error.retry_at)
                # Backoff does not issue empty-queue reads or claim a launch completed.
                time.sleep(delay)
                delay = min(delay * 2, 60)
