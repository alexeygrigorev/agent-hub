/** Fixed API routes only. Every call re-enters the ordinary Hub HTTP auth path. */
type Method = 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE';
export interface ToolRoute { name: string; description: string; method: Method; path: string; cli: string[]; }
const routes: ToolRoute[] = [];
function tool(name: string, method: Method, path: string, description: string, cli: string[] = []) {
  routes.push({ name, method, path, description, cli });
}
tool('repos_list', 'GET', '/api/repos', 'Private repository registry; query org, status (active/archived/duplicate), flagged=true.', ['repos list']);
tool('repos_show', 'GET', '/api/repos/{name}', 'Repository metadata and canonical duplicate target.', ['repos show']);
tool('repos_edit', 'PATCH', '/api/repos/{name}', 'Operator-only repository fields (create or update): payload canonical_url (required for create), purpose, status, duplicate_of, domains, aliases, metadata.', ['repos add', 'repos edit']);
tool('status', 'GET', '/api/status', 'Authorized status; query accepts since, task, project, host, after, limit.', ['status']);
tool('machines_available', 'GET', '/api/machines/available', 'List available machines.', ['machines available']);
tool('fleet', 'GET', '/api/fleet', 'Fleet machines, native sessions, agents, accounts and launch lineage. Sessions paged (sessions_limit/cursor); sections= subsets.', ['fleet']);
tool('resources', 'GET', '/api/fleet/resources', 'Resource utilization, placement settings, measured session statistics and recent watchdog reaps.', ['resources']);
tool('resource_sessions', 'GET', '/api/fleet/resources/sessions', 'Durable per-session resource ledger; query filters project, engine and kind.', []);
tool('resource_reaps', 'GET', '/api/fleet/resources/reaps', 'Confirmed watchdog reaps with actor, time, reason, freed memory and intake linkage.', []);
tool('quota', 'GET', '/api/quota?view=fleet', 'Quota usage and reset evidence; query filters match hub quota.', ['quota']);
tool('usage_history', 'GET', '/api/monitoring/history?kind=quota_window', 'Shared persisted usage history used by the dashboard and TBM; query range=24h/7d/30d, kind=quota_window/quota/tokens, machine optional. Unknown points stay gaps.', ['quota history']);
tool('auth_status', 'GET', '/api/auth/me', 'Safe human login identity (human credentials only).', ['auth status']);
tool('heartbeat', 'POST', '/api/heartbeat', 'Report own agent liveness (health:report scope).', ['heartbeat']);
for (const [name, mode] of [['start_agent', 'headless'], ['start_session', 'interactive'], ['plan_agent', 'plan']] as const) {
  tool(name, 'POST', mode === 'plan' ? '/api/fleet/plan' : '/api/fleet/launches', `Legacy fleet ${mode}: provide the same JSON as the CLI; placement/admission unchanged.`, [name.replaceAll('_', '-')]);
}
tool('sessions_link', 'POST', '/api/sessions/{id}/link', 'Link intake; scoped workers must match task, machine and workspace; idempotent.', ['sessions link']);
tool('sessions_list', 'GET', '/api/sessions', 'List sessions; query view=lifecycle grouped, view=breakdown&by=host,engine,account counts; state, limit, cursor filter.', ['sessions', 'sessions list', 'sessions count']);
tool('driver_status', 'GET', '/api/driver', 'Operator driver/session/schedule status, startup delivery and scheduled-ping receipts.', ['driver status']);
for (const action of ['start', 'stop', 'restart']) tool(`driver_${action}`, 'POST', `/api/driver/${action}`,
  'Operator only. Stable key; start/restart accept engine, host and workspace; start also accepts force. Start creates an interactive singleton and its 15-minute prompt schedule. Retry uncertain actions with the same key and payload.', [`driver ${action}`]);
tool('sessions_tree', 'GET', '/api/sessions/tree', 'Session requester/parent tree.', ['sessions tree']);
tool('sessions_start', 'POST', '/api/sessions', 'Queue session: workspace or registered repo owner/name, brief, name, mode=headless|interactive, parent_id, intake_task_id, key, with_goal, effort=low|medium|high|max, needs (machine labels). Engine defaults to tier policy; explicit engine or tier=deep requires engine_override_reason. Headless requires intake_task_id and nonempty AC. Scope flags never block starts. Unmet needs hold: needs_unmet. Admission unchanged. Follow-ups: interactive with_goal or headless native resume. Poll sessions_show/commands; queued/transported is not execution.', ['sessions start', 'sessions override']);
tool('sessions_show', 'GET', '/api/sessions/{id}', 'Session binding and observed state.', ['sessions show']);
tool('sessions_commands', 'GET', '/api/sessions/{id}/commands', 'Read command results; recorded/transported is not acknowledged execution.', ['sessions commands']);
for (const action of ['send', 'capture', 'stop']) tool(`sessions_${action}`, 'POST', `/api/sessions/{id}/${action}`,
  action === 'capture' ? 'Queue a sanitized capture; payload: key, max_bytes, screen. Poll sessions_commands for the result.' :
  `DESTRUCTIVE: queue ${action}; payload: key${action === 'send' ? ', body' : action === 'stop' ? ', reason (required when the session shows recent work: the default is to fix the cause, not to stop it)' : ''}. Never infer completion from enqueue; poll sessions_commands.`, [`sessions ${action}`]);
tool('sessions_cancel', 'POST', '/api/sessions/{id}/cancel', 'Cancel owned held/queued/unclaimed offered intent before start authorization. payload key (reuse). no_native_start means cancelled, not confirmed native stop.', ['sessions cancel']);
tool('sessions_protect', 'POST', '/api/sessions/{id}/protect', 'Permanently protect owned session from automated cleanup; exact current owner credential family required. payload key. No unprotect/native effect.', ['sessions protect']);
tool('sessions_wake', 'POST', '/api/sessions/{id}/wake', 'Durable verified-send wake. Payload: key, at (ISO or now), prompt. Future wake suppresses stall recovery; missing ack after 10m opens attention and intake note. Read history via sessions_show.', ['sessions wake']);
tool('sessions_ping', 'POST', '/api/sessions/{id}/ping', 'Recurring Hub ping (external /loop, any engine). Payload: every_seconds 60..604800, prompt. Coalesces while busy; ends with the session; replaces an existing ping.', ['sessions ping create', 'loop set']);
tool('sessions_ping_clear', 'POST', '/api/sessions/{id}/ping-clear', 'Clear the ping; the session may clear its own when done. Payload: reason.', ['sessions ping disable', 'loop clear']);
tool('sessions_pings', 'GET', '/api/sessions/{id}/pings', 'Ping state, history, failures.', ['sessions ping show', 'loop show']);
tool('sessions_cleanup', 'POST', '/api/sessions/cleanup', 'DESTRUCTIVE when dry_run=false: plan/apply cleanup through existing custody guards. Explicit payload dry_run=true for a preview.', ['sessions cleanup']);
tool('sessions_observe', 'POST', '/api/sessions/observations', 'Host-only lifecycle observation; ownership remains server validated.', ['sessions observe']);
for (const action of ['send', 'reply']) tool(`bus_${action}`, 'POST', `/api/bus/${action}`, 'DESTRUCTIVE: send a durable message using payload from_actor, to_actor, kind, body, idempotency_key and optional thread_id, reply_to, lease_epoch' + (action === 'send' ? '; to_actor session:<id> or tag@machine types into a session on any host' : '') + '.', action === 'send' ? [action, 'msg send'] : [action, 'msg reply']);
tool('bus_inbox', 'GET', '/api/bus/inbox', 'Inbox query: actor, limit, cursor.', ['inbox', 'msg inbox']);
tool('bus_show', 'GET', '/api/bus/messages/{id}', 'Read a message and its delivery state.', ['show', 'msg show', 'msg status']);
for (const stage of ['ack', 'accept', 'complete']) tool(`bus_${stage}`, 'POST', `/api/bus/messages/{id}/${stage}`, `Explicitly ${stage} a message; optional payload lease_epoch.`, [stage]);
tool('msg_send', 'POST', '/api/bus/send', 'DESTRUCTIVE: send a durable message: payload to_actor (session:<id>, tag@machine, agent:<name>, human:<sub>), body, idempotency_key (retry with the SAME key); optional delivery tui|inbox, deliver_by_s, thread_id, ref, as (delegate-checked named agent).', ['msg send', 'send']);
tool('msg_reply', 'POST', '/api/bus/reply', 'DESTRUCTIVE: reply in a thread: payload reply_to, body, idempotency_key; optional from_actor/to_actor, delivery, ref, as (delegate-checked).', ['msg reply', 'reply']);
tool('msg_inbox', 'GET', '/api/bus/inbox', 'Inbox long poll: query actor (or as), unread=1, thread, wait 0..60 s in one bounded request, limit, cursor. Reading marks delivered.', ['msg inbox', 'inbox']);
tool('msg_show', 'GET', '/api/bus/messages/{id}', 'Read one message; the recipient view marks it read. Query as optional (delegate-checked).', ['msg show', 'show']);
tool('msg_ack', 'POST', '/api/bus/messages/{id}/ack', 'DESTRUCTIVE: acknowledge as the recipient; payload lease_epoch, as (delegate-checked) optional.', ['msg ack', 'ack']);
tool('msg_status', 'GET', '/api/bus/messages/{id}/status', 'Delivery state, stage times and metadata-only audit events (no body). Query as optional.', ['msg status']);
tool('claims_list', 'GET', '/api/bus/claims', 'Claims query: project, holder, all.', ['claims']);
tool('bus_activity', 'GET', '/api/bus/activity', 'Check active claims/recent messages before overlapping work. Query: workspace, project, holder, actor, limit, all.', ['activity']);
tool('claims_create', 'POST', '/api/bus/claims', 'Claim a scope using project, scope, holder, ttl_ms, lease_epoch.', ['claim']);
tool('claims_release', 'POST', '/api/bus/claims/{id}/release', 'Release a claim; id may be project:scope (encoded as one segment).', ['release']);
tool('tasks_submit', 'POST', '/api/fleet/tasks', 'Submit authorized work; payload prompt, approved_action, needs, workspace, idempotency_key and routing preferences, or tasks batch. Explicit deep-tier or deep-model requests require a nonempty engine_override_reason explaining why deep reasoning is needed.', ['submit']);
tool('routing_machines', 'GET', '/api/fleet/routing/machines', 'Capability and model advertisements.', ['routing-machines']);
tool('device_pending', 'GET', '/api/device/pending', 'Pending host/agent device approvals (admin).', ['device-pending']);
tool('model_policy', 'GET', '/api/fleet/routing/policy', 'Configured model policy.', ['model-policy']);
tool('jobs_list', 'GET', '/api/fleet/tasks', 'Recent routed tasks.', ['jobs']);
tool('jobs_show', 'GET', '/api/fleet/tasks/{id}', 'Task state, report and artifacts.', ['job']);
tool('task_result', 'POST', '/api/fleet/tasks/{id}/result', 'Assigned host only: status/report/artifacts/confirmed_exit.', ['task-result']);
tool('artifact', 'GET', '/api/fleet/tasks/{id}/artifacts/{name}', 'Fetch a sanitized PNG as the API base64 DTO.', ['artifact']);
tool('stats', 'GET', '/api/intake/stats', 'Authorized intake timing table and DONE aggregates. Query window=24h|7d|30d|all, project, sort, order=asc|desc. Unknown values include reasons.', ['stats']);
tool('intake_stats', 'GET', '/api/intake/tasks/{id}/stats', 'Intake creation, first native start, DONE, lead/cycle/wall/active durations, attempts, engines/accounts and blockers, with unknown reasons.', ['intake stats']);
tool('asks_read', 'GET', '/api/asks/{view}', 'Ask ledger view list (query state, agent_id, intake), messages (agent_id, role, since) or summary.', ['asks list', 'asks tail', 'asks search', 'asks summary']);
tool('asks_write', 'POST', '/api/asks/{op}', "Ask ledger op ingest: Alexey's message verbatim, idempotent on agent+msg_id, {source:'bot', agents:[{agent_id, agent_name, messages:[{msg_id:'tNNNNu', role:'user', ts, text, intake_id?}]}]}; map/dismiss/verify: ask_id + intake_id, ac_line? / reason / evidence; check; settings.", ['asks record', 'asks map', 'asks dismiss', 'asks verify', 'asks check', 'asks settings']);
tool('intake_create', 'POST', '/api/intake/tasks', 'File verbatim task: payload key, project, title, text, transcription, source {type,reference,timestamp}, optional acceptance_criteria (nullable bounded text; required non-empty before assign/start), optional priority high|normal|low (default normal; queue candidate order).', ['intake create']);
tool('intake_promote', 'POST', '/api/intake/tasks/{id}/promote', 'Promote an intake to the front of the autonomous queue: sets promoted_at; promoted intakes are picked first (newest promotion first), ahead of priority high > normal > low, and override retry backoff. Payload: key, expected_version (same CAS rules as intake_update; retried automatically when omitted).', ['intake promote']);
tool('intake_depend', 'POST', '/api/intake/tasks/{id}/depend', 'Prerequisite: {key,expected_version,on,remove?}. Same project, acyclic. Blocks starts until DONE; operator force overrides.', ['intake depend']);
tool('intake_blocker', 'POST', '/api/intake/tasks/{id}/blocker', 'Blocker: {key,expected_version,title,text,acceptance_criteria,blocker_key?}. Atomically creates/links a follow-up (blocker_key shares one open prerequisite across parents) and blocks the original, which resumes automatically when it is DONE. Never close/delete. Callable with a session token for its own intake.', ['intake blocker']);
tool('intake_decompose', 'POST', '/api/intake/tasks/{id}/decompose', 'Decompose: {key,expected_version,workspace?}. Deep-tier agent creates child intakes with AC/dependencies; canonical admission applies.', ['intake decompose']);
tool('intake_summary', 'GET', '/api/intake/summary', 'Authorized counts/recent tasks; optional project.', ['intake summary']);
tool('intake_list', 'GET', '/api/intake/tasks', 'One page: query status, project, q (dedup substring over title/project/text/context, max 128), archived, all, after, revision, authorization_valid_until, limit, list_token. Limit default 25 max 100. Full walk: list_token=new then after+list_token (survives churn; restart once on 410). Without token: after+revision+auth, restart on stale_snapshot. CLI --all walks all pages; --search TEXT sets q.', ['intake list']);
tool('intake_forgotten', 'GET', '/api/intake/forgotten', 'Authorized forgotten open intakes: id, title, age_ms, last_session, state, reason, restart queue; optional project query.', ['intake forgotten']);
tool('intake_audit', 'GET', '/api/intake/tasks/{id}/audit', 'Append-only lifecycle audit for full id or prefix; survives task row.', ['intake audit']);
tool('intake_audit_recent', 'GET', '/api/intake/audit', 'Recent authorized lifecycle events; query limit, after, revision.');
for (const action of ['show', 'history', 'links', 'context']) tool(`intake_${action}`, 'GET', `/api/intake/tasks/{id}${action === 'show' ? '' : '/' + action}`, `Read task ${action} by full id or unique prefix (min 6 chars).`, [`intake ${action}`]);
const intakeDescriptions = {
  continue: 'Task context only; payload key, expected_version. Does not launch.',
  update: 'Update/close task; CLI payload. Omitted key is generated; omitted expected_version uses bounded CAS retry; explicit versions never retry. done requires DONE note with commit SHA/deploy URL, Live check: command/URL and Result: output. Cancel requires reason plus superseded_by or reason containing dropped by Alexey. acceptance_criteria accepts null to clear; priority accepts high|normal|low (queue candidate order). Project/title/AC changes re-hint scope and invalidate scope decisions. worktree_close_gate blocks done unless force+reason.',
  append: 'Append payload {key,expected_version,note:{text,source?}} or {key,expected_version,event:{kind,...}}. session: native_id/hub_session_id, optional provenance; link ownership enforced. Operator external registration: {kind:"session",native_id:"FULL_UUID",host:"MACHINE_ID",verify_live:true}; fresh census required, not launch proof. scope_decision is operator-only: in_scope/gray_adr/out_of_scope/wrong_project; task text cannot approve itself. Intake text re-hints scope and invalidates scope decisions.',
  assign: 'Queue a Hub session; CLI payload requires key, expected_version. Returns placement holds. Empty AC: acceptance_criteria_required. Scope flag is informational and never refuses assign.',
};
for (const action of ['continue', 'update', 'append', 'assign'] as const) tool(`intake_${action}`, 'POST', `/api/intake/tasks/{id}${action === 'update' ? '' : '/'}${action === 'append' ? 'events' : action === 'update' ? '' : action}`, intakeDescriptions[action], action === 'update' ? ['intake update', 'intake close'] : [`intake ${action}`]);
tool('intake_amend', 'POST', '/api/intake/tasks/{id}/amend', 'Append AC or notes with provenance to a running intake.', ['intake amend']);
tool('worktree_list', 'GET', '/api/intake/tasks/{id}/worktrees', 'Intake worktrees and close_gate.', ['worktree list']);
tool('worktree_write', 'POST', '/api/intake/tasks/{id}/worktrees/{action}', 'action register {key, worktree: {machine, path, branch?}} | refresh | remove {key, worktree_id?}.', ['worktree register', 'worktree refresh', 'worktree remove']);
for (const group of ['rules', 'grants']) {
  tool(`intake_${group}`, 'GET', `/api/intake/${group}`, `List operator ${group}.`, [`intake ${group}`]);
  tool(`intake_${group}_write`, 'POST', `/api/intake/${group}`, `Operator-only ${group} mutation; payload matches web API.`);
}
tool('intake_revoke', 'POST', '/api/intake/grants/{id}/revoke', 'Revoke a grant, preserving history.', ['intake revoke']);
tool('intake_grantees', 'GET', '/api/intake/grantees', 'Operator only: discover active grantable agent credential metadata for an actor: query actor.', ['intake grantees']);
tool('handoff_page', 'GET', '/api/intake/handoff', 'One snapshot-pinned handoff page. Follow next with revision and authorization_valid_until; never treat a page as a complete handoff.', ['handoff']);
for (const [name, path] of [['list', ''], ['participants', '/participants'], ['get', '/{id}'], ['members', '/{id}/members'], ['history', '/{id}/messages']] as const)
  tool(`conversations_${name}`, 'GET', '/api/conversations' + path, 'Read authorized conversations; query matches CLI filters/pagination.', [`conversations ${name}`]);
for (const [name, path] of [['create', ''], ['send', '/{id}/messages'], ['read', '/{id}/read'], ['members_add', '/{id}/members'], ['members_remove', '/{id}/members/remove']] as const)
  tool(`conversations_${name}`, 'POST', '/api/conversations' + path, `${name === 'send' ? 'DESTRUCTIVE: ' : ''}Conversation ${name}; payload matches the CLI/web API; author identity is server-derived.`, name.includes('members') ? [] : [`conversations ${name}`]);
for (const [name, path] of [['agents', '/api/agents'], ['liveness', '/api/liveness'], ['checks', '/api/checks'], ['metrics', '/api/metrics']] as const)
  tool(name, 'GET', path, `Read authorized ${name} dashboard data.`, name === 'metrics' ? ['metrics get'] : []);
tool('checks_write', 'PUT', '/api/checks', 'Operator-only scheduled checks configuration.');
tool('checks_run', 'POST', '/api/checks/{id}/run', 'DESTRUCTIVE: run an existing check and its configured actions.');
for (const action of ['archive', 'unarchive']) tool(`conversations_${action}`, 'POST', `/api/conversations/{id}/${action}`, `Conversation ${action}; existing member permissions apply.`);
tool('conversations_links_search', 'GET', '/api/conversations/links', 'Find linked conversations using the existing web API query.');
tool('conversations_links', 'GET', '/api/conversations/{id}/links', 'List linked task, session and artifact references.', ['conversations links']);
tool('conversations_follow_through', 'GET', '/api/conversations/{id}/follow-through', 'Read typed conversation follow-through authority facts and obligations.', ['conversations follow-through']);
tool('conversations_link_show', 'GET', '/api/conversations/{id}/links/{link_id}', 'Read one authorized link reference.');
tool('conversations_link_create', 'POST', '/api/conversations/{id}/links', 'Attach a link using payload kind, ref and idempotency_key.');
tool('conversations_link_remove', 'DELETE', '/api/conversations/{id}/links/{link_id}', 'Remove a conversation link with existing membership/ownership checks.');
tool('conversations_automation', 'PUT', '/api/conversations/{id}/automation', 'Operator-only configure an existing conversation automation grant.');
tool('conversations_automation_remove', 'DELETE', '/api/conversations/{id}/automation', 'Operator-only revoke conversation automation.');
tool('fleet_claim_policy', 'GET', '/api/fleet/claim-policy', 'Read configured workspace claim-admission policy.');
tool('fleet_claim_policy_write', 'PUT', '/api/fleet/claim-policy', 'Operator-only claim-admission policy update.');
tool('monitoring_disk', 'GET', '/api/monitoring/disk', 'Authorized disk monitoring dashboard.');
tool('monitoring_health', 'GET', '/api/monitoring/health', 'Authorized host health monitoring dashboard.');
tool('accounts_write', 'PUT', '/api/fleet/accounts', 'Operator-only account registry update.');
tool('limits', 'GET', '/api/fleet/limits', 'Operator-only per-engine and per-account concurrency caps with current usage.', ['limits show']);
tool('limits_set', 'PATCH', '/api/fleet/limits', 'Operator-only live, persisted concurrency cap set: payload target (engine or account), max_concurrency 1..100, allow_lower. Raise-only unless allow_lower.', ['limits set']);
export const MCP_ROUTES = routes;
export const CLI_EXCLUSIONS: Record<string, string> = {
  'fleet-reservations': 'Admin-only reserved fleet launch rows include native and Hub session identities; inspect with the operator CLI, never agent MCP tools.',
  'fleet-capacity-history': 'Admin-only account capacity observations are operator diagnostics, never agent MCP tools.',
  'intake merge-check': 'Host-local: runs git and gh in a checkout, then records merge evidence; deliberate CLI step. The close gate itself is enforced for MCP intake_update (intake 2e00e01f).',
  'intake merge-state': 'Read of the merge gate; shown on intake_show (merge_state) and GET /api/intake/merge-state.',
  'intake reevaluate': 'Operator-only: restarts Hub acceptance verification and the merge gate for a failed intake (Hub2); deliberate CLI step, not an agent tool.',
  'intake rearm': 'Operator-only: re-arms a refused Hub continuation on an open intake (Hub2).',
  'intake queue': 'Read of the autonomous intake queue (GET /api/intake/queue); MCP callers inspect queue health via ops_status or intake_list.',
  'machines remove': 'Operator-only machine retirement; deliberate CLI step, not an agent tool.',
  'machines revoke': 'Admin-only hard hide of a machine with credential kill; deliberate CLI step, not an agent tool.',
  'host': 'Host-daemon administration (enroll, serve, heartbeat, self-update) runs on the host machine with its machine credential; not a model tool.',
  'host-goal': 'Operator set/inspect of durable host bring-up state; deliberate CLI step, not an agent tool.',
  'limits disable': 'Operator-only reversible account routing switch; deliberate CLI step, not an agent tool.',
  'limits enable': 'Operator-only reversible account routing switch; deliberate CLI step, not an agent tool.',
  'host-release': 'Operator release pin for a checkout-installed host; deliberate CLI step, not an agent tool.',
  'launcher-release': 'Operator release pin for a checkout-installed launcher; deliberate CLI step, not an agent tool.',
  'msg agent-credential': 'Writes a new private local credential file; MCP cannot write host files.',
  'msg agent-delegate': 'Operator grant of named-agent delegation to an MCP client; deliberate CLI step.',
  'agents create': 'Operator-only named-agent credential minting writes a private host profile; deliberate CLI step, not an MCP tool.',
  'agents show': 'Operator-only named-agent configuration inspection; deliberate CLI step, not an MCP tool.',
  'agents sticky': 'Operator-only sticky machine pins and forward-claim family grants; deliberate CLI step, not an MCP tool.',
  'agents claim': 'The sticky session claims its own forward target with its worker credential; deliberate session-side CLI step, not an MCP tool.',
  'agents forward': 'Operator-only named-agent session forwarding management; deliberate CLI step, not an MCP tool.',
  'msg readdress': 'Operator re-address of an undelivered session message; deliberate CLI step.',
  'msg whoami': 'Reports the local CLI identity source; MCP callers are identified by their own login.',
  'models': 'Model map listing (family -> latest model id) is an operator/agent CLI read of GET /api/model-map; CLI-only.',
  'models list': 'Model map listing (family -> latest model id) is a CLI read of GET /api/model-map; CLI-only.',
  'models show': 'One model map family; CLI read of GET /api/model-map/{family}; CLI-only.',
  'models resolve': 'Shows the model id a family name resolves to right now; start requests resolve the same way server-side; CLI-only.',
  'models set-latest': 'Operator-only model map write when a new model version ships; deliberate CLI step, not an MCP tool.',
  'repos seed': 'Local-only parser reads the private project map and submits bounded seed batches.',
  'repos hold': 'Operator-only owner push hold; deliberate CLI step, not an MCP tool.',
  'repos holds': 'Push-hold listing for launcher and pre-push gates; CLI-only.',
  'repos release': 'Operator-only clearing of an owner push hold; deliberate CLI step, not an MCP tool.',
  'repos refresh': 'Local-only scanner invokes git/gh on host directories; MCP cannot scan the host filesystem.',
  'sessions warnings': 'Long-running warning display is CLI-only by product scope.',
  'sessions audit': 'Idle-audit action log and manual run are operator oversight; the Hub scheduler owns execution and the sessions UI plus hub sessions audit CLI own the display.',
  'sessions ack': 'Long-running warning snooze is CLI-only by product scope.',
  'sessions dismiss': 'Operator dismissal of a terminal session attention item is CLI-only by product scope.',
  'sessions events': 'Warning acknowledgement history is CLI-only by product scope.',
  'sessions first-attempt-report': 'First-attempt outcome ledger is a client-side aggregation over the sessions listing; MCP callers use sessions_list and compute the same normalized outcomes.',
  'engines add': 'Operator credential import reads private native files; never expose provider credentials through model tools.',
  'engines import-native': 'Host-local operator action reads private native Claude credentials; never expose credential collection through model tools.',
  'engines default-claude enroll': 'Operator-only control of the opt-in one-way default Claude credential consumer on this host (a native credential writer); binds the local native login and reads it, never a model tool.',
  'engines default-claude status': 'Operator-only control of the opt-in one-way default Claude credential consumer on this host (a native credential writer); local read-only enrollment state; deliberate CLI step, not an agent tool.',
  'engines default-claude check': 'Operator-only control of the opt-in one-way default Claude credential consumer on this host (a native credential writer); dry-run verdict against the central generation; deliberate CLI step, not an agent tool.',
  'engines default-claude disable': 'Operator-only control of the opt-in one-way default Claude credential consumer on this host (a native credential writer); removes the enrollment; deliberate CLI step, not an agent tool.',
  'engines default-claude enable-writes': 'Operator-only control of the opt-in one-way default Claude credential consumer on this host (a native credential writer); turns native writes on only after a separately verified legacy-writer handoff; never an agent tool.',
  'engines default-claude observe': 'Operator-only control of the opt-in one-way default Claude credential consumer on this host (a native credential writer); returns it to observe-only; deliberate CLI step, not an agent tool.',
  'engines registry list': 'Operator-only inspection of the per-engine update-command registry (the commands hosts run on update); deliberate CLI step, not a model tool.',
  'engines registry remove': 'Operator-only mutation of the per-engine update-command registry (the commands hosts run on update); never exposed to model tools.',
  'engines registry set': 'Operator-only mutation of the per-engine update-command registry (the commands hosts run on update); never exposed to model tools.',
  'engines login': 'Hub-central provider login needs a human browser consent and a pasted one-time code; never through model tools.',
  'engines maintain': 'Operator trigger for Hub credential refresh and direct provider quota; the cron already runs it.',
  'engines list': 'Operator credential-management inventory is inspected through the CLI or dedicated account UI.',
  'engines remove': 'Operator credential withdrawal stays in the explicit credential-management CLI/UI workflow.',
  'engines recommend': 'Read-only placement recommendation preview for CLI/backup callers; MCP callers use plan_agent or sessions_start (intake 83d27f69).',
  'engines status': 'Operator read of per-host engine sync status; deliberate CLI step, not an agent tool.',
  'engines cancel': 'Admin cancel of a pending engine rollout that restores the prior bundle version (intake 8cc9e31a, rollout 0de287c8); an operator incident action, never an agent tool.',
  'engines update': 'Operator rollout of Hub-managed engine versions to hosts (intake 8cc9e31a); a fleet-wide change, never an agent tool.',
  'engines versions': 'Operator read of the Hub-managed engine version catalog and per-host rollout state (intake 8cc9e31a); CLI view.',
  'engines sync': 'Local enrolled-host engine installation; no second remote executor.',
  'engines quota': 'Local private-account probes for the server collector; model tools read sanitized server quota instead.',
  'login': 'Host/agent pairing is performed outside model tools using hub login and explicit device approval; never return credentials in tool output.',
  'auth login': 'Use MCP OAuth/DCR/PKCE or hub auth login outside tools; no credential disclosure.',
  'auth logout': 'Use OAuth revocation or hub auth logout outside tools; revoking the current connection is transport account management.',
  'run': 'Local foreground host daemon; remote MCP must not install or start another host executor.',
  'fleet-host': 'Local host dispatcher; existing enrolled hosts own execution.',
  'subscriptions': 'Local subscription collection/reporting requires host files and host identity; safe reported subscriptions are in fleet.',
  'subscriptions disable': 'Local-only host subscription change; MCP cannot edit host subscription files.',
  'subscriptions enable': 'Local-only host subscription change; MCP cannot edit host subscription files.',
  'bridge': 'Local native mailbox bridge; existing hosts own it.',
  'bridge-resume': 'Local journal acknowledgement, no server API.',
  'workclaim-sync': 'Local native work-claim bridge; existing hosts own it.',
  'sessions host-receive': 'Local native executor, no second remote dispatcher.',
  'conversations bridge': 'Local native conversation bridge, no second remote dispatcher.',
  'task-artifact': 'Local reviewed PNG upload can exceed the bounded MCP request size; use assigned-host hub task-artifact. Download is exposed as artifact.',
  'metrics post': 'Local dashboard report projection reads host files; hosts publish it and the metrics tool reads authorized reports.',
  'update': 'Local-only CLI zipapp updater; downloads and verifies the current release for local installation.',
  'webhooks create': 'Mints a one-time route bearer secret that must never flow through model tool output or logs; operator CLI delivers it to a private 0600 file or explicit stdout.',
  'webhooks delete': 'Operator-only destructive route administration stays in the explicit CLI workflow.',
  'webhooks list': 'Route administration inventory is operator-only product scope; operators use the CLI or dashboard.',
  'webhooks show': 'Route administration detail is operator-only product scope; operators use the CLI or dashboard.',
  'webhooks deliveries': 'Delivery inspection is operator-only product scope; operators use the CLI or dashboard.',
  'webhooks test': 'Injects payloads into live sessions; stays an explicit operator action in the CLI, not a model tool.',
  'webhooks update': 'Operator-owned webhook route edits stay an explicit CLI/dashboard step, not a model tool.',
  'schedule create': 'Operator-owned cron configuration launches sessions on a timer; deliberate CLI/UI step, not a model tool.',
  'schedule delete': 'Operator-only destructive schedule administration stays in the explicit CLI workflow.',
  'schedule list': 'Schedule administration inventory is operator-only product scope; operators use the CLI or dashboard.',
  'schedule show': 'Schedule administration detail is operator-only product scope; operators use the CLI or dashboard.',
  'schedule pause': 'Operator cron lifecycle control stays an explicit operator action in the CLI.',
  'schedule resume': 'Operator cron lifecycle control stays an explicit operator action in the CLI.',
  'schedule runs': 'Run history inspection is operator-only product scope; operators use the CLI or dashboard.',
  'schedule tick': 'A manual tick fires sessions outside their cron; stays an explicit operator action in the CLI.',
  'worktree repair-locks': 'Host-local repair of git worktree locks left by terminal Hub sessions (intake f49b4d69); runs on the owning host against its own checkouts, dry-run by default - never an agent tool.',
  'prompts create': 'Operator-owned prompt library content that later launches sessions (intake 19ec91c2); deliberate CLI/UI step, not a model tool.',
  'prompts delete': 'Operator-only destructive prompt library administration stays in the explicit CLI workflow.',
  'prompts list': 'Prompt library inventory is operator-only product scope; operators use the CLI or /prompts.html.',
  'prompts show': 'Prompt library detail is operator-only product scope; operators use the CLI or /prompts.html.',
  'prompts render': 'Rendering previews operator-owned prompt templates; operator-only product scope, use the CLI or /prompts.html.',
  'prompts update': 'Operator-owned prompt library edits stay an explicit CLI/UI step, not a model tool.',
  'schedules create': 'Operator-owned session schedules launch work on a timer (intake 19ec91c2); deliberate CLI/UI step, not a model tool.',
  'schedules delete': 'Operator-only destructive session schedule administration stays in the explicit CLI workflow.',
  'schedules deliveries': 'Schedule delivery inspection is operator-only product scope; operators use the CLI or dashboard.',
  'schedules fire': 'A manual fire enqueues a session outside its schedule; stays an explicit operator action in the CLI.',
  'schedules list': 'Session schedule inventory is operator-only product scope; operators use the CLI or dashboard.',
  'schedules pause': 'Operator schedule lifecycle control stays an explicit operator action in the CLI.',
  'schedules resume': 'Operator schedule lifecycle control stays an explicit operator action in the CLI.',
  'schedules show': 'Session schedule detail is operator-only product scope; operators use the CLI or dashboard.',
  'ops heartbeat': 'Host ops-watchdog and orchestrator tick reports for Hub-side liveness (intake 500fd60b); a model tool must not fake liveness for the session it runs in.',
  'ops status': 'Operator view of orchestrator/watchdog liveness and backlog idle episodes; alerts reach operators through the existing alert path.',
};
export function publicTools() {
  return routes.map(r => {
    const slots = [...r.path.matchAll(/\{(\w+)\}/g)].map(m => m[1]);
    const properties: Record<string, unknown> = Object.fromEntries(slots.map(s => [s, { type: 'string', minLength: 1, maxLength: 256 }]));
    if (r.method === 'GET' || r.name === 'sessions_cleanup') properties.query = { type: 'object', additionalProperties: { type: ['string', 'number', 'boolean'] } };
    // JSON Schema already admits any object keys; additionalProperties:true would only add bytes.
    if (r.method !== 'GET') properties.payload = { type: 'object', description: 'JSON request body.' };
    return { name: r.name, description: r.description, inputSchema: { type: 'object', properties, ...(slots.length ? { required: slots } : {}), additionalProperties: false },
      annotations: toolAnnotations(r) };
  });
}
/** Tools that POST only to queue a read of native state; they never type into or alter a session. */
const READ_ONLY_POSTS = new Set(['sessions_capture']);
/** MCP annotation hints, emitting only values that differ from the spec's conservative defaults
 * (readOnlyHint=false, idempotentHint=false) or that clients must see explicitly. destructiveHint
 * stays explicit on every tool; idempotentHint is meaningful only for non-read-only tools and no
 * write route is advertised as idempotent, so it is never emitted. */
export function toolAnnotations(r: Pick<ToolRoute, 'name' | 'method'>) {
  const readOnly = r.method === 'GET' || READ_ONLY_POSTS.has(r.name);
  return readOnly ? { readOnlyHint: true, destructiveHint: false, openWorldHint: false }
    : { destructiveHint: true, openWorldHint: false };
}
export function toolRequest(origin: string, name: string, args: unknown, authorization: string): Request {
  const route = routes.find(r => r.name === name);
  if (!route) throw new Error('unknown_tool');
  if (!args || typeof args !== 'object' || Array.isArray(args)) throw new Error('invalid_arguments');
  const a = args as Record<string, any>;
  const slots = [...route.path.matchAll(/\{(\w+)\}/g)].map(m => m[1]);
  if (Object.keys(a).some(k => ![...slots, 'query', ...(route.method !== 'GET' ? ['payload'] : [])].includes(k))) throw new Error('invalid_arguments');
  let path = route.path;
  for (const slot of slots) {
    const v = a[slot];
    if (typeof v !== 'string' || !v || v.length > 256 || v === '.' || v === '..' || /[\x00-\x20\x7f\\%?#]/.test(v) || (v.includes('/') && route.name !== 'claims_release')) throw new Error('invalid_path_argument');
    path = path.replace('{' + slot + '}', encodeURIComponent(v));
  }
  const url = new URL(path, origin);
  if (a.query !== undefined) {
    if (!a.query || typeof a.query !== 'object' || Array.isArray(a.query) || Object.keys(a.query).length > 30) throw new Error('invalid_query');
    for (const [k, v] of Object.entries(a.query)) {
      if (!['string', 'number', 'boolean'].includes(typeof v) || String(v).length > 4096) throw new Error('invalid_query');
      url.searchParams.set(k, String(v));
    }
  }
  if (a.payload !== undefined && (!a.payload || typeof a.payload !== 'object' || Array.isArray(a.payload))) throw new Error('invalid_payload');
  let payload = a.payload || {};
  const fixedMode = route.name === 'start_session' ? 'interactive' : ['start_agent', 'plan_agent'].includes(route.name) ? 'headless' : null;
  if (fixedMode) {
    if (payload.mode !== undefined && payload.mode !== fixedMode) throw new Error('invalid_launch_mode');
    payload = { ...payload, mode: fixedMode };
  }
  return new Request(url, { method: route.method, headers: { Authorization: authorization, 'Content-Type': 'application/json' },
    ...(route.method !== 'GET' ? { body: JSON.stringify(payload) } : {}) });
}

/** Convenience for intake updates and promotes; all reads/writes use ordinary API auth/CAS. */
export async function dispatchToolRequest(request: Request, name: string, dispatch: (r: Request) => Promise<Response>): Promise<Response> {
  if (name !== 'intake_update' && name !== 'intake_promote') return dispatch(request);
  const payload = await request.json() as Record<string, any>;
  if (payload.key === undefined) payload.key = (name === 'intake_promote' ? 'promote-' : 'update-') + crypto.randomUUID();
  const automatic = payload.expected_version === undefined;
  for (let attempt = 0; attempt < 3; attempt++) {
    if (automatic) {
      // Promote posts to .../tasks/{id}/promote, which is not a readable
      // route: fetch the version from the task itself before each attempt.
      const readUrl = name === 'intake_promote' && request.url.endsWith('/promote')
        ? request.url.slice(0, -'/promote'.length) : request.url;
      const current = await dispatch(new Request(readUrl, { headers: request.headers }));
      if (!current.ok) return current;
      const data = await current.json() as any;
      payload.expected_version = data.task.control.version;
    }
    let response: Response;
    try {
      response = await dispatch(new Request(request.url, {
        method: 'POST', headers: request.headers, body: JSON.stringify(payload),
      }));
    } catch {
      return Response.json({ error: 'intake_update_outcome_unknown',
        key: payload.key, expected_version: payload.expected_version }, { status: 502 });
    }
    if (!automatic || response.status !== 409 || attempt === 2) return response;
    const data = await response.clone().json() as any;
    if (data.error !== 'version_conflict') return response;
  }
  throw new Error('unreachable');
}
