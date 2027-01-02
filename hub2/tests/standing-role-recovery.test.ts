// Standing-role grace window & recovery counter invariant (intake 64b907cc):
// 1. Standing-role intakes (managed by ops-watchdog via ops/lib/session-ctl.sh)
//    do not raise recovery_exhausted when a session ends at the native deadline
//    or exits and ops-watchdog starts a replacement; they alert only if no live
//    session exists after the 5-minute grace window.
// 2. Recovery counter never exceeds max (no "4 of 2" when deadline continuations
//    precede a native_exit_1).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, rmSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { NodeSqlStorage, NodeDurableStorage } from '../node/sqlite-storage.ts';
import { ProjectDO } from '../src/project-do';
import { ControlDO } from '../src/control-do';
import {
  DEADLINE_REASON, STANDING_ROLE_GRACE_MS, isStandingRoleLaunch,
} from '../src/task-completion';

const admin = { id: 'human:ops-owner', kind: 'operator', scopes: ['operator:admin'] };
const candidates = [
  { id: 'go-muse', engine: 'go', model: 'opencode-go/muse-ember-1.1', account_id: 'go-private', weight: 1, capabilities: [], enabled: true },
  { id: 'sol-route', engine: 'codex', model: 'gpt-6.1-sol', effort: 'medium', account_id: 'codex-private', weight: 1, capabilities: [], enabled: true },
  { id: 'terra-route', engine: 'codex', model: 'gpt-6.1-terra', effort: 'medium', account_id: 'codex-private', weight: 1, capabilities: [], enabled: true },
  { id: 'luna-route', engine: 'codex', model: 'gpt-6.1-luna', effort: 'medium', account_id: 'codex-private', weight: 1, capabilities: [], enabled: true },
  { id: 'sonnet-route', engine: 'claude', model: 'sonnet', effort: 'medium', account_id: 'claude-private', weight: 1, capabilities: [], enabled: true },
];
const AC = ['Standing role stays available'];

function fixture() {
  const parent = resolve('.local/tmp'); mkdirSync(parent, { recursive: true });
  const directory = mkdtempSync(join(parent, 'standing-role-')), file = join(directory, 'project.sqlite');
  const controlSql = new NodeSqlStorage(join(directory, 'control.sqlite'));
  let control: ControlDO, sql: NodeSqlStorage, project: ProjectDO;
  const reservations: any[] = [], mail: any[] = [];
  const namespace = (handle: (id: string, request: Request) => Promise<Response>) => ({
    idFromName: (id: string) => id,
    get: (id: string) => ({ fetch: (input: string | Request, init?: RequestInit) => handle(id, input instanceof Request ? input : new Request(input, init)) }),
  });
  const env: any = {
    CONTROL: namespace(async (_id, r) => {
      const path = new URL(r.url).pathname;
      if (path === '/_internal/picker/draw') return control.fetch(r);
      if (path === '/_routing-policy') return Response.json({ version: 1, candidates });
      return Response.json({ registered: true, accepted: true });
    }),
    MACHINES: namespace(async (id, r) => {
      const path = new URL(r.url).pathname;
      if (path === '/_internal/routing') return Response.json({ machine_id: id, os: 'linux', connected: true, engines: ['go', 'codex', 'claude'], capabilities: ['headless', 'interactive'], unhealthy_engines: [] });
      const body = await r.json() as any;
      if (path === '/_internal/reserve') { reservations.push(body); return Response.json({ state: 'staged', epoch: body.attempt + 1 }); }
      return Response.json({ state: 'offered' });
    }),
    ACCOUNTS: namespace(async () => Response.json({ account: { enabled: true, min_remaining: 0 }, credential_usable: true, credential_status: 'ready', quota: { remaining: 80, captured_at: Date.now(), valid_until: Date.now() + 900000 }, fresh: true, hosts: ['h1'] })),
    MAILBOXES: namespace(async (_id, r) => {
      const body = await r.json() as any;
      mail.push(body);
      return Response.json({ message: { id: 'message-' + mail.length } }, { status: 201 });
    }),
  };
  control = new ControlDO({ storage: new NodeDurableStorage(controlSql), blockConcurrencyWhile: (cb: any) => Promise.resolve().then(cb) } as any, env);
  sql = new NodeSqlStorage(file);
  project = new ProjectDO({ id: { toString: () => 'PROJECTS/org/ops' }, storage: new NodeDurableStorage(sql), blockConcurrencyWhile: (cb: any) => Promise.resolve().then(cb) } as any, env);
  const call = (path: string, method = 'GET', body?: unknown, actor: object = admin) =>
    project.fetch(new Request('https://project.test' + path, { method, headers: { 'Content-Type': 'application/json', 'x-hub2-actor': JSON.stringify(actor) }, ...(body === undefined ? {} : { body: JSON.stringify(body) }) }));
  const db = () => (project as any).db;
  return { call, reservations, mail, db, project, close() { sql.close(); controlSql.close(); rmSync(directory, { recursive: true }); } };
}
type F = ReturnType<typeof fixture>;
const json = async (r: Response) => await r.json() as any;
const intakeRow = (f: F, id: string) => f.db().one('SELECT * FROM intakes WHERE id=?', id);
const activeSaga = (f: F, id: string) => f.db().one('SELECT * FROM dispatch_sagas WHERE session_id=?', intakeRow(f, id)?.session_id);
const events = (f: F, id: string) => (f.db().all('SELECT * FROM intake_events WHERE task_id=? ORDER BY seq', id) as any[]).map(e => ({ ...e, body: JSON.parse(e.body_json) }));

async function createIntake(f: F, key: string, title = 'oncall-engineer standing role') {
  const r = await f.call('/api/intakes?project=org/ops', 'POST', { key, title, text: 'Standing role task.', acceptance_criteria: AC });
  assert.equal(r.status, 201);
  return (await json(r)).intake.id as string;
}

async function runSaga(f: F, id: string) {
  const saga = activeSaga(f, id);
  const native = crypto.randomUUID();
  f.db().run("UPDATE dispatch_sagas SET state='admitted' WHERE operation_id=?", saga.operation_id);
  const binding = {
    operation_id: saga.operation_id, attempt_operation_id: saga.attempt_operation_id,
    session_id: saga.session_id, machine_id: saga.machine_id, epoch: saga.epoch, native_id: native,
  };
  const res = await f.call('/_internal/started', 'POST', binding);
  assert.equal(res.status, 201);
  return { saga, binding };
}

async function finishSaga(f: F, binding: any, exitCode: number, evidence: Record<string, unknown> = {}) {
  const res = await f.call('/_internal/finish', 'POST', {
    ...binding, exit_code: exitCode, native_exit_confirmed: true,
    evidence: { result: 'exit', ...evidence },
  });
  assert.equal(res.status, 200);
}

test('isStandingRoleLaunch recognizes ops-watchdog interactive starts only', () => {
  assert.equal(isStandingRoleLaunch({ interactive: true, key: 'ops-oncall-0123456789abcdef0123456789abcdef' }), true);
  assert.equal(isStandingRoleLaunch({ interactive: true, key: 'ops-orchestrator-0123456789abcdef0123456789abcdef' }), true);
  assert.equal(isStandingRoleLaunch({ interactive: true, key: 'custom-1', reason: 'ops-watchdog oncall pinned route go-muse' }), true);
  assert.equal(isStandingRoleLaunch({ standing_role: true }), true);
  assert.equal(isStandingRoleLaunch({ interactive: false, key: 'ops-oncall-0123456789abcdef0123456789abcdef' }), false);
  assert.equal(isStandingRoleLaunch({ interactive: true, key: 'ordinary-session-1' }), false);
});

test('standing-role deadline rotation and exit raise no recovery_exhausted when watchdog replaces within grace window', async () => {
  const f = fixture();
  try {
    const id = await createIntake(f, 'standing-rot-1');
    const s1 = await f.call('/api/intakes/' + id + '/start', 'POST', {
      key: 'ops-oncall-11111111111111111111111111111111',
      workspace: '/home/alexey/git/agent-hub-wt-oncall-run/ops/oncall',
      prompt: 'Run the oncall check now.',
      interactive: true,
      engine: 'go',
      model: 'opencode-go/muse-ember-1.1',
      reason: 'ops-watchdog oncall pinned route go-muse',
      timeout_seconds: 7200,
    });
    assert.equal(s1.status, 201);
    const { saga: saga1, binding: b1 } = await runSaga(f, id);
    const launch1 = JSON.parse(saga1.launch_spec_json);
    const route1 = JSON.parse(saga1.routing_json);
    assert.equal(launch1.standing_role, true);
    assert.equal(route1.completion_contract, undefined);

    // Session hits 2h native deadline
    await finishSaga(f, b1, 129, { native_deadline: { exceeded: true } });
    const afterEnd = intakeRow(f, id);
    assert.equal(afterEnd.status, 'failed');
    const ev1 = JSON.parse(afterEnd.final_evidence_json);
    assert.equal(ev1.completion, undefined);
    assert.equal(ev1.auto_retry, undefined);
    assert.equal(ev1.standing_role_down.state, 'grace');
    assert.equal(ev1.standing_role_down.reason, DEADLINE_REASON);
    assert.equal(ev1.standing_role_down.alert_at - ev1.standing_role_down.ended_at, STANDING_ROLE_GRACE_MS);
    assert.equal(events(f, id).filter(e => e.kind === 'developer_alert_raised').length, 0);

    // A stale gate must still be reported, but changing failed to
    // needs_attention here would reject the watchdog's next POST with 409.
    const project = f.project as any;
    const gate = project.intakeMergeGate;
    const records = project.mergeEvidenceRecords;
    project.intakeMergeGate = () => ({ required: true, ok: false, problems: ['checks failed'] });
    project.mergeEvidenceRecords = () => [{ checked_at: new Date(0).toISOString() }];
    try {
      await project.runUnmergedWorkSweep(Date.now());
    } finally {
      project.intakeMergeGate = gate;
      project.mergeEvidenceRecords = records;
    }
    assert.equal(events(f, id).filter(e => e.kind === 'unmerged_sweep_flag').length, 1);
    assert.equal(intakeRow(f, id).status, 'failed');
    assert.equal(JSON.parse(intakeRow(f, id).final_evidence_json).standing_role_down.state, 'grace');

    // Watchdog starts replacement within grace window
    const s2 = await f.call('/api/intakes/' + id + '/start', 'POST', {
      key: 'ops-oncall-22222222222222222222222222222222',
      workspace: '/home/alexey/git/agent-hub-wt-oncall-run/ops/oncall',
      prompt: 'Run the oncall check now.',
      interactive: true,
      engine: 'go',
      model: 'opencode-go/muse-ember-1.1',
      reason: 'ops-watchdog oncall pinned route go-muse',
      timeout_seconds: 7200,
    });
    assert.equal(s2.status, 201);
    const { binding: b2 } = await runSaga(f, id);
    assert.equal(intakeRow(f, id).status, 'running');
    assert.equal(intakeRow(f, id).final_evidence_json, null);

    // Alarm runs after replacement: still zero developer alerts
    await f.project.alarm();
    assert.equal(events(f, id).filter(e => e.kind === 'developer_alert_raised').length, 0);

    // Replacement exits 0 or 1; watchdog replaces again -> still zero alerts
    await finishSaga(f, b2, 0);
    assert.equal(intakeRow(f, id).status, 'failed');
    assert.equal(events(f, id).filter(e => e.kind === 'developer_alert_raised').length, 0);
  } finally {
    f.close();
  }
});

test('standing-role real-down alerts once after the 5-minute grace window and clears owner on recovery', async () => {
  const f = fixture();
  try {
    const id = await createIntake(f, 'standing-down-1');
    const s1 = await f.call('/api/intakes/' + id + '/start', 'POST', {
      key: 'ops-oncall-33333333333333333333333333333333',
      workspace: '/home/alexey/git/agent-hub-wt-oncall-run/ops/oncall',
      prompt: 'Run the oncall check now.',
      interactive: true,
      engine: 'go',
      model: 'opencode-go/muse-ember-1.1',
      reason: 'ops-watchdog oncall pinned route go-muse',
      timeout_seconds: 7200,
    });
    assert.equal(s1.status, 201);
    const { binding: b1 } = await runSaga(f, id);
    await finishSaga(f, b1, 1);

    // Alarm before grace window expires -> no alert yet
    await f.project.alarm();
    assert.equal(events(f, id).filter(e => e.kind === 'developer_alert_raised').length, 0);

    // Simulate grace window expiry (5+ minutes without replacement)
    const past = Date.now() - 1000;
    f.db().run(
      "UPDATE intakes SET final_evidence_json = json_set(final_evidence_json, '$.standing_role_down.alert_at', ?, '$.standing_role_down.ended_at', ?) WHERE id = ?",
      past, past - STANDING_ROLE_GRACE_MS, id,
    );
    await f.project.alarm();

    const alerts = events(f, id).filter(e => e.kind === 'developer_alert_raised');
    assert.equal(alerts.length, 1);
    assert.equal(alerts[0].body.kind, 'standing_role_down');
    assert.equal(alerts[0].body.reason, 'native_exit_1');
    assert.equal(alerts[0].body.depth, 0);
    assert.ok(alerts[0].body.depth <= alerts[0].body.max_continuations);

    // The standing-role owner handles recovery. An overdue ordinary retry
    // must not keep rearming the project alarm after the grace alert.
    f.db().run("UPDATE dispatch_sagas SET updated_at=? WHERE intake_id=?", Date.now() - 120_000, id);
    for (let pass = 0; pass < 2; pass++) {
      await f.project.alarm();
      const scheduled = f.db().one('SELECT due FROM hub2_alarm WHERE singleton=1');
      assert.ok(scheduled?.due == null || scheduled.due > Date.now(), 'stale retry deadline rearmed');
    }
    // Re-running alarm does not duplicate the alert
    await f.project.alarm();
    assert.equal(events(f, id).filter(e => e.kind === 'developer_alert_raised').length, 1);

    // Watchdog eventually recovers: new start clears developer owner
    const s2 = await f.call('/api/intakes/' + id + '/start', 'POST', {
      key: 'ops-oncall-44444444444444444444444444444444',
      workspace: '/home/alexey/git/agent-hub-wt-oncall-run/ops/oncall',
      prompt: 'Run the oncall check now.',
      interactive: true,
      engine: 'go',
      model: 'opencode-go/muse-ember-1.1',
      reason: 'ops-watchdog oncall pinned route go-muse',
      timeout_seconds: 7200,
    });
    assert.equal(s2.status, 201);
    const ctxRes = await f.call('/api/intakes/' + id + '/context');
    const ctx = await json(ctxRes);
    assert.equal(ctx.task.owner, null);
  } finally {
    f.close();
  }
});

test('recovery counter never exceeds max_continuations (no 4 of 2 when deadline continuations precede native_exit_1)', async () => {
  const f = fixture();
  try {
    const id = await createIntake(f, 'counter-max-1', 'Ordinary intake with deadline then exit 1');
    const s0 = await f.call('/api/intakes/' + id + '/start', 'POST', {
      key: 'ordinary-start-1',
      workspace: '/srv/work/feature',
      prompt: 'Work on feature.',
      timeout_seconds: 7200,
    });
    assert.equal(s0.status, 201);

    // 4 consecutive deadline exits -> Hub schedules 4 continuations (depth reaches 4)
    for (let i = 0; i < 4; i++) {
      const { binding } = await runSaga(f, id);
      await finishSaga(f, binding, 129, { native_deadline: { exceeded: true } });
      await f.project.alarm();
    }
    // 5th session (continuation depth 4) writes a note then exits with native_exit_1 (whose own limit is 2)
    const { binding: bFinal } = await runSaga(f, id);
    await f.call('/api/intakes/' + id + '/events', 'POST', { key: 'note-final', note: 'progress note before exit 1' },
      { id: 'session:' + bFinal.session_id, kind: 'agent', resource_id: id, scopes: ['intake:append'] });
    await finishSaga(f, bFinal, 1);

    const alerts = events(f, id).filter(e => e.kind === 'developer_alert_raised' && e.body.kind === 'recovery_exhausted');
    assert.equal(alerts.length, 1);
    assert.equal(alerts[0].body.depth, 4);
    assert.equal(alerts[0].body.max_continuations, 4);
    assert.ok(alerts[0].body.depth <= alerts[0].body.max_continuations);

    const ctx = await json(await f.call('/api/intakes/' + id + '/context'));
    assert.match(ctx.task.current_state, /4 of 4 recovery sessions used/);
    assert.doesNotMatch(ctx.task.current_state, /4 of 2/);
  } finally {
    f.close();
  }
});
