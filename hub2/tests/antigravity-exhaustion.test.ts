import { test } from 'node:test';
import assert from 'node:assert/strict';
import { buildRoutingPool, loadRoutingSnapshot, pickModelRouteDetailed, QUOTA_EXHAUSTED } from '../src/model-picker.ts';

// Intake f4575aca: Antigravity's weekly quota ran out while the pool still
// routed verifiers to it at quota_remaining 0.4. A fresh observation at or
// below 2% is exhaustion for antigravity/gemini, and an engine that just
// reported "Individual quota reached" (host gates it as quota_exhausted on
// that machine) stays out of the pool while the gate is active.
const carbon = { id: 'antigravity-carbon-medium', engine: 'antigravity', model: 'gemini-4-carbon-medium', effort: 'medium', account_id: 'gemini', weight: 1, capabilities: [], enabled: true };
const claude = { id: 'claude-sonnet-medium', engine: 'claude', model: 'sonnet', effort: 'medium', account_id: 'claude', weight: 1, capabilities: [], enabled: true };

function snapshot(candidates: any[], quotas: Record<string, number>, unhealthy: unknown[] = []) {
  const now = Date.now();
  const accounts = new Map(Object.entries(quotas).map(([id, remaining]) => [id, {
    account: { enabled: true }, credential_usable: true, hosts: ['h1'], fresh: true,
    quota: { remaining, captured_at: now, valid_until: now + 900000 },
  }]));
  return {
    policy: { version: 1, candidates },
    observed_at: now,
    accounts,
    machines: new Map([['h1', {
      connected: true, engines: ['antigravity', 'claude'],
      capabilities: ['headless', 'interactive', 'effort'], unhealthy_engines: unhealthy as any,
    }]]),
  } as any;
}
const poolIds = (result: ReturnType<typeof buildRoutingPool>) => result.diagnostics.pool.map(row => row.policy_id).sort();

test('antigravity at quota_remaining 0.4 is exhausted, not headroom', () => {
  const only = snapshot([carbon], { gemini: 0.4 });
  assert.throws(() => buildRoutingPool(only, { interactive: false }), (error: any) => {
    assert.equal(error?.code, 'model_quota_exhausted');
    const detail = JSON.parse(error.detail);
    assert.equal(detail.reason, QUOTA_EXHAUSTED);
    assert.deepEqual(detail.excluded, [{ policy_id: 'antigravity-carbon-medium', account_id: 'gemini', reason: QUOTA_EXHAUSTED }]);
    return true;
  });
});

test('antigravity at 0.4 drops out of a mixed pool with a named exclusion', () => {
  const mixed = snapshot([carbon, claude], { gemini: 0.4, claude: 80 });
  const result = buildRoutingPool(mixed, { interactive: false });
  assert.deepEqual(poolIds(result), ['claude-sonnet-medium']);
  assert.ok(result.diagnostics.excluded.some(row =>
    row.policy_id === 'antigravity-carbon-medium' && row.account_id === 'gemini' && row.reason === QUOTA_EXHAUSTED));
});

test('the 2% floor is exact: 2.0 is exhausted, healthy quota still routes', () => {
  assert.throws(() => buildRoutingPool(snapshot([carbon], { gemini: 2.0 }), { interactive: false }),
    (error: any) => error?.code === 'model_quota_exhausted');
  assert.deepEqual(poolIds(buildRoutingPool(snapshot([carbon], { gemini: 2.01 }), { interactive: false })),
    ['antigravity-carbon-medium']);
  assert.deepEqual(poolIds(buildRoutingPool(snapshot([carbon], { gemini: 50 }), { interactive: false })),
    ['antigravity-carbon-medium']);
});

test('account.min_remaining still raises the floor above 2%', () => {
  const now = Date.now();
  const held = snapshot([carbon], { gemini: 50 });
  held.accounts.get('gemini').account.min_remaining = 60;
  assert.throws(() => buildRoutingPool(held, { interactive: false }),
    (error: any) => error?.code === 'model_quota_exhausted');
});

test('a verifier with no independent model left waits on model_quota_exhausted instead of taking antigravity', () => {
  // Implementer ran go-muse; the verifier excludes it, claude/codex are
  // exhausted, antigravity reads 0.4: the pick must refuse, not place a
  // verifier that reports "Individual quota reached" again (intake c4c61e75).
  const go = { id: 'go-muse', engine: 'go', model: 'muse', effort: 'medium', account_id: 'shared-go', weight: 1, capabilities: [], enabled: true };
  const held = snapshot([go, carbon, claude], { 'shared-go': 90, gemini: 0.4, claude: 0 });
  held.machines.get('h1').engines.push('go');
  assert.throws(() => buildRoutingPool(held, { interactive: false, exclude_policy_ids: ['go-muse'] }), (error: any) => {
    assert.equal(error?.code, 'model_quota_exhausted');
    const detail = JSON.parse(error.detail);
    assert.ok(detail.excluded.some((row: any) => row.policy_id === 'antigravity-carbon-medium' && row.reason === QUOTA_EXHAUSTED));
    return true;
  });
});

test('an "Individual quota reached" machine gate excludes antigravity until it lifts', () => {
  const gate = { engine: 'antigravity', reason: QUOTA_EXHAUSTED, session_id: 's', failed_at: Date.now(), gated: true };
  const held = snapshot([carbon, claude], { gemini: 50, claude: 80 }, [gate]);
  const result = buildRoutingPool(held, { interactive: false });
  assert.deepEqual(poolIds(result), ['claude-sonnet-medium']);
  assert.ok(result.diagnostics.excluded.some(row =>
    row.policy_id === 'antigravity-carbon-medium' && row.reason === QUOTA_EXHAUSTED));
  const only = snapshot([carbon], { gemini: 50 }, [gate]);
  assert.throws(() => buildRoutingPool(only, { interactive: false }),
    (error: any) => error?.code === 'model_quota_exhausted');
  const lapsed = snapshot([carbon], { gemini: 50 },
    [{ engine: 'antigravity', reason: QUOTA_EXHAUSTED, session_id: 's', failed_at: Date.now() - 60000, until: Date.now() - 1000 }]);
  assert.deepEqual(poolIds(buildRoutingPool(lapsed, { interactive: false })), ['antigravity-carbon-medium']);
});

test('h1 quota refusal excludes h2 sharing the account despite a 50% poll', () => {
  const gate = { engine: 'antigravity', reason: QUOTA_EXHAUSTED, gated: true, failed_at: Date.now(), session_id: 's' };
  const held = snapshot([carbon], {gemini: 50}, [gate]);
  const account = held.accounts.get('gemini');
  account.hosts.push('h2');
  account.quota.reset_at = held.observed_at + 86400000;
  held.machines.set('h2', {...held.machines.get('h1'), unhealthy_engines: []});
  const review = {interactive: false, purpose: 'review'} as const;
  const exhausted = (error: any) => error.code === 'model_quota_exhausted';
  assert.throws(() => buildRoutingPool(held, review), exhausted);
  // A health pass on h1 and successful completion on h2 leave no machine gates.
  held.machines.get('h1').unhealthy_engines = [];
  account.quota_refusal = {reset_at: account.quota.reset_at};
  held.observed_at += 3600000;
  assert.throws(() => buildRoutingPool(held, {...review, machine_id: 'h2'}), exhausted);
  const other = {...carbon, id: 'other-hydrogen', model: 'gemini-4-hydrogen-medium', account_id: 'other'};
  held.policy.candidates.push(other);
  held.accounts.set('other', {...account, quota_refusal: undefined});
  assert.deepEqual(poolIds(buildRoutingPool(held, review)), [other.id]);
  held.observed_at = account.quota.reset_at;
  assert.deepEqual(poolIds(buildRoutingPool(held, review)), [carbon.id, other.id]);
});

test('094e8ca9: account 503 cannot bypass the Gemini hold on h2 or suppress another account', async () => {
  const routes = [carbon];
  let unavailable = false, reset = Date.now() + 86400000;
  const namespace = (read: (id: string, url: string) => Response) => ({
    idFromName: (id: string) => id, get: (id: string) => ({ fetch: async (url: string) => read(id, url) }),
  });
  const env = {
    CONTROL: namespace((_, url) => Response.json(url.endsWith('/_routing-policy')
      ? {version: 1, candidates: routes} : {items: [{id: 'h1'}, {id: 'h2'}]})),
    MACHINES: namespace(id => Response.json({machine_id: id, connected: true, engines: ['antigravity','claude']})),
    ACCOUNTS: namespace(id => id === 'gemini' && unavailable ? new Response(null, {status: 503}) : Response.json({
      hosts: ['h1','h2'], fresh: true, quota: {remaining: 50, captured_at: Date.now(), valid_until: Date.now()+900000},
      ...(id === 'gemini' ? {quota_refusal: {reset_at: reset}} : {}),
    })),
  } as any;
  const input = {interactive: false, machine_id: 'h2', purpose: 'review' as const};
  const pick = () => pickModelRouteDetailed(env, input);
  await assert.rejects(pick, {code: 'model_quota_exhausted'});
  unavailable = true;
  await assert.rejects(pick, {code: 'model_policy_unavailable'});
  routes.push(claude);
  const fallback = await pick();
  assert.equal(fallback.route.policy_id, claude.id);
  assert.deepEqual(fallback.diagnostics.excluded, [{policy_id: carbon.id, account_id: 'gemini', reason: 'account_read_failed'}]);
  assert.deepEqual(poolIds(buildRoutingPool(await loadRoutingSnapshot(env,input,true),input)), [claude.id]);
  routes.pop();
  unavailable = false;
  await assert.rejects(pick, {code: 'model_quota_exhausted'});
  reset = Date.now() - 1;
  assert.equal((await pick()).route.policy_id, carbon.id);
});
