// Self-hosted PGX GLM-5.3-Flash priority route (intake 82840a54): weight 100
// takes 100% of eligible ordinary traffic while healthy, and disappears
// (unhealthy engine, undisabled host, explicit override, deep tier, live
// disable) without touching unrelated paths.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { buildRoutingPool, type RoutingSnapshot } from '../src/routing-pool.ts';

const pgx = {id: 'pgx-glm53-flash', engine: 'pgx', model: 'pgx/glm-5.3-flash', account_id: 'pgx', weight: 100, capabilities: [], enabled: true};
const go = {id: 'go-muse', engine: 'go', model: 'opencode-go/muse-spark-1.3-contributor', account_id: 'shared-go', weight: 1, capabilities: [], enabled: true};
const sonnet = {id: 'claude-sonnet-medium', engine: 'claude', model: 'sonnet', effort: 'medium', account_id: 'claude', weight: 1, capabilities: [], enabled: true};
const opus = {id: 'claude-opus-medium', engine: 'claude', model: 'opus', effort: 'medium', account_id: 'claude', weight: 1, capabilities: [], enabled: true};
const policy = [pgx, go, sonnet, opus];

function snapshot(engines: string[], opts: {unhealthyPgx?: boolean; pgxEnabled?: boolean} = {}): RoutingSnapshot {
  const now = Date.now();
  const fresh = (remaining: number) => ({quota: {remaining, captured_at: now, valid_until: now + 900000}, fresh: true});
  return {
    policy: {version: 30, candidates: policy},
    observed_at: now,
    accounts: new Map(Object.entries({
      pgx: {account: {enabled: opts.pgxEnabled !== false}, credential_usable: false, hosts: [], quota: null, fresh: false},
      'shared-go': {account: {enabled: true}, credential_usable: true, hosts: ['h1'], ...fresh(80)},
      claude: {account: {enabled: true}, credential_usable: true, hosts: ['h1'], ...fresh(80)},
    })) as any,
    machines: new Map([['h1', {
      connected: true, engines, os: 'linux',
      capabilities: ['headless', 'interactive', ...engines.map(engine => `effort:${engine}`)],
      ...(opts.unhealthyPgx ? {unhealthy_engines: [{engine: 'pgx', reason: 'engine_unhealthy', gated: true}]} : {}),
    }]]) as any,
  };
}

test('healthy PGX takes the whole ordinary pool with a named priority exclusion', () => {
  const result = buildRoutingPool(snapshot(['pgx', 'go', 'claude'], {}), {interactive: false});
  assert.deepEqual(result.diagnostics.pool.map(row => row.policy_id), ['pgx-glm53-flash']);
  assert.ok(result.options.length > 0 && result.options.every(row => row.value.engine === 'pgx'));
  const dropped = result.diagnostics.excluded.filter(row => row.reason === 'priority_route_available');
  assert.deepEqual(new Set(dropped.map(row => row.policy_id)), new Set(['go-muse', 'claude-sonnet-medium', 'claude-opus-medium']));
});

test('unhealthy PGX falls back to unrelated routes instead of refusing', () => {
  const result = buildRoutingPool(snapshot(['pgx', 'go', 'claude'], {unhealthyPgx: true}), {interactive: false});
  assert.ok(!result.diagnostics.pool.some(row => row.policy_id === 'pgx-glm53-flash'));
  assert.ok(result.diagnostics.excluded.some(row => row.policy_id === 'pgx-glm53-flash' && row.reason === 'engine_unhealthy'));
  assert.deepEqual(new Set(result.diagnostics.pool.map(row => row.policy_id)), new Set(['go-muse', 'claude-sonnet-medium', 'claude-opus-medium']));
});

test('a host without the PGX engine never sees the route', () => {
  const result = buildRoutingPool(snapshot(['go', 'claude']), {interactive: false});
  assert.ok(result.diagnostics.excluded.some(row => row.policy_id === 'pgx-glm53-flash' && row.reason === 'engine_not_advertised'));
  assert.deepEqual(new Set(result.diagnostics.pool.map(row => row.policy_id)), new Set(['go-muse', 'claude-sonnet-medium', 'claude-opus-medium']));
});

test('a failed PGX endpoint is never an advisory fallback, even when pinned or alone', () => {
  const snap = snapshot(['pgx'], {unhealthyPgx: true});
  snap.policy.candidates = [pgx];
  snap.accounts.clear();
  for (const input of [{interactive: false}, {interactive: false, model: pgx.id}])
    assert.throws(() => buildRoutingPool(snap, input), {code: 'engine_unhealthy', status: 503});
});

test('all engines unhealthy keeps only non-PGX advisory fallback', () => {
  const snap = snapshot(['pgx', 'go'], {unhealthyPgx: true});
  snap.machines.get('h1')!.unhealthy_engines!.push({engine: 'go', reason: 'engine_unhealthy', gated: true});
  const result = buildRoutingPool(snap, {interactive: false});
  assert.deepEqual(result.diagnostics.pool.map(row => row.policy_id), [go.id]);
  assert.ok(result.diagnostics.excluded.some(row => row.policy_id === pgx.id && row.reason === 'engine_unhealthy'));
});

test('disabling the live candidate removes priority without changing account settings', () => {
  const snap = snapshot(['pgx', 'go']);
  snap.policy.candidates = [{...pgx, enabled: false}, go];
  assert.deepEqual(buildRoutingPool(snap, {interactive: false}).diagnostics.pool.map(row => row.policy_id), [go.id]);
});

test('explicit model override and deep tier are not hijacked by PGX priority', () => {
  const explicit = buildRoutingPool(snapshot(['pgx', 'go', 'claude']), {interactive: false, model: 'sonnet'} as any);
  assert.deepEqual(explicit.diagnostics.pool.map(row => row.policy_id), ['claude-sonnet-medium']);
  // The deep tier narrows to strong models before priority runs, so PGX never
  // takes complex work even though its weight dominates ordinary traffic.
  const deep = buildRoutingPool(snapshot(['pgx', 'go', 'claude']), {interactive: false, tier: 'deep'} as any);
  assert.ok(!deep.diagnostics.pool.some(row => row.policy_id === 'pgx-glm53-flash'));
  assert.ok(deep.diagnostics.pool.some(row => row.policy_id === 'claude-opus-medium'));
});

test('live-disabled PGX (tear-down) leaves ordinary traffic on unrelated routes', () => {
  const result = buildRoutingPool(snapshot(['pgx', 'go', 'claude'], {pgxEnabled: false}), {interactive: false});
  assert.ok(!result.diagnostics.pool.some(row => row.policy_id === 'pgx-glm53-flash'));
  assert.deepEqual(new Set(result.diagnostics.pool.map(row => row.policy_id)), new Set(['go-muse', 'claude-sonnet-medium', 'claude-opus-medium']));
  assert.ok(!result.diagnostics.excluded.some(row => row.reason === 'priority_route_available'));
});

test('a non-PGX high-weight model never triggers priority (forbidden-by-constraint stays forbidden)', () => {
  // project-intake semantics: weight alone (even 1e6) keeps share behavior;
  // priority is the pgx engine/account identity, so a forbidden high-weight
  // model is never restored by it.
  const heavy = {id: 'opus-heavy', engine: 'claude', model: 'opus', effort: 'medium', account_id: 'claude', weight: 1000000, capabilities: [], enabled: true};
  const now = Date.now();
  const snap: RoutingSnapshot = {
    policy: {version: 30, candidates: [heavy, sonnet]},
    observed_at: now,
    accounts: new Map(Object.entries({
      claude: {account: {enabled: true}, credential_usable: true, hosts: ['h1'],
        quota: {remaining: 80, captured_at: now, valid_until: now + 900000}, fresh: true},
    })) as any,
    machines: new Map([['h1', {
      connected: true, engines: ['claude'], os: 'linux',
      capabilities: ['headless', 'interactive', 'effort:claude'],
    }]]) as any,
  };
  const result = buildRoutingPool(snap, {interactive: false});
  assert.deepEqual(new Set(result.diagnostics.pool.map(row => row.policy_id)), new Set(['opus-heavy', 'claude-sonnet-medium']));
  assert.ok(!result.diagnostics.excluded.some(row => row.reason === 'priority_route_available'));
});
