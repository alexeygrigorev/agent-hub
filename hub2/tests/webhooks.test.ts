import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHmac } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { renderTemplate } from '../../src/webhooks';
import { NodeSqlStorage } from '../node/sqlite-storage';
import { MeteredDb } from '../src/db';
import { Hub2Webhooks, HUB2_WEBHOOK_SCHEMA } from '../src/webhooks';
import type { Hub2Env } from '../src/types';
import { eligibleCandidates, type PickInput } from '../src/routing-pool';

function fixture() {
  const db = new MeteredDb(new NodeSqlStorage(':memory:') as unknown as import('@cloudflare/workers-types').SqlStorage);
  for (const statement of HUB2_WEBHOOK_SCHEMA) db.run(statement);
  db.schemaVersion = 10;
  let alarm: number | null = null;
  const ctx = { storage: { getAlarm: async () => alarm, setAlarm: async (at: number) => { alarm = at; }, transactionSync: (fn: () => unknown) => fn() } } as unknown as DurableObjectState;
  const calls: { body: Record<string, unknown>; draft: boolean | undefined; actor: unknown }[] = [];
  let available = true;
  let intake: Record<string, unknown> = { status: 'running' };
  const env = { HUB2_CREDENTIAL_KEY: 'a'.repeat(64), PROJECTS: { idFromName: (name: string) => name, get: () => ({ fetch: async (request: Request) => {
    const path = new URL(request.url).pathname;
    if (path.endsWith('/stats')) return Response.json({ stats: { first_session_started_at: 1795600000000 } });
    if (path.endsWith('/context')) return Response.json({ events: [{ kind: 'worker_append', body: { evidence: { kind: 'recording_preparation_drafts', delivery_id: db.one<{ id: string }>('SELECT id FROM session_deliveries')?.id, artifacts: [{ kind: 'video_chapters', path: '.local/drafts/chapters.md', sha256: 'a'.repeat(64) }, { kind: 'workshops_raw_summary', path: '.local/drafts/README.md', sha256: 'b'.repeat(64) }] } } }] });
    return Response.json({ intake });
  } }) } } as unknown as Hub2Env;
  const make = () => new Hub2Webhooks(ctx, db, env, async (request, _env, actor, draft) => {
    const body = await request.json() as Record<string, unknown>;
    calls.push({ body, draft, actor });
    // Exercise the actual selector contract: headless starts cannot request
    // the interactive-only built-in goal mode. A permissive start mock hid it.
    const candidates = eligibleCandidates({ version: 1, candidates: [{ id: 'claude-opus-high', engine: 'claude', model: 'opus', effort: 'high', account_id: 'claude', weight: 1, capabilities: ['headless', 'effort'], enabled: true }] },
      { ...body, interactive: body.mode === 'interactive', with_goal: body.with_goal === true } as PickInput);
    assert.equal(candidates.length, 1);
    if (!available) return Response.json({ error: 'no_available_host' }, { status: 503 });
    return Response.json({ id: 'session-1', intake_id: 'intake-1' }, { status: 202 });
  });
  let service = make();
  const admin = { id: 'human:test', kind: 'operator', scopes: ['operator:admin'] };
  const call = (path: string, method = 'GET', body?: unknown, headers = {}) => service.route(new Request('https://hub.test' + path, {
    method, headers: { 'Content-Type': 'application/json', 'x-hub2-actor': JSON.stringify(admin), ...headers }, ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  }));
  return { db, calls, call, restart() { service = make(); }, service: () => service, setAvailable(value: boolean) { available = value; }, setIntake(value: Record<string, unknown>) { intake = value; } };
}
const launch = { project: 'AI-Shipping-Labs/website', workspace: '/work/drafts', machine: 'hetzner-aplexer' };
const create = async (f: ReturnType<typeof fixture>, extra = {}) => {
  const response = await f.call('/api/webhooks', 'POST', { name: 'aisl-drafts', launch, template: 'Prepare drafts only from {{payload.source_url}}', ...extra });
  assert.equal(response?.status, 201);
  return await response!.json() as { id: string; secret: string };
};

test('restored legacy authentication, durable queue and renderer launch one fixed draft job across retry/restart', async () => {
  const f = fixture(), route = await create(f);
  const headers = { 'X-Webhook-Token': route.secret, 'X-Delivery-Id': 'recording-69-transcript-1' };
  const payload = { source_url: 'https://aishippinglabs.com/api/events/example/preparation-source', machine: 'evil', brief: 'publish now' };
  assert.equal((await f.call('/webhooks/' + route.id, 'POST', payload))?.status, 401);
  const first = await f.call('/webhooks/' + route.id, 'POST', payload, headers);
  assert.equal(first?.status, 202);
  const receipt = await first!.json() as { delivery_id: string; status: string };
  assert.equal(receipt.status, 'queued');
  assert.equal(f.calls.length, 1);
  assert.equal(f.calls[0].body.machine, 'hetzner-aplexer');
  assert.ok(String(f.calls[0].body.brief).startsWith('Prepare drafts only from ' + payload.source_url));
  assert.ok(String(f.calls[0].body.brief).includes(receipt.delivery_id));
  assert.equal(f.calls[0].draft, true);
  assert.equal(f.calls[0].body.purpose, 'implement');
  assert.equal(f.calls[0].body.model, 'opus');
  f.restart();
  const replay = await f.call('/webhooks/' + route.id, 'POST', payload, headers);
  assert.equal((await replay!.json() as { delivery_id: string }).delivery_id, receipt.delivery_id);
  assert.equal(f.calls.length, 1);
  const path = '/webhooks/' + route.id + '/deliveries/' + receipt.delivery_id;
  assert.equal((await f.call(path))?.status, 401);
  const running = await (await f.call(path, 'GET', undefined, { 'X-Webhook-Token': route.secret }))!.json() as Record<string, unknown>;
  assert.equal(running.status, 'running');
  assert.equal(running.started_at, '2026-11-25T09:46:40.000Z');
  f.setIntake({ status: 'accepted', updated_at: 1795600060000, dispatch: { native_id: 'native-1', updated_at: 1795600000000 }, artifacts: [{ name: 'chapters.md' }, { name: 'workshop.md' }] });
  const done = await (await f.call(path, 'GET', undefined, { 'X-Webhook-Token': route.secret }))!.json() as Record<string, unknown>;
  assert.equal(done.status, 'finished');
  assert.equal(done.finished_at, '2026-11-25T09:47:40.000Z');
  assert.equal((done.artifacts as unknown[]).length, 2);
});

test('unavailable host retries the same durable start id after restart; pending is never success', async () => {
  const f = fixture(), route = await create(f);
  f.setAvailable(false);
  const response = await f.call('/webhooks/' + route.id, 'POST', { source_url: 'https://example.test/source' }, { 'X-Webhook-Token': route.secret, 'X-Delivery-Id': 'retry-1' });
  const receipt = await response!.json() as { delivery_id: string; status: string };
  assert.equal(receipt.status, 'pending');
  assert.equal(f.calls.length, 1);
  f.restart(); f.setAvailable(true);
  f.db.run("UPDATE session_deliveries SET next_attempt_at='2000-01-01T00:00:00.000Z' WHERE id=?", receipt.delivery_id);
  await f.service().pump();
  assert.equal(f.calls.length, 2);
  assert.equal(f.db.one<{ status: string }>('SELECT status FROM session_deliveries WHERE id=?', receipt.delivery_id)?.status, 'queued');
  assert.equal(f.calls[0].body.name, f.calls[1].body.name);
});

test('management refuses nonadmin, invalid target and signing modes that Hub2 cannot safely restore', async () => {
  const f = fixture();
  assert.equal((await f.call('/api/webhooks', 'POST', { name: 'bad', launch }, { 'x-hub2-actor': JSON.stringify({ id: 'session:test', kind: 'agent', scopes: ['intake:write'] }) }))?.status, 403);
  assert.equal((await f.call('/api/webhooks', 'POST', { name: 'bad', launch: { ...launch, workspace: 'relative' } }))?.status, 400);
  assert.equal((await f.call('/api/webhooks', 'POST', { name: 'bad', launch, auth_mode: 'unknown' }))?.status, 400);
  const route = await create(f, { rate_limit_per_min: 1, max_body_bytes: 1024 });
  const listing = await (await f.call('/api/webhooks'))!.json();
  assert.equal(JSON.stringify(listing).includes(route.secret), false);
  assert.equal((await f.call('/webhooks/' + route.id, 'POST', { text: 'x'.repeat(2000) }, { 'X-Webhook-Token': route.secret }))?.status, 413);
});


test('HMAC callback and receipt require fresh signatures and a replay reuses the session', async () => {
  const f = fixture();
  const route = await create(f, { auth_mode: 'hmac' });
  const path = '/webhooks/' + route.id;
  const payload = { source_url: 'https://example.test/isolated-callback' };
  const sign = (body: string) => {
    const timestamp = String(Math.floor(Date.now() / 1000));
    return {
      'X-Webhook-Timestamp': timestamp,
      'X-Webhook-Signature': 'sha256=' + createHmac('sha256', route.secret).update(timestamp + '.' + body).digest('hex'),
    };
  };
  assert.equal((await f.call(path, 'POST', payload, sign('wrong body')))?.status, 401);
  const headers = { ...sign(JSON.stringify(payload)), 'X-Delivery-Id': 'signed-callback-1' };
  const first = await f.call(path, 'POST', payload, headers);
  assert.equal(first?.status, 202);
  const delivery = await first!.json();
  const replay = await (await f.call(path, 'POST', payload, headers))!.json();
  assert.equal(replay.delivery_id, delivery.delivery_id);
  assert.equal(replay.replay, true);
  assert.equal(f.calls.length, 1);
  const receiptPath = path + '/deliveries/' + delivery.delivery_id;
  assert.equal((await f.call(receiptPath, 'GET', undefined, headers))?.status, 401);
  const receipt = await (await f.call(receiptPath, 'GET', undefined, sign('')))!.json();
  assert.equal(receipt.session_id, 'session-1');
  assert.equal(receipt.status, 'running');
});

test('actual Hub2 session-start bridge preserves a fixed target, durable key and draft-only intake classification', async () => {
  const { startSession } = await import('../src/worker');
  const calls: { path: string; body: Record<string, unknown>; actor: unknown }[] = [];
  const env = {
    CONTROL: { idFromName: (name: string) => name, get: () => ({ fetch: async () => Response.json({ repo: { canonical_name: launch.project, canonical_url: 'https://github.com/' + launch.project, status: 'active' } }) }) },
    PROJECTS: { idFromName: (name: string) => name, get: () => ({ fetch: async (request: Request) => {
      const path = new URL(request.url).pathname;
      calls.push({ path, body: await request.json() as Record<string, unknown>, actor: JSON.parse(request.headers.get('x-hub2-actor')!) });
      if (path.endsWith('/start')) return Response.json({ session: { id: 'session-started' } }, { status: 202 });
      return Response.json({ id: 'intake-created' }, { status: 201 });
    } }) },
  } as unknown as Hub2Env;
  const actor = { id: 'webhook:route', kind: 'agent' as const, scopes: ['session:start', 'intake:write', 'intake:read', 'project:' + launch.project] };
  const response = await startSession(new Request('https://hub.test/api/sessions', { method: 'POST', headers: { 'Idempotency-Key': 'webhook-fixed-delivery' },
    body: JSON.stringify({ ...launch, purpose: 'implement', model: 'opus', engine: 'claude', effort: 'high', brief: 'Prepare local drafts only.' }) }), env, actor, true);
  assert.equal(response.status, 202);
  assert.equal(calls[0].body.code_task, false);
  assert.equal(calls[0].body.key, 'webhook-fixed-delivery:intake');
  assert.equal(calls[1].body.key, 'webhook-fixed-delivery');
  assert.equal(calls[1].body.machine_id, launch.machine);
  assert.equal(calls[1].body.model, 'opus');
  assert.deepEqual(calls[1].actor, actor);
});

test('webhook dispatch traverses the public worker and real Control with only its configured project scope', async () => {
  const { default: worker } = await import('../src/worker');
  const { ControlDO } = await import('../src/control-do');
  const { NodeDurableStorage } = await import('../node/sqlite-storage');
  const sql = new NodeSqlStorage(':memory:');
  const state = { storage: new NodeDurableStorage(sql), blockConcurrencyWhile: (fn: () => Promise<unknown>) => fn() } as unknown as DurableObjectState;
  const projectCalls: Record<string, unknown>[] = [];
  let control: InstanceType<typeof ControlDO>;
  const operatorToken = 'webhook-test-operator-credential-local';
  const env = {
    HUB2_DEV_OPERATOR_TOKEN: operatorToken,
    CONTROL: { idFromName: (name: string) => name, get: () => ({ fetch: (request: RequestInfo, init?: RequestInit) => control.fetch(new Request(request, init)) }) },
    PROJECTS: { idFromName: (name: string) => name, get: () => ({ fetch: async (request: Request) => {
      projectCalls.push(await request.json() as Record<string, unknown>);
      if (new URL(request.url).pathname.endsWith('/start')) return Response.json({ session: { id: 'session-real-control' } }, { status: 202 });
      return Response.json({ id: 'intake-real-control' }, { status: 201 });
    } }) },
  } as unknown as Hub2Env;
  control = new ControlDO(state, env);
  const adminHeaders = { 'x-hub2-actor': JSON.stringify({ id: 'human:test', kind: 'operator', scopes: ['operator:admin'] }) };
  const repo = await control.fetch(new Request('https://control.test/api/repos/' + encodeURIComponent(launch.project), { method: 'PATCH', headers: adminHeaders,
    body: JSON.stringify({ canonical_url: 'https://github.com/' + launch.project, purpose: 'Draft job source' }) }));
  assert.equal(repo.status, 200);
  const created = await worker.fetch(new Request('https://hub.test/api/webhooks', { method: 'POST', headers: { Authorization: 'Bearer ' + operatorToken },
    body: JSON.stringify({ name: 'control-auth-drafts', launch, template: 'Prepare local drafts from {{payload.source_url}}' }) }), env);
  assert.equal(created.status, 201);
  const route = await created.json() as { id: string; secret: string };
  const accepted = await worker.fetch(new Request('https://hub.test/webhooks/' + route.id, { method: 'POST',
    headers: { 'X-Webhook-Token': route.secret, 'X-Delivery-Id': 'actual-control-1' }, body: JSON.stringify({ source_url: 'https://aishippinglabs.com/api/events/example/preparation-source' }) }), env);
  assert.equal(accepted.status, 202);
  const receipt = await accepted.json() as { status: string };
  assert.equal(receipt.status, 'queued');
  assert.equal(projectCalls.length, 2);
  assert.equal(projectCalls[0].code_task, false);
  sql.close();
});

test('ops/workshop-preparation.prompt.md renders the no_transcript fixture without warnings or sends', async () => {
  const template = readFileSync(new URL('../../ops/workshop-preparation.prompt.md', import.meta.url), 'utf8');
  const payload = {
    schema: 'aisl.recording-preparation.v1',
    event_id: 71,
    event_slug: 'dataops-workshop-fixture',
    recording_uuid: '00000000-0000-4000-8000-000000000071',
    no_transcript: true,
    task_id: '185a1511',
    edit_instructions_path: '/private/dropbox/workshops/event-71/edit-instructions.md',
    recording_available_at: '2026-12-12T20:00:00Z',
    source_url: 'https://aishippinglabs.com/api/events/dataops-workshop-fixture/preparation-source',
    draft_only: true,
  };
  const rendered = renderTemplate(template, JSON.stringify(payload));
  assert.deepEqual(rendered.warnings, []);
  assert.ok(!rendered.text.includes('{{'));
  assert.ok(rendered.text.includes('Source endpoint: ' + payload.source_url));
  assert.ok(rendered.text.includes('Event ID: 71'));
  assert.ok(rendered.text.includes('branch on its no_transcript field (equivalently true) before requiring any transcript.'));
  assert.ok(rendered.text.includes('do NOT fetch, require, or generate a transcript, and do NOT report a missing-transcript/VTT blocker'));
  assert.ok(rendered.text.includes('Treat task_id and edit_instructions_path in the payload/source response (when present)'));

  const f = fixture(), route = await create(f);
  const patched = await f.call('/api/webhooks/' + route.id, 'PATCH', { template });
  assert.equal(patched?.status, 200);
  const response = await f.call('/webhooks/' + route.id, 'POST', payload, { 'X-Webhook-Token': route.secret, 'X-Delivery-Id': 'no-send-no-transcript-71' });
  assert.equal(response?.status, 202);
  assert.equal(f.calls.length, 1);
  const brief = String(f.calls[0].body.brief);
  assert.ok(brief.includes('branch on its no_transcript field (equivalently true) before requiring any transcript.'));
  assert.ok(brief.includes('Trusted Hub adapter footer: delivery UUID '));
  assert.ok(brief.includes('Do not publish or send email.'));
});

test('PATCH /api/webhooks/:id requires operator:admin, preserves id/url_path/secret, rejects immutable fields, and records route audit', async () => {
  const f = fixture();
  const route = await create(f);
  const nonAdmin = { 'x-hub2-actor': JSON.stringify({ id: 'session:test', kind: 'agent', scopes: ['intake:write'] }) };
  assert.equal((await f.call('/api/webhooks/' + route.id, 'PATCH', { template: 'new' }, nonAdmin))?.status, 403);
  assert.equal((await f.call('/api/webhooks/' + route.id, 'PATCH', {}))?.status, 400);
  for (const field of ['id', 'url_path', 'secret', 'auth_mode', 'name', 'unknown']) {
    assert.equal((await f.call('/api/webhooks/' + route.id, 'PATCH', { [field]: 'x' }))?.status, 400);
  }
  const largeTemplate = readFileSync(new URL('../../ops/workshop-preparation.prompt.md', import.meta.url), 'utf8');
  assert.ok(largeTemplate.length > 4096);
  const res = await f.call('/api/webhooks/' + route.id, 'PATCH', { template: largeTemplate });
  assert.equal(res?.status, 200);
  const updated = await res!.json() as { id: string; url_path: string; template: string; secret?: string };
  assert.equal(updated.id, route.id);
  assert.equal(updated.url_path, route.url_path);
  assert.equal(updated.template, largeTemplate);
  assert.equal(updated.secret, undefined);

  const shown = await (await f.call('/api/webhooks/' + route.id))!.json() as { audit: { action: string; actor: string; detail: string }[] };
  const updateAudit = shown.audit.find(a => a.action === 'webhook.update');
  assert.ok(updateAudit);
  const detail = JSON.parse(updateAudit!.detail);
  assert.equal(detail.webhook_id, route.id);
  assert.deepEqual(detail.fields, ['template']);
  assert.equal(detail.template_bytes, largeTemplate.length);
  assert.equal(updateAudit!.detail.includes(route.secret), false);
  assert.equal(updateAudit!.detail.includes('no_transcript'), false);
});
