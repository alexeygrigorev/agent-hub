// Urgent deadline recovery: 62f78b5d class (session 19f9e10b died at the 2 h
// native deadline with exit 124 and no output, launch_expired_unconfirmed, and
// both recoveries burned on the same dead route). Covers AC5: exit 124 with and
// without output, launch_expired_unconfirmed, recovery exhaustion on urgent.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, rmSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { NodeSqlStorage, NodeDurableStorage } from '../node/sqlite-storage.ts';
import { ProjectDO } from '../src/project-do';
import { ControlDO } from '../src/control-do';
import { MachineDO } from '../src/machine-do';
import {
  DEADLINE_REASON, LAUNCH_EXPIRED_UNCONFIRMED_REASON, NATIVE_EXIT_124_REASON,
  SILENT_NO_PROGRESS_MS, continuationLimit, urgentContinuationLimit, isUrgentPriority,
  shouldSwitchRoute, shouldEarlyRecover, parseIntakePriority,
} from '../src/task-completion';

const admin = { id: 'human:urgent-owner', kind: 'operator', scopes: ['operator:admin'] };
const candidates = [
  { id: 'sol-route', engine: 'codex', model: 'gpt-6.1-sol', effort: 'medium', account_id: 'codex-private', weight: 1, capabilities: [], enabled: true },
  { id: 'terra-route', engine: 'codex', model: 'gpt-6.1-terra', effort: 'medium', account_id: 'codex-private', weight: 1, capabilities: [], enabled: true },
  { id: 'luna-route', engine: 'codex', model: 'gpt-6.1-luna', effort: 'medium', account_id: 'codex-private', weight: 1, capabilities: [], enabled: true },
  { id: 'sonnet-route', engine: 'claude', model: 'sonnet', effort: 'medium', account_id: 'claude-private', weight: 1, capabilities: [], enabled: true },
  { id: 'extra-a-route', engine: 'codex', model: 'gpt-6.1-extra-a', effort: 'medium', account_id: 'codex-private', weight: 1, capabilities: [], enabled: true },
  { id: 'extra-b-route', engine: 'codex', model: 'gpt-6.1-extra-b', effort: 'medium', account_id: 'codex-private', weight: 1, capabilities: [], enabled: true },
];
const AC = ['Feature works for the requester', 'PR merged with green CI (t1a)'];

function fixture(routes = candidates) {
  const parent = resolve('.local/tmp'); mkdirSync(parent, { recursive: true });
  const directory = mkdtempSync(join(parent, 'urgent-deadline-')), file = join(directory, 'project.sqlite');
  const controlSql = new NodeSqlStorage(join(directory, 'control.sqlite'));
  let control: ControlDO, sql: NodeSqlStorage, project: ProjectDO;
  const reservations: any[] = [], mail: any[] = [], progressStops: any[] = [];
  const machine = { progressReply: { stopped: true, outcome: 'stop_requested', last_activity_at: Date.now() - 40 * 60_000 } as any };
  const namespace = (handle: (id: string, request: Request) => Promise<Response>) => ({idFromName: (id: string) => id,
    get: (id: string) => ({fetch: (input: string | Request, init?: RequestInit) => handle(id, input instanceof Request ? input : new Request(input, init))})});
  const env: any = {
    CONTROL: namespace(async (_id, r) => {
      const path = new URL(r.url).pathname;
      if (path === '/_internal/picker/draw') return control.fetch(r);
      if (path === '/_routing-policy') return Response.json({ version: 1, candidates: routes });
      return Response.json({ registered: true, accepted: true });
    }),
    MACHINES: namespace(async (id, r) => {
      const path = new URL(r.url).pathname;
      if (path === '/_internal/routing') return Response.json({ machine_id: id, os: 'linux', connected: true, engines: ['codex', 'claude', 'go'], capabilities: ['headless', 'interactive'], unhealthy_engines: [] });
      const body = await r.json() as any;
      if (path === '/_internal/progress-stop') { progressStops.push(body); return Response.json(machine.progressReply); }
      if (path === '/_internal/reserve') { reservations.push(body); return Response.json({ state: 'staged', epoch: body.attempt + 1 }); }
      return Response.json({ state: 'offered' });
    }),
    ACCOUNTS: namespace(async () => Response.json({ account: { enabled: true, min_remaining: 0 }, credential_usable: true, credential_status: 'ready', quota: { remaining: 80, captured_at: Date.now(), valid_until: Date.now() + 900000 }, fresh: true, hosts: ['h1'] })),
    MAILBOXES: namespace(async (_id, r) => {
      const body = await r.json() as any, actor = JSON.parse(r.headers.get('x-hub2-actor')!);
      mail.push({ ...body, sender: r.headers.get('x-hub2-mailbox'), actor: actor.id });
      return Response.json({ message: { id: 'message-' + mail.length } }, { status: 201 });
    }),
  };
  control = new ControlDO({ storage: new NodeDurableStorage(controlSql), blockConcurrencyWhile: (callback: any) => Promise.resolve().then(callback) } as any, env);
  const open = () => {
    sql = new NodeSqlStorage(file);
    project = new ProjectDO({ id: { toString: () => 'PROJECTS/org/urgent' }, storage: new NodeDurableStorage(sql), blockConcurrencyWhile: (callback: any) => Promise.resolve().then(callback) } as any, env);
  };
  open();
  const call = (path: string, method = 'GET', body?: unknown, actor: object = admin, headers: Record<string, string> = {}) =>
    project.fetch(new Request('https://project.test' + path, { method, headers: { 'Content-Type': 'application/json', 'x-hub2-actor': JSON.stringify(actor), ...headers }, ...(body === undefined ? {} : { body: JSON.stringify(body) }) }));
  const db = () => (project as any).db;
  return { call, reservations, mail, progressStops, machine, db, get project() { return project; }, reopen() { sql.close(); open(); }, close() { sql.close(); controlSql.close(); rmSync(directory, { recursive: true }); } };
}
type F = ReturnType<typeof fixture>;
const json = async (r: Response) => await r.json() as any;

async function createIntake(f: F, key: string) {
  const r = await f.call('/api/intakes?project=org/urgent', 'POST', { key, title: 'Urgent fix', text: 'Urgent fix text.', acceptance_criteria: AC });
  assert.equal(r.status, 201);
  return (await json(r)).intake.id as string;
}
const intakeRow = (f: F, id: string) => f.db().one('SELECT * FROM intakes WHERE id=?', id);
const sagas = (f: F, id: string) => f.db().all('SELECT * FROM dispatch_sagas WHERE intake_id=? ORDER BY created_at,operation_id', id) as any[];
const activeSaga = (f: F, id: string) => f.db().one('SELECT * FROM dispatch_sagas WHERE session_id=?', intakeRow(f, id)?.session_id);
const events = (f: F, id: string) => (f.db().all('SELECT * FROM intake_events WHERE task_id=? ORDER BY seq', id) as any[]).map(e => ({ ...e, body: JSON.parse(e.body_json) }));
const completion = (f: F, id: string) => JSON.parse(intakeRow(f, id).final_evidence_json ?? '{}').completion;
const sessionActor = (id: string, sessionId: string) => ({ id: 'session:' + sessionId, kind: 'agent', resource_id: id, scopes: ['intake:append'] });
const workerAppend = (f: F, id: string, body: object, sessionId = intakeRow(f, id).session_id) => f.call('/api/intakes/' + id + '/events', 'POST', body, sessionActor(id, sessionId));
const start = (f: F, id: string, key: string, extra: object = {}) =>
  f.call('/api/intakes/' + id + '/start', 'POST', { key, workspace: '/srv/work/feature', prompt: 'Urgent fix prompt.', timeout_seconds: 7200, ...extra });
async function run(f: F, id: string) {
  const saga = activeSaga(f, id) ?? sagas(f, id).at(-1);
  const native = crypto.randomUUID();
  f.db().run("UPDATE dispatch_sagas SET state='admitted' WHERE operation_id=?", saga.operation_id);
  const binding = { operation_id: saga.operation_id, attempt_operation_id: saga.attempt_operation_id, session_id: saga.session_id, machine_id: saga.machine_id, epoch: saga.epoch, native_id: native };
  const started = await f.call('/_internal/started', 'POST', binding);
  assert.equal(started.status, 201);
  return binding;
}
async function finish(f: F, binding: any, exit: number, deadline = false, stopRequested = false, watchdogStop = false) {
  const r = await f.call('/_internal/finish', 'POST', { ...binding, exit_code: exit, native_exit_confirmed: true, ...(stopRequested ? { stop_requested: true } : {}), ...(watchdogStop ? { watchdog_stop: true } : {}), evidence: { result: 'exit', native_deadline: { exceeded: deadline } } });
  assert.equal(r.status, 200);
}
async function setPriority(f: F, id: string, priority: number) {
  const before = await json(await f.call('/api/intakes/' + id));
  const r = await f.call('/api/intakes/' + id, 'PATCH', { key: 'prio-' + priority, expected_updated_at: before.task.control.version, priority });
  assert.equal(r.status, 200);
}

test('urgent continuation budget exceeds the ordinary deadline budget', () => {
  assert.equal(continuationLimit(DEADLINE_REASON), 4);
  assert.equal(continuationLimit('native_exit_1'), 2);
  assert.equal(isUrgentPriority(0), true);
  assert.equal(isUrgentPriority(1), true);
  assert.equal(isUrgentPriority(2), false);
  assert.equal(urgentContinuationLimit(DEADLINE_REASON, 0), 6);
  assert.equal(urgentContinuationLimit('native_exit_1', 1), 4);
  assert.equal(urgentContinuationLimit(DEADLINE_REASON, 2), 4);
});

test('deadline, exit-124, launch-expired and silent ends must switch route', () => {
  assert.equal(shouldSwitchRoute(DEADLINE_REASON, false), true);
  assert.equal(shouldSwitchRoute(NATIVE_EXIT_124_REASON, true), true);
  assert.equal(shouldSwitchRoute(NATIVE_EXIT_124_REASON, false), true);
  assert.equal(shouldSwitchRoute(LAUNCH_EXPIRED_UNCONFIRMED_REASON, false), true);
  assert.equal(shouldSwitchRoute('native_exit_1', true), false);
  assert.equal(shouldSwitchRoute('native_exit_1', false), false);
  assert.equal(shouldSwitchRoute('exit_without_completion_claim', true), true);
  assert.equal(shouldEarlyRecover(0, SILENT_NO_PROGRESS_MS), true);
  assert.equal(shouldEarlyRecover(0, SILENT_NO_PROGRESS_MS - 1), false);
  assert.equal(shouldEarlyRecover(1, SILENT_NO_PROGRESS_MS * 4), false);
});

test('exit 124 without output switches engine/host and alerts session_ended_no_output', async () => {
  const f = fixture();
  try {
    const id = await createIntake(f, 'urgent-124-silent');
    await setPriority(f, id, 0);
    assert.equal((await start(f, id, 'first')).status, 201);
    const first = await run(f, id);
    await finish(f, first, 124, false);
    // Simulate Hub typing the 124 as a hard timeout kill with no appends.
    assert.equal(completion(f, id).reason, 'native_exit_124');
    await f.project.alarm();
    const alerts = events(f, id).filter(e => e.kind === 'developer_alert_raised' && e.body.kind === 'session_ended_no_output');
    assert.equal(alerts.length, 1);
    assert.equal(alerts[0].body.recipient, 'dev@dtcdev.click');
    const firstPolicy = JSON.parse(sagas(f, id)[0].routing_json).policy_id as string;
    const secondRoute = JSON.parse(sagas(f, id).at(-1).routing_json);
    const excluded: string[] = secondRoute.exclude_policy_ids ?? [];
    assert.ok(excluded.includes(firstPolicy), 'dead route policy is excluded from the recovery');
    const secondLaunch = JSON.parse(sagas(f, id).at(-1).launch_spec_json);
    assert.equal(secondLaunch.timeout_seconds, 7200);
  } finally { f.close(); }
});

test('exit 124 with output still switches route (dead route, not pinned)', async () => {
  const f = fixture();
  try {
    const id = await createIntake(f, 'urgent-124-noisy');
    await setPriority(f, id, 1);
    assert.equal((await start(f, id, 'first')).status, 201);
    const first = await run(f, id);
    await workerAppend(f, id, { key: 'progress', note: 'did real work before the kill' });
    await finish(f, first, 124, false);
    await f.project.alarm();
    const firstPolicy = JSON.parse(sagas(f, id)[0].routing_json).policy_id as string;
    const secondRoute = JSON.parse(sagas(f, id).at(-1).routing_json);
    const excluded: string[] = secondRoute.exclude_policy_ids ?? [];
    assert.ok(excluded.includes(firstPolicy), 'dead route policy is excluded from the recovery');
    assert.equal(JSON.parse(sagas(f, id).at(-1).launch_spec_json).timeout_seconds, 7200);
  } finally { f.close(); }
});

test('launch_expired_unconfirmed alerts dev@ but keeps the working session alive for a late verified exit', async () => {
  const f = fixture();
  try {
    const id = await createIntake(f, 'urgent-expired');
    await setPriority(f, id, 0);
    assert.equal((await start(f, id, 'first')).status, 201);
    const saga = sagas(f, id)[0];
    const receipt = await f.call('/_internal/finish-dead-letter', 'POST', {
      operation_id: saga.operation_id, attempt_operation_id: saga.attempt_operation_id,
      session_id: saga.session_id, intake_id: id, machine_id: saga.machine_id, epoch: saga.epoch ?? 0,
      kind: 'launch_expired_unconfirmed', reason: 'deadline_expired_native_absent', status: 0, recipient: 'dev@dtcdev.click',
    });
    assert.equal(receipt.status, 200);
    // Launch confirmation must not kill a working session: the attempt stays
    // alive for a late verified exit; the alert is loud but non-terminal.
    await f.project.alarm();
    assert.equal(sagas(f, id).length, 1);
    assert.ok(events(f, id).some(e => e.kind === 'developer_alert_raised' && e.body.recipient === 'dev@dtcdev.click'));
    assert.ok(!events(f, id).some(e => e.kind === 'task_continuation_started'));
  } finally { f.close(); }
});

test('recovery exhaustion on an urgent intake alerts dev@ immediately', async () => {
  const f = fixture();
  try {
    const id = await createIntake(f, 'urgent-exhaust');
    await setPriority(f, id, 0);
    assert.equal((await start(f, id, 'first')).status, 201);
    // Urgent bound is higher than ordinary (4 vs 2 for native_exit_1); exhaust
    // it with real finishes carrying progress so the picker keeps viable routes.
    for (let n = 0; n < 8; n++) {
      const cur = intakeRow(f, id);
      const comp = JSON.parse(cur.final_evidence_json ?? '{}').completion;
      if (cur.status === 'failed' && !comp?.continuation) break;
      const binding = await run(f, id);
      await workerAppend(f, id, { key: 'progress-' + n, note: 'progress ' + n });
      await finish(f, binding, 1, false);
      if (completion(f, id)?.continuation === undefined) break;
      await f.project.alarm();
    }
    const alerts = events(f, id).filter(e => e.kind === 'developer_alert_raised' && e.body.kind === 'recovery_exhausted');
    assert.ok(alerts.length >= 1, 'exhaustion raises a loud dev@ alert');
    assert.equal(alerts[0].body.recipient, 'dev@dtcdev.click');
    const view = await json(await f.call('/api/intakes/' + id));
    assert.equal(view.task.owner, 'dev@dtcdev.click');
  } finally { f.close(); }
});

// Progress watchdog (intake 85929613, AC2/AC4/AC5): a running session silent for
// SILENT_NO_PROGRESS_MS is recovered early on a switched route in the same
// checkout; a session that makes progress is never stopped.
const age = (f: F, id: string, ms: number, where = "event_key LIKE 'started:%'") =>
  f.db().run(`UPDATE intake_events SET at=at-? WHERE task_id=? AND ${where}`, ms, id);
const watchdogMarkers = (f: F, id: string) => events(f, id).filter(e => e.kind === 'session_no_progress_stop');

test('watchdog recovers a silent running urgent session early with a switched route in the same checkout', async () => {
  const f = fixture();
  try {
    const id = await createIntake(f, 'watchdog-silent');
    await setPriority(f, id, 0);
    assert.equal((await start(f, id, 'first')).status, 201);
    const first = await run(f, id);
    // Before the silent window nothing is checked.
    await f.project.alarm();
    assert.equal(f.progressStops.length, 0);
    // The session pushed a commit and noted it, then went silent for 31 min.
    assert.equal((await workerAppend(f, id, { key: 'pushed', note: 'pushed commit abc1234 to branch fix/urgent' })).status, 201);
    age(f, id, 31 * 60_000);
    age(f, id, 31 * 60_000, "kind='worker_append'");
    await f.project.alarm();
    assert.equal(f.progressStops.length, 1);
    assert.equal(f.progressStops[0].session_id, first.session_id);
    assert.equal(watchdogMarkers(f, id).length, 1);
    // The second alarm does not re-request the stop.
    await f.project.alarm();
    assert.equal(f.progressStops.length, 1);
    // Host executes the Hub stop; the machine's first-stop check forwards
    // watchdog_stop, so the end is Hub's own early recovery.
    await finish(f, first, 143, false, true, true);
    assert.equal(completion(f, id).reason, 'silent_no_progress');
    assert.ok(completion(f, id).continuation, 'watchdog stop is continuable, unlike an operator stop');
    await f.project.alarm();
    const all = sagas(f, id);
    assert.equal(all.length, 2);
    const firstPolicy = JSON.parse(all[0].routing_json).policy_id as string;
    assert.ok((JSON.parse(all[1].routing_json).exclude_policy_ids ?? []).includes(firstPolicy), 'silent route is excluded');
    // AC4: the successor reuses the checkout and carries the pushed work.
    const before = JSON.parse(all[0].launch_spec_json), after = JSON.parse(all[1].launch_spec_json);
    assert.equal(after.workspace, before.workspace);
    assert.match(after.prompt, /abc1234/);
    assert.match(after.prompt, new RegExp(first.session_id));
    assert.equal(after.timeout_seconds, 7200);
  } finally { f.close(); }
});

test('watchdog never stops a session that keeps appending progress', async () => {
  const f = fixture();
  try {
    const id = await createIntake(f, 'watchdog-progress');
    await setPriority(f, id, 0);
    assert.equal((await start(f, id, 'first')).status, 201);
    await run(f, id);
    age(f, id, 90 * 60_000);
    assert.equal((await workerAppend(f, id, { key: 'recent', note: 'still working' })).status, 201);
    await f.project.alarm();
    assert.equal(f.progressStops.length, 0);
    assert.equal(watchdogMarkers(f, id).length, 0);
    assert.equal(sagas(f, id).length, 1);
  } finally { f.close(); }
});

test('watchdog keeps a session the host reports as natively active; a later operator stop stays an operator stop', async () => {
  const f = fixture();
  f.machine.progressReply = { stopped: false, reason: 'recent_activity', last_activity_at: Date.now() };
  try {
    const id = await createIntake(f, 'watchdog-native-active');
    await setPriority(f, id, 0);
    assert.equal((await start(f, id, 'first')).status, 201);
    const first = await run(f, id);
    age(f, id, 45 * 60_000);
    await f.project.alarm();
    assert.equal(f.progressStops.length, 1);
    assert.equal(watchdogMarkers(f, id).length, 0);
    // Recheck is throttled, not every alarm.
    await f.project.alarm();
    assert.equal(f.progressStops.length, 1);
    await finish(f, first, 143, false, true);
    assert.equal(completion(f, id).reason, 'stop_requested');
    assert.equal(completion(f, id).continuation, undefined);
  } finally { f.close(); }
});

test('launch_expired_unconfirmed on a working session: no watchdog stop while it reports progress, deadline-free completion', async () => {
  const f = fixture();
  try {
    const id = await createIntake(f, 'watchdog-expired-working');
    await setPriority(f, id, 0);
    assert.equal((await start(f, id, 'first')).status, 201);
    const saga = sagas(f, id)[0];
    const binding = await run(f, id);
    const receipt = await f.call('/_internal/finish-dead-letter', 'POST', {
      operation_id: saga.operation_id, attempt_operation_id: saga.attempt_operation_id,
      session_id: saga.session_id, intake_id: id, machine_id: saga.machine_id, epoch: saga.epoch ?? 0,
      kind: 'launch_expired_unconfirmed', reason: 'deadline_expired_native_absent', status: 0, recipient: 'dev@dtcdev.click',
    });
    assert.equal(receipt.status, 200);
    // The session keeps working past the old 2 h limit, appending progress.
    age(f, id, 150 * 60_000);
    assert.equal((await workerAppend(f, id, { key: 'late-progress', note: 'still fixing' })).status, 201);
    await f.project.alarm();
    assert.equal(f.progressStops.length, 0);
    assert.equal(sagas(f, id).length, 1);
    assert.equal(intakeRow(f, id).status, 'running');
    // Its late verified exit is still accepted.
    await finish(f, binding, 0);
    assert.equal(intakeRow(f, id).session_id, binding.session_id);
  } finally { f.close(); }
});

test('a watchdog stop whose reply ProjectDO never saw is still typed silent_no_progress from the machine finish', async () => {
  const f = fixture();
  f.machine.progressReply = { error: 'lost' };
  try {
    const id = await createIntake(f, 'watchdog-lost-reply');
    await setPriority(f, id, 0);
    assert.equal((await start(f, id, 'first')).status, 201);
    const first = await run(f, id);
    age(f, id, 31 * 60_000);
    await f.project.alarm();
    assert.equal(watchdogMarkers(f, id).length, 0);
    await finish(f, first, 143, false, true, true);
    assert.equal(completion(f, id).reason, 'silent_no_progress');
    assert.ok(completion(f, id).continuation);
  } finally { f.close(); }
});

test('an intake watchdog marker never turns an operator-first stop into a continuable watchdog stop', async () => {
  const f = fixture();
  try {
    const id = await createIntake(f, 'watchdog-marker-operator');
    await setPriority(f, id, 0);
    assert.equal((await start(f, id, 'first')).status, 201);
    const first = await run(f, id);
    age(f, id, 31 * 60_000);
    await f.project.alarm();
    assert.equal(watchdogMarkers(f, id).length, 1);
    // The machine saw an operator stop first and therefore omits watchdog_stop.
    await finish(f, first, 143, false, true, false);
    assert.equal(completion(f, id).reason, 'stop_requested');
    assert.equal(completion(f, id).continuation, undefined);
  } finally { f.close(); }
});

test('CLI priority names make an intake urgent on create and update (hub intake --priority high)', async () => {
  const f = fixture();
  try {
    assert.equal(parseIntakePriority('urgent'), 0);
    assert.equal(parseIntakePriority('high'), 1);
    assert.equal(parseIntakePriority('normal'), 2);
    assert.equal(parseIntakePriority('low'), 3);
    assert.equal(parseIntakePriority(1), 1);
    assert.equal(parseIntakePriority(4), null);
    assert.equal(parseIntakePriority('HIGH'), null);
    assert.equal(parseIntakePriority('toString'), null);
    const plain = await createIntake(f, 'prio-plain');
    assert.equal(intakeRow(f, plain).priority, 2);
    const created = await f.call('/api/intakes?project=org/urgent', 'POST', { key: 'prio-high', title: 'Urgent fix', text: 'Urgent fix text.', acceptance_criteria: AC, priority: 'high' });
    assert.equal(created.status, 201);
    const high = (await json(created)).intake.id as string;
    assert.equal(intakeRow(f, high).priority, 1);
    assert.equal((await json(await f.call('/api/intakes/' + high))).intake.priority, 1);
    const bad = await f.call('/api/intakes?project=org/urgent', 'POST', { key: 'prio-bad', title: 'Urgent fix', text: 'Urgent fix text.', acceptance_criteria: AC, priority: 'asap' });
    assert.equal(bad.status, 400);
    assert.equal((await json(bad)).error, 'invalid_priority');
    const worker = { id: 'session:prio-worker', kind: 'agent', resource_id: plain, scopes: ['intake:read', 'intake:append', 'intake:create', 'worker_project:org/urgent'] };
    const escalated = await f.call('/api/intakes?project=org/urgent', 'POST', { key: 'prio-worker-high', title: 'Urgent fix', text: 'Urgent fix text.', acceptance_criteria: AC, priority: 'high' }, worker);
    assert.equal(escalated.status, 403);
    const normal = await f.call('/api/intakes?project=org/urgent', 'POST', { key: 'prio-worker-normal', title: 'Urgent fix', text: 'Urgent fix text.', acceptance_criteria: AC, priority: 'normal' }, worker);
    assert.equal(normal.status, 201, await normal.clone().text());
    // review purpose normally gets 1 h; the high-priority intake gets the full 3 h budget (Fable P1 10d768d9).
    const started = await f.call('/api/intakes/' + high + '/start', 'POST', { key: 'prio-start', workspace: '/srv/work/feature', prompt: 'Urgent fix prompt.', purpose: 'review' });
    assert.ok(started.status < 300, String(started.status));
    assert.equal(JSON.parse(sagas(f, high).at(-1).launch_spec_json).timeout_seconds, 10800);
    const before = await json(await f.call('/api/intakes/' + plain));
    const patched = await f.call('/api/intakes/' + plain, 'PATCH', { key: 'prio-urgent-name', expected_updated_at: before.task.control.version, priority: 'urgent' });
    assert.equal(patched.status, 200);
    assert.equal(intakeRow(f, plain).priority, 0);
    const after = await json(await f.call('/api/intakes/' + plain));
    const invalid = await f.call('/api/intakes/' + plain, 'PATCH', { key: 'prio-invalid', expected_updated_at: after.task.control.version, priority: 'asap' });
    assert.equal(invalid.status, 400);
    assert.equal(intakeRow(f, plain).priority, 0);
  } finally { f.close(); }
});
