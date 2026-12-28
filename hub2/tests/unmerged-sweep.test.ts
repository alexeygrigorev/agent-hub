import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { ControlDO } from '../src/control-do';
import { MachineDO } from '../src/machine-do';
import { ProjectDO } from '../src/project-do';
import { completionContract } from '../src/task-completion';
import {
  completionGitReference, exitGitStateShapeError, findingSummary, prResolutionShapeError,
  readUnmergedSweepMarker, unmergedProblems, unmergedSweepDue,
  EXIT_GIT_STATE_KIND, UNMERGED_SWEEP_INTERVAL_MS, type ExitGitState,
} from '../src/unmerged-sweep';

const SID = '11111111-2222-4333-8444-555555555555';
const PR = 'https://github.com/org/app/pull/12';

const clean: ExitGitState = { kind: EXIT_GIT_STATE_KIND, session_id: SID, pushed: true, unpushed_commits: 0 };

test('exit_git_state shape accepts a clean record and rejects malformed ones', () => {
  assert.equal(exitGitStateShapeError(clean), undefined);
  assert.equal(exitGitStateShapeError({ ...clean, pr_url: PR, pr_state: 'merged', checks_state: 'success' }), undefined);
  assert.ok(exitGitStateShapeError({ ...clean, session_id: 'nope' }));
  assert.ok(exitGitStateShapeError({ ...clean, pr_url: 'https://example.com/x' }));
  assert.ok(exitGitStateShapeError({ ...clean, pushed: 'yes' }));
  assert.ok(exitGitStateShapeError({ ...clean, unpushed_commits: -1 }));
  assert.ok(exitGitStateShapeError({ ...clean, pr_state: 'draft' }));
  assert.ok(exitGitStateShapeError({ kind: 'merge_gate' }));
});

test('pr_resolution shape needs a real reason', () => {
  assert.equal(prResolutionShapeError({ kind: 'pr_resolution', pr_url: PR, resolution: 'closed_superseded', reason: 'landed as commit abcdef on main' }), undefined);
  assert.ok(prResolutionShapeError({ kind: 'pr_resolution', pr_url: PR, resolution: 'closed_obsolete', reason: '  ' }));
  assert.ok(prResolutionShapeError({ kind: 'pr_resolution', pr_url: PR, resolution: 'reopened', reason: 'a sufficiently long reason here' }));
});

test('unmergedProblems flags unpushed, open/red/conflicting and reasonless-closed work', () => {
  assert.deepEqual(unmergedProblems(clean), []);
  assert.deepEqual(unmergedProblems({ ...clean, pr_url: PR, pr_state: 'merged', checks_state: 'success' }), []);
  assert.deepEqual(unmergedProblems({ ...clean, pr_state: 'closed', closed_reason: 'superseded by commit deadbee on main' }), []);
  assert.ok(unmergedProblems({ ...clean, pushed: false }).join('|').includes('not pushed'));
  assert.ok(unmergedProblems({ ...clean, pushed: true, unpushed_commits: 3 }).join('|').includes('3 commits'));
  const open = unmergedProblems({ ...clean, pr_url: PR, pr_state: 'open', checks_state: 'failure', conflicting: true });
  assert.equal(open.length, 3);
  assert.ok(open.join('|').includes('still open') && open.join('|').includes('failure') && open.join('|').includes('conflicts'));
  assert.ok(unmergedProblems({ ...clean, pr_url: PR, pr_state: 'closed' }).join('|').includes('without a reason'));
  assert.ok(unmergedProblems({ ...clean, pr_url: PR }).join('|').includes('no reported state'));
});

test('completionGitReference names the merged PR or the explicit close reason', () => {
  assert.deepEqual(completionGitReference('did it', [{ status: 'met', proof: `merged ${PR} with green CI` }]), { ok: true, reference: PR });
  const sha = 'a'.repeat(40);
  assert.equal(completionGitReference('done', [{ status: 'met', proof: `pushed ${sha} straight to main, green` }]).ok, true);
  assert.equal(completionGitReference('done', [{ status: 'met', proof: 'closed_superseded: landed elsewhere as commit 1234567' }]).ok, true);
  assert.deepEqual(completionGitReference('did the thing', [{ status: 'met', proof: 'verified live on the dashboard' }]), { ok: false });
});

test('unmerged sweep throttle is daily', () => {
  const now = Date.now();
  assert.equal(unmergedSweepDue(undefined, now), true);
  assert.equal(unmergedSweepDue({ at: now, result: 'flagged' }, now), false);
  assert.equal(unmergedSweepDue({ at: now - UNMERGED_SWEEP_INTERVAL_MS - 1, result: 'clean' }, now), true);
  assert.equal(readUnmergedSweepMarker(JSON.stringify({ unmerged_sweep: { at: now, result: 'clean' } }))?.result, 'clean');
  assert.equal(readUnmergedSweepMarker('{}'), undefined);
});

test('findingSummary renders a dashboard line', () => {
  assert.equal(findingSummary({ kind: 'stale PR', detail: 'org/app#7 open', age_ms: 25 * 3600000 }), 'stale PR: org/app#7 open (25h old)');
});

test('the completion contract orders the exit path: push plus exit_git_state', () => {
  const contract = completionContract('d1f280b9-5201-469c-930b-bf37254738c4', SID, ['criterion one'], 6000);
  assert.ok(contract.includes('push all commits'), 'contract orders a final push');
  assert.ok(contract.includes('exit_git_state'), 'contract names the state record');
  assert.ok(contract.includes('Hub refuses a dirty finish'), 'contract states the refusal');
});

// --- Server gate: session_finished refuses dirty end-of-work state (AC1). ---

const admin = { id: 'human:admin', kind: 'operator', scopes: ['operator:admin'] };

function fixture(sql = new DatabaseSync(':memory:'), mode = 'apply') {
  let alarm: number | null = null;
  const storageValues = new Map<string, unknown>();
  const ctx: any = { id: { toString: () => 'synthetic-project' }, storage: { sql: { exec(q: string, ...a: any[]) { const p = sql.prepare(q); const rows = p.columns().length ? p.all(...a) : (p.run(...a), []); return { toArray: () => rows }; } }, transactionSync(fn: any) { sql.exec('BEGIN'); try { const r = fn(); sql.exec('COMMIT'); return r; } catch (e) { sql.exec('ROLLBACK'); throw e; } }, async getAlarm() { return alarm; }, async setAlarm(at: number) { alarm = at; }, async deleteAlarm() { alarm = null; }, async get(k: string) { return storageValues.get(k); }, async put(k: string, v: unknown) { storageValues.set(k, v); }, async delete(k: string) { return storageValues.delete(k); } }, blockConcurrencyWhile: (f: any) => Promise.resolve(f()) };
  const collectorSql = new DatabaseSync(':memory:');
  const collectorContext: any = { ...ctx, storage: { ...ctx.storage, sql: { exec(q: string, ...a: any[]) { const s = collectorSql.prepare(q); const rows = s.columns().length ? s.all(...a) : (s.run(...a), []); return { toArray: () => rows }; } }, transactionSync(fn: any) { collectorSql.exec('BEGIN'); try { const r = fn(); collectorSql.exec('COMMIT'); return r; } catch (e) { collectorSql.exec('ROLLBACK'); throw e; } } } };
  const requestOf = (input: string | Request, init?: RequestInit) => input instanceof Request ? input : new Request(input, init);
  const CONTROL = { idFromName: (id: any) => id, get: () => ({ fetch: async (input: string | Request, init?: RequestInit) => { const request = requestOf(input, init), path = new URL(request.url).pathname; if (path === '/_routing-policy') return Response.json({ version: 1, candidates: [] }); if (path === '/api/directory') return Response.json({ items: [{ id: 'h1' }], next: null }); return Response.json({ registered: true, accepted: true }); } }) };
  const MACHINES = { idFromName: (id: any) => id, get: () => ({ fetch: async () => Response.json({ state: 'offered' }) }) };
  const unused = { idFromName: (id: any) => id, get: () => ({ fetch: async () => Response.json({ ok: true }) }) };
  const env: any = { HUB2_SCHEMA_MIGRATIONS: mode, CONTROL, PROJECTS: unused, MACHINES, ACCOUNTS: unused, MAILBOXES: unused };
  const control = new ControlDO(collectorContext, env);
  void control;
  void MachineDO;
  const project = new ProjectDO(ctx, env);
  const call = (p: string, m = 'GET', b?: unknown, a: any = admin) => project.fetch(new Request('https://p.test' + p, { method: m, headers: { 'Content-Type': 'application/json', 'x-hub2-actor': JSON.stringify(a) }, ...(b === undefined ? {} : { body: JSON.stringify(b) }) }));
  return { sql, call };
}

async function runningIntake(f: ReturnType<typeof fixture>, key: string) {
  const created = await f.call('/api/intakes?project=org/a', 'POST', { key, title: 'Fix the widget', text: 'Implement the widget fix end to end.', acceptance_criteria: ['Widget works'] });
  assert.equal(created.status, 201, JSON.stringify(await created.clone().json()));
  const intake = (await created.json() as any).intake;
  f.sql.prepare("UPDATE intakes SET status='running',session_id=? WHERE id=?").run(SID, intake.id);
  return intake;
}

const finishBody = { key: 'finished-1', kind: 'session_finished', session_id: SID, summary: 'Widget fixed', acceptance: [{ status: 'met', proof: 'works live' }] };

test('session_finished is refused while exit_git_state reports unpushed work, then passes clean', async () => {
  const f = fixture();
  const intake = await runningIntake(f, 'unmerged-gate');
  const dirty = await f.call(`/api/intakes/${intake.id}/append`, 'POST', { key: 'gitstate-dirty', evidence: { kind: EXIT_GIT_STATE_KIND, session_id: SID, pushed: false, unpushed_commits: 2, pr_url: PR, pr_state: 'open', checks_state: 'failure', conflicting: true } });
  assert.equal(dirty.status, 201, JSON.stringify(await dirty.clone().json()));
  const refused = await f.call(`/api/intakes/${intake.id}/finished`, 'POST', finishBody);
  assert.equal(refused.status, 409, JSON.stringify(await refused.clone().json()));
  assert.ok(JSON.stringify(await refused.json()).includes('unmerged_work_pending'));
  const cleanRecord = await f.call(`/api/intakes/${intake.id}/append`, 'POST', { key: 'gitstate-clean', evidence: { ...clean, pr_url: PR, pr_state: 'merged', checks_state: 'success' } });
  assert.equal(cleanRecord.status, 201);
  const done = await f.call(`/api/intakes/${intake.id}/finished`, 'POST', { ...finishBody, key: 'finished-2' });
  assert.equal(done.status, 201, JSON.stringify(await done.clone().json()));
});

test('merge-state surfaces the unmerged block and the git reference flag', async () => {
  const f = fixture();
  const intake = await runningIntake(f, 'unmerged-state');
  await f.call(`/api/intakes/${intake.id}/append`, 'POST', { key: 'gs-1', evidence: { ...clean, pushed: false } });
  const state = await f.call(`/api/intakes/${intake.id}/merge-state`, 'GET');
  assert.equal(state.status, 200);
  const body = await state.json() as any;
  assert.equal(body.unmerged.exit_git_state_recorded, true);
  assert.ok(body.unmerged.problems.join('|').includes('not pushed'));
});

test('a pr_resolution with a real reason satisfies the merge gate at acceptance', async () => {
  const f = fixture();
  const intake = await runningIntake(f, 'unmerged-resolution');
  const resolution = await f.call(`/api/intakes/${intake.id}/append`, 'POST', { key: 'prr-1', evidence: { kind: 'pr_resolution', pr_url: PR, resolution: 'closed_superseded', reason: 'superseded by direct push deadbee on main with green CI' } });
  assert.equal(resolution.status, 201);
  const state = await f.call(`/api/intakes/${intake.id}/merge-state`, 'GET');
  const body = await state.json() as any;
  assert.equal(body.merge_gate.ok, true);
  assert.equal(body.unmerged.resolutions.length, 1);
});

test('idle checks search only live dispatches on an existing v4 project', async () => {
  const { sql, call } = fixture(new DatabaseSync(':memory:'), 'defer');
  await call('/');
  assert.equal(sql.prepare('SELECT version FROM hub2_schema').get()!.version, 4);
  sql.exec(`
    WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<12675)
    INSERT INTO dispatch_sagas(operation_id,request_digest,request_key,intake_id,session_id,
      machine_id,attempt_operation_id,launch_spec_json,state,attempt,created_at,updated_at)
    SELECT i,'digest',i,i,i,'machine',i,'{}','complete',1,0,0 FROM n`);
  await fixture(sql).call('/');
  const query = "SELECT 1 FROM dispatch_sagas WHERE intake_id=? AND state<>'complete' LIMIT 1";
  const plan = sql.prepare('EXPLAIN QUERY PLAN ' + query).all('1');
  assert.match(String(plan[0].detail), /SEARCH dispatch_sagas USING (?:COVERING )?INDEX dispatch_sagas_live_intake/);
  const check = sql.prepare(query);
  assert.equal(check.get('1'), undefined);
  sql.exec("UPDATE dispatch_sagas SET state='staged' WHERE operation_id='1'");
  assert.ok(check.get('1'));
  sql.exec("UPDATE dispatch_sagas SET state='complete' WHERE operation_id='1'");
  assert.equal(check.get('1'), undefined);
  assert.equal(sql.prepare('SELECT version FROM hub2_schema').get()!.version, 5);
});

test('v5 accepts a v4 project with the recovery index already installed', async () => {
  const { sql, call } = fixture(new DatabaseSync(':memory:'), 'defer');
  await call('/');
  sql.exec("CREATE INDEX dispatch_sagas_live_intake ON dispatch_sagas(intake_id) WHERE state<>'complete'");
  await fixture(sql).call('/');
  assert.equal(sql.prepare('SELECT version FROM hub2_schema').get()!.version, 5);
  assert.equal(sql.prepare("SELECT count(*) AS n FROM sqlite_master WHERE name='dispatch_sagas_live_intake'").get()!.n, 1);
});
