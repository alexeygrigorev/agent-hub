// Hub P6 (intake 221a396f): operator steps split from worker criteria.
// An intake with an operator step moves claimed -> waiting-operator ->
// verifying -> done; waiting spends no continuation; the developer owner gets
// exactly one alert with the command to run.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, rmSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { NodeSqlStorage, NodeDurableStorage } from '../node/sqlite-storage.ts';
import { ProjectDO } from '../src/project-do';
import { ControlDO } from '../src/control-do';
import { operatorPhase, operatorStepOf, validateOperatorStepInput } from '../src/operator-step';

const admin = { id: 'human:completion-owner', kind: 'operator', scopes: ['operator:admin'] };
const candidates = [
  { id: 'sol-route', engine: 'codex', model: 'gpt-6.1-sol', effort: 'medium', account_id: 'codex-private', weight: 1, capabilities: [], enabled: true },
  { id: 'terra-route', engine: 'codex', model: 'gpt-6.1-terra', effort: 'medium', account_id: 'codex-private', weight: 1, capabilities: [], enabled: true },
];
const AC = ['Feature works for the requester (t1000a)', 'Tests cover the feature (t1000b)'];

function fixture(routes = candidates) {
  const parent = resolve('.local/tmp'); mkdirSync(parent, { recursive: true });
  const directory = mkdtempSync(join(parent, 'operator-step-')), file = join(directory, 'project.sqlite');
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
      if (path === '/_routing-policy') return Response.json({ version: 1, candidates: routes });
      return Response.json({ registered: true, accepted: true });
    }),
    MACHINES: namespace(async (id, r) => {
      const path = new URL(r.url).pathname;
      if (path === '/_internal/routing') return Response.json({ machine_id: id, os: 'linux', connected: true, engines: ['codex'], capabilities: ['headless'] });
      const body = await r.json() as any;
      if (path === '/_internal/reserve') return Response.json({ state: 'staged', epoch: body.attempt + 1 });
      return Response.json({ state: 'offered' });
    }),
    ACCOUNTS: namespace(async () => Response.json({ account: { enabled: true }, credential_usable: true, credential_status: 'ready', quota: { remaining: 80, captured_at: Date.now(), valid_until: Date.now() + 900000 }, fresh: true, hosts: ['h1'] })),
    MAILBOXES: namespace(async (_id, r) => {
      const body = await r.json() as any;
      mail.push(body);
      return Response.json({ message: { id: 'message-' + mail.length } }, { status: 201 });
    }),
  };
  control = new ControlDO({ storage: new NodeDurableStorage(controlSql), blockConcurrencyWhile: (callback: any) => Promise.resolve().then(callback) } as any, env);
  const open = () => {
    sql = new NodeSqlStorage(file);
    project = new ProjectDO({ id: { toString: () => 'PROJECTS/org/operator' }, storage: new NodeDurableStorage(sql), blockConcurrencyWhile: (callback: any) => Promise.resolve().then(callback) } as any, env);
  };
  open();
  const call = (path: string, method = 'GET', body?: unknown, actor: object = admin, headers: Record<string, string> = {}) => project.fetch(new Request('https://project.test' + path, {
    method, headers: { 'Content-Type': 'application/json', 'x-hub2-actor': JSON.stringify(actor), ...headers }, ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  }));
  const db = () => (project as any).db;
  return { call, mail, db, get project() { return project; }, close() { sql.close(); controlSql.close(); rmSync(directory, { recursive: true }); } };
}
type F = ReturnType<typeof fixture>;
const json = async (r: Response) => await r.json() as any;
const intakeRow = (f: F, id: string) => f.db().one('SELECT * FROM intakes WHERE id=?', id);
const sagas = (f: F, id: string) => f.db().all('SELECT * FROM dispatch_sagas WHERE intake_id=? ORDER BY created_at,operation_id', id) as any[];
const events = (f: F, id: string) => (f.db().all('SELECT * FROM intake_events WHERE task_id=? ORDER BY seq', id) as any[]).map(e => ({ ...e, body: JSON.parse(e.body_json) }));
const completion = (f: F, id: string) => JSON.parse(intakeRow(f, id).final_evidence_json ?? '{}').completion;

async function run(f: F, id: string) {
  const saga = sagas(f, id).at(-1);
  const native = crypto.randomUUID();
  f.db().run("UPDATE dispatch_sagas SET state='admitted' WHERE operation_id=?", saga.operation_id);
  const binding = { operation_id: saga.operation_id, attempt_operation_id: saga.attempt_operation_id, session_id: saga.session_id, machine_id: saga.machine_id, epoch: saga.epoch, native_id: native };
  const started = await f.call('/_internal/started', 'POST', binding);
  assert.equal(started.status, 201, JSON.stringify(await started.clone().json()));
  return binding;
}
const start = (f: F, id: string, key: string) => f.call('/api/intakes/' + id + '/start', 'POST', { key, workspace: '/srv/work/feature', prompt: 'Implement the requested feature end to end.', timeout_seconds: 1800 });
async function claim(f: F, id: string, sessionId: string) {
  const r = await f.call('/api/intakes/' + id + '/events', 'POST', {
    key: 'claim-' + sessionId, event: {
      kind: 'task_complete', session_id: sessionId, summary: 'Feature shipped with tests.',
      acceptance: AC.map(() => ({ status: 'met', proof: 'commit abc123, CI run 42 green' })),
    },
  });
  assert.equal(r.status, 201, JSON.stringify(await r.clone().json()));
}
async function finish(f: F, binding: any, exit: number) {
  const r = await f.call('/_internal/finish', 'POST', { ...binding, exit_code: exit, native_exit_confirmed: true, evidence: { result: 'exit' } });
  assert.equal(r.status, 200, JSON.stringify(await r.clone().json()));
}

test('operator_step validation rejects bad kinds and empty commands', () => {
  assert.ok(validateOperatorStepInput({ kind: 'restart', command: 'x', target: 'y' }).error);
  assert.ok(validateOperatorStepInput({ kind: 'deploy', command: '  ', target: 'prod' }).error);
  assert.ok(validateOperatorStepInput({ kind: 'apply', command: 'hub deploy', target: '' }).error);
  const good = validateOperatorStepInput({ kind: 'deploy', command: 'systemctl restart hub', target: 'prod' });
  assert.equal(good.error, undefined);
  assert.deepEqual(good.step, { kind: 'deploy', command: 'systemctl restart hub', target: 'prod', state: 'queued' });
  assert.equal(operatorStepOf(null), null);
  assert.equal(operatorStepOf({}), null);
  assert.deepEqual(operatorStepOf({ operator_step: { kind: 'apply', command: 'hub policy apply', target: 'routing', state: 'queued' } })?.kind, 'apply');
});

test('operator_phase maps claimed -> waiting-operator -> verifying -> done', () => {
  assert.equal(operatorPhase({ status: 'open', hasStep: false, stepDone: false, verificationState: null }), 'none');
  assert.equal(operatorPhase({ status: 'completed-awaiting-review', hasStep: true, stepDone: false, verificationState: 'pending' }), 'waiting-operator');
  assert.equal(operatorPhase({ status: 'completed-awaiting-review', hasStep: true, stepDone: true, verificationState: 'pending' }), 'verifying');
  assert.equal(operatorPhase({ status: 'accepted', hasStep: true, stepDone: true, verificationState: 'passed' }), 'done');
});

test('claimed intake with operator step waits without continuation, alerts once, then verifies after done', async () => {
  const f = fixture();
  try {
    const created = await f.call('/api/intakes?project=org/operator', 'POST', {
      key: 'op-step-intake', title: 'Ship the feature', text: 'Implement the requested feature end to end.',
      acceptance_criteria: AC, code_task: false,
      operator_step: { kind: 'deploy', command: 'systemctl restart hub', target: 'prod' },
    });
    assert.equal(created.status, 201, await created.clone().text());
    const id = (await json(created)).intake.id as string;
    assert.deepEqual((await json(await f.call('/api/intakes/' + id))).intake.operator_step,
      { kind: 'deploy', command: 'systemctl restart hub', target: 'prod', state: 'queued', queued_at: (await json(await f.call('/api/intakes/' + id))).intake.operator_step.queued_at });

    assert.equal((await start(f, id, 'first')).status, 201);
    const first = await run(f, id);
    await claim(f, id, first.session_id);
    await finish(f, first, 0);

    // claimed: worker criteria accepted, verification held for the operator step
    let row = intakeRow(f, id);
    assert.equal(row.status, 'completed-awaiting-review');
    assert.equal(completion(f, id).outcome, 'claimed');
    assert.equal(completion(f, id).verification.state, 'pending');
    assert.equal(completion(f, id).verification.next_action_at, null, 'held verification has no deadline');
    assert.equal(completion(f, id).continuation, undefined, 'no continuation is scheduled while waiting');
    let view = (await json(await f.call('/api/intakes/' + id))).intake;
    assert.equal(view.operator_phase, 'waiting-operator');

    // waiting spends no continuation: alarms queue the alert but start nothing
    const depthBefore = completion(f, id).depth;
    await f.project.alarm();
    await f.project.alarm();
    assert.equal(sagas(f, id).length, 1, 'no verifier session starts while the operator step is pending');
    assert.equal(events(f, id).filter(e => e.kind === 'task_continuation_started').length, 0, 'no continuation spent waiting');
    assert.equal(completion(f, id).depth, depthBefore, 'continuation depth unchanged while waiting');
    const alerts = events(f, id).filter(e => e.kind === 'developer_alert_raised' && e.body.kind === 'operator_step_queued');
    assert.equal(alerts.length, 1, 'exactly one operator-step alert');
    assert.equal(alerts[0].body.command, 'systemctl restart hub');
    assert.equal(alerts[0].body.recipient, 'dev@dtcdev.click');

    // operator marks the step done: verification is released
    const done = await f.call('/api/intakes/' + id + '/operator-step', 'POST', { key: 'step-done', state: 'done' });
    assert.equal(done.status, 200, await done.clone().text());
    view = (await json(await f.call('/api/intakes/' + id))).intake;
    assert.equal(view.operator_step.state, 'done');
    assert.equal(view.operator_phase, 'verifying');
    assert.notEqual(completion(f, id).verification.next_action_at, null, 'verification released after step done');

    // live-verify session starts only now
    await f.project.alarm();
    assert.equal(sagas(f, id).length, 2, 'verifier starts after the operator step is done');
    const verifier = await run(f, id);
    const actor = { id: 'session:' + verifier.session_id, kind: 'agent', resource_id: id, scopes: ['intake:append'] };
    const verdict = await f.call('/api/intakes/' + id + '/events', 'POST', {
      key: 'verdict-' + verifier.session_id, event: {
        kind: 'acceptance_verification', session_id: verifier.session_id, verdict: 'pass',
        summary: 'All criteria verified independently', acceptance: AC.map(() => ({ status: 'met', proof: 'independent review' })),
      },
    }, actor);
    assert.equal(verdict.status, 201, JSON.stringify(await verdict.clone().json()));
    await finish(f, verifier, 0);
    await f.project.alarm();
    await f.project.alarm();
    row = intakeRow(f, id);
    assert.equal(completion(f, id).verification.state, 'passed');

    const accepted = await f.call('/api/intakes/' + id, 'PATCH', { key: 'accept-intake', status: 'accepted', expected_updated_at: row.updated_at });
    assert.equal(accepted.status, 200, await accepted.clone().text());
    view = (await json(await f.call('/api/intakes/' + id))).intake;
    assert.equal(view.status, 'accepted');
    assert.equal(view.operator_phase, 'done');
  } finally { f.close(); }
});

test('non-operator cannot mark the operator step done', async () => {
  const f = fixture();
  try {
    const created = await f.call('/api/intakes?project=org/operator', 'POST', {
      key: 'op-step-auth', title: 'Ship it', text: 'Work.', acceptance_criteria: AC, code_task: false,
      operator_step: { kind: 'apply', command: 'hub policy apply', target: 'routing' },
    });
    assert.equal(created.status, 201);
    const id = (await json(created)).intake.id as string;
    const worker = { id: 'session:worker-1', kind: 'agent', resource_id: id, scopes: ['intake:append'] };
    const refused = await f.call('/api/intakes/' + id + '/operator-step', 'POST', { key: 'x', state: 'done' }, worker);
    assert.equal(refused.status, 403);
  } finally { f.close(); }
});
