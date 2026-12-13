import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { ControlDO } from '../src/control-do';
import { ProjectDO } from '../src/project-do';

const H = 3_600_000;
const adminActor = { id: 'human:admin', kind: 'operator', scopes: ['operator:admin'] };
const readerActor = { id: 'human:reader', kind: 'operator', scopes: ['intake:read'] };

function makeStorage(sql: DatabaseSync): any {
  return {
    storage: {
      sql: {
        exec(query: string, ...args: any[]) {
          const stmt = sql.prepare(query);
          const rows = stmt.columns().length ? stmt.all(...args) : (stmt.run(...args), []);
          return { toArray: () => rows };
        },
      },
      transactionSync(fn: () => unknown) {
        sql.exec('BEGIN');
        try {
          const result = fn();
          sql.exec('COMMIT');
          return result;
        } catch (err) {
          sql.exec('ROLLBACK');
          throw err;
        }
      },
      async getAlarm() { return null; },
      async setAlarm() {},
      async deleteAlarm() {},
      async get() { return undefined; },
      async put() {},
      async delete() { return false; },
    },
    id: { toString: () => 'synthetic' },
    blockConcurrencyWhile: (fn: () => unknown) => Promise.resolve(fn()),
  };
}

function makeFixture() {
  const controlSql = new DatabaseSync(':memory:');
  const projectSqls = new Map<string, DatabaseSync>();
  const projects = new Map<string, ProjectDO>();
  const tokens = new Map<string, unknown>();
  const req = (i: string | Request, init?: RequestInit) => (i instanceof Request ? i : new Request(i, init));
  const stub = { idFromName: (id: string) => id, get: () => ({ fetch: async () => Response.json({ ok: true }) }) };
  let control: ControlDO;
  const project = (id: string) => {
    let p = projects.get(id);
    if (!p) {
      let sql = projectSqls.get(id);
      if (!sql) {
        sql = new DatabaseSync(':memory:');
        projectSqls.set(id, sql);
      }
      p = new ProjectDO(makeStorage(sql), env);
      projects.set(id, p);
    }
    return p;
  };
  const env: any = {
    CONTROL: {
      idFromName: (id: string) => id,
      get: () => ({
        fetch: async (i: string | Request, init?: RequestInit) => {
          const r = req(i, init);
          if (new URL(r.url).pathname === '/_verify') {
            const { token } = (await r.clone().json()) as { token: string };
            const actor = tokens.get(token);
            return actor ? Response.json({ actor }) : Response.json({ error: 'unauthorized' }, { status: 401 });
          }
          return control.fetch(r);
        },
      }),
    },
    PROJECTS: {
      idFromName: (id: string) => id,
      get: (id: string) => ({ fetch: (i: string | Request, init?: RequestInit) => project(id).fetch(req(i, init)) }),
    },
    MACHINES: stub,
    ACCOUNTS: stub,
    MAILBOXES: stub,
  };
  control = new ControlDO(makeStorage(controlSql), env);
  const seed = (projectId: string, statements: Array<[string, unknown[]]>) => {
    project(projectId);
    const sql = projectSqls.get(projectId)!;
    for (const [query, args] of statements) sql.prepare(query).run(...args);
  };
  return { env, control, tokens, seed, close: () => { controlSql.close(); for (const s of projectSqls.values()) s.close(); } };
}

const jsonBody = async (r: Response) => (await r.json()) as any;

test('outcome funnel serves hub stats windows, gates scopes, and hides intake text', async t => {
  const f = makeFixture();
  t.after(f.close);
  const { default: worker } = await import('../src/worker');

  const adminToken = 'synthetic-admin-' + 'a'.repeat(32);
  const readerToken = 'synthetic-reader-' + 'b'.repeat(32);
  const workerToken = 'synthetic-worker-' + 'c'.repeat(32);
  const scopedOutToken = 'synthetic-scoped-' + 'd'.repeat(32);
  f.tokens.set(adminToken, adminActor);
  f.tokens.set(readerToken, readerActor);
  f.tokens.set(workerToken, {
    id: 'session:11111111-1111-4111-8111-111111111111',
    kind: 'agent',
    resource_id: 'aaaaaaaa-1111-4111-8111-111111111111',
    generation: 'worker:1:op',
    scopes: ['intake:read', 'intake:append', 'intake:create', 'worker_project:org/a'],
  });
  f.tokens.set(scopedOutToken, { id: 'human:other', kind: 'operator', scopes: ['repos:read'] });

  const call = (path: string, method = 'GET', body?: unknown, token: string | null = adminToken, extraHeaders: Record<string, string> = {}) => {
    const headers: Record<string, string> = { 'Content-Type': 'application/json', ...extraHeaders };
    if (token !== null) headers.Authorization = 'Bearer ' + token;
    return worker.fetch(
      new Request('https://hub.example' + path, {
        method,
        headers,
        ...(body === undefined ? {} : { body: JSON.stringify(body) }),
      }),
      f.env,
    );
  };

  for (const project of ['org/a', 'org/b']) {
    const repoResp = await call('/api/repos/' + encodeURIComponent(project), 'PATCH', {
      canonical_url: 'https://github.com/' + project,
      purpose: 'Funnel fixture',
      status: 'active',
      aliases: [],
      domains: [],
    });
    assert.equal(repoResp.status, 200, await repoResp.clone().text());
  }

  const now = Date.now();
  const saga = (operation: string, intake: string, session: string, created: number): [string, unknown[]] => [
    `INSERT INTO dispatch_sagas(operation_id, request_digest, request_key, intake_id, session_id, machine_id,
      attempt_operation_id, launch_spec_json, state, attempt, created_at, updated_at)
     VALUES (?, 'digest', 'key', ?, ?, 'machine-1', ?, '{}', 'complete', 0, ?, ?)`,
    [operation, intake, session, operation + ':0', created, created],
  ];
  const event = (task: string, seq: number, kind: string, body: unknown, at: number): [string, unknown[]] => [
    'INSERT INTO intake_events(task_id, seq, event_key, actor_id, kind, body_json, at) VALUES (?, ?, ?, ?, ?, ?, ?)',
    [task, seq, `funnel:${task}:${seq}`, 'hub:test', kind, JSON.stringify(body), at],
  ];
  f.seed('org/a', [
    saga('op-a1', 'intake-a1', 'session-a1', now - 2 * H),
    saga('op-a2', 'intake-a2', 'session-a2', now - 3 * H),
    saga('op-a3', 'intake-a3', 'session-a3', now - 30 * H),
    event('intake-a1', 1, 'native_session_started', { session_id: 'session-a1' }, now - 2 * H),
    event('intake-a1', 2, 'task_unfinished', { session_id: 'session-a1', reason: 'exit_without_completion_claim' }, now - H),
    event('intake-a1', 3, 'developer_alert_raised', { kind: 'recovery_exhausted', reason: 'exit_without_completion_claim', session_id: 'session-a1' }, now - H / 2),
    event('intake-a2', 1, 'native_session_started', { session_id: 'session-a2' }, now - 3 * H),
    event('intake-a2', 2, 'task_completion_claimed', { session_id: 'session-a2', reason: 'completion_claimed' }, now - 90 * 60_000),
    event('intake-a2', 3, 'worker_append', { evidence: { kind: 'merge_gate' } }, now - 80 * 60_000),
    event('intake-a3', 1, 'task_unfinished', { session_id: 'session-a3', reason: 'native_deadline_exceeded' }, now - 29 * H),
  ]);
  f.seed('org/b', [
    saga('op-b1', 'intake-b1', 'session-b1', now - 4 * H),
    event('intake-b1', 1, 'task_unfinished', { session_id: 'session-b1', reason: 'blocked_waiting' }, now - 2 * H),
    // Recovery alert for another kind must not count as recovery_exhausted.
    event('intake-b1', 2, 'developer_alert_raised', { kind: 'blocked', reason: 'blocked_waiting', session_id: 'session-b1' }, now - H),
  ]);

  // AC1: hub stats --window 24h works against Hub2 with per-project reason counts.
  const stats24 = await call('/api/intake/stats?window=24h');
  assert.equal(stats24.status, 200, await stats24.clone().text());
  const funnel24 = await jsonBody(stats24);
  assert.equal(funnel24.window, '24h');
  assert.equal(funnel24.sort, 'sessions_started');
  assert.equal(funnel24.order, 'desc');
  const byProject24 = new Map(funnel24.projects.map((p: any) => [p.project, p]));
  assert.deepEqual(byProject24.get('org/a'), {
    project: 'org/a',
    sessions_started: 2,
    sessions_ended: 2,
    ended_by_reason: { exit_without_completion_claim: 1, completion_claimed: 1 },
    intakes_recovery_exhausted: 1,
    intakes_merged: 1,
    start_to_merge_ms: {
      measured: 1,
      avg_ms: (3 * H) - (80 * 60_000),
      p50_ms: (3 * H) - (80 * 60_000),
      max_ms: (3 * H) - (80 * 60_000),
    },
  });
  assert.equal(byProject24.get('org/b').sessions_started, 1);
  assert.deepEqual(byProject24.get('org/b').ended_by_reason, { blocked_waiting: 1 });
  assert.equal(byProject24.get('org/b').intakes_recovery_exhausted, 0);
  assert.equal(funnel24.totals.sessions_started, 3);
  assert.equal(funnel24.totals.sessions_ended, 3);
  assert.equal(funnel24.totals.intakes_recovery_exhausted, 1);
  assert.equal(funnel24.totals.intakes_merged, 1);

  // The aggregate carries no intake text, titles or ids.
  const serialized = JSON.stringify(funnel24);
  for (const secret of ['intake-a1', 'intake-a2', 'intake-b1', 'session-a1', 'completion claim']) {
    assert.ok(!serialized.includes(secret), `funnel leaks ${secret}`);
  }

  // AC1: --window 7d includes the older deadline exceeded end.
  const funnel7 = await jsonBody(await call('/api/intake/stats?window=7d'));
  const a7 = new Map(funnel7.projects.map((p: any) => [p.project, p])).get('org/a') as any;
  assert.equal(a7.sessions_started, 3);
  assert.equal(a7.ended_by_reason.deadline_exceeded, 1);

  // Default window, alias path, legacy sort alias and project filter.
  assert.equal((await jsonBody(await call('/api/intake/stats'))).window, '24h');
  assert.equal((await call('/api/intakes/stats?window=24h')).status, 200);
  const legacy = await call('/api/intake/stats?window=24h&sort=attempt_count');
  assert.equal(legacy.status, 200);
  assert.equal((await jsonBody(legacy)).sort, 'sessions_started');
  const filtered = await jsonBody(await call('/api/intake/stats?window=24h&project=org/b'));
  assert.deepEqual(filtered.projects.map((p: any) => p.project), ['org/b']);
  assert.equal(filtered.project_filter, 'org/b');
  assert.equal((await call('/api/intake/stats?window=24h&project=nope')).status, 404);
  assert.equal((await call('/api/intake/stats?window=century')).status, 400);
  assert.equal((await call('/api/intake/stats?window=24h&sort=nope')).status, 400);
  assert.equal((await call('/api/intake/stats?window=24h&order=sideways')).status, 400);
  assert.equal((await call('/api/intake/stats', 'POST', { key: 'x' })).status, 405);

  // AC2: a task-scoped worker can read the aggregate but an unrelated scope cannot.
  const workerResp = await call('/api/intake/stats?window=24h', 'GET', undefined, workerToken);
  assert.equal(workerResp.status, 200, await workerResp.clone().text());
  const workerBody = await jsonBody(workerResp);
  assert.equal(workerBody.totals.sessions_started, 3);
  assert.ok(!JSON.stringify(workerBody).includes('intake-a1'));
  const denied = await call('/api/intake/stats?window=24h', 'GET', undefined, scopedOutToken);
  assert.equal(denied.status, 403);
  assert.equal((await jsonBody(denied)).missing_scope, 'intake:read');
  // A read-only operator without a project scope reads it too.
  assert.equal((await call('/api/intake/stats?window=24h', 'GET', undefined, readerToken)).status, 200);
  // Unauthenticated callers get 401.
  assert.equal((await call('/api/intake/stats?window=24h', 'GET', undefined, null)).status, 401);
});
