import { test } from 'node:test';
import assert from 'node:assert/strict';
import { buildRoutingPool } from '../src/model-picker.ts';

// Intake 2699b8d7: DESKTOP-FP4OP26 interactive claude launches exited 1 after ~40 s and were
// re-picked. A launch quarantine is scoped to engine AND mode: it stops interactive placement
// there while headless starts on the same host (which succeed) keep working, and it lapses.
const candidates = [
  { id: 'claude-sonnet-medium', engine: 'claude', model: 'sonnet', effort: 'medium', account_id: 'claude', weight: 1, capabilities: [], enabled: true },
  { id: 'codex-sol-medium', engine: 'codex', model: 'gpt-6.1-sol', effort: 'medium', account_id: 'codex', weight: 1, capabilities: [], enabled: true },
];

function snapshot(unhealthy: unknown[]) {
  const now = Date.now();
  return {
    policy: { version: 1, candidates },
    observed_at: now,
    accounts: new Map(['claude', 'codex'].map(id => [id, { account: { enabled: true }, credential_usable: true, hosts: ['h1'],
      fresh: true, quota: { remaining: 80, captured_at: now, valid_until: now + 900000 } }])),
    machines: new Map([['h1', { connected: true, engines: ['claude', 'codex'],
      capabilities: ['headless', 'interactive', 'effort'], unhealthy_engines: unhealthy as any }]]),
  } as any;
}
const engines = (result: ReturnType<typeof buildRoutingPool>) => result.diagnostics.pool.map(row => row.policy_id).sort();
const failure = (until: number, mode?: 'interactive' | 'headless') => ({
  engine: 'claude', ...(mode ? { mode } : {}), reason: 'native_exit_1', session_id: 's', failed_at: Date.now(), until,
});

test('an interactive launch quarantine drops that engine for interactive picks only', () => {
  const held = snapshot([failure(Date.now() + 60_000, 'interactive')]);
  assert.deepEqual(engines(buildRoutingPool(held, { interactive: true })), ['codex-sol-medium'], 'interactive routes around the quarantined engine');
  assert.deepEqual(engines(buildRoutingPool(held, { interactive: false })), ['claude-sonnet-medium', 'codex-sol-medium'], 'headless on the same host is untouched');
});

test('a headless quarantine does not hold interactive picks, and a legacy entry holds both modes', () => {
  const held = snapshot([failure(Date.now() + 60_000, 'headless')]);
  assert.deepEqual(engines(buildRoutingPool(held, { interactive: false })), ['codex-sol-medium']);
  assert.deepEqual(engines(buildRoutingPool(held, { interactive: true })), ['claude-sonnet-medium', 'codex-sol-medium']);
  const legacy = snapshot([failure(Date.now() + 60_000)]);
  assert.deepEqual(engines(buildRoutingPool(legacy, { interactive: true })), ['codex-sol-medium']);
  assert.deepEqual(engines(buildRoutingPool(legacy, { interactive: false })), ['codex-sol-medium']);
});

test('a lapsed quarantine restores the engine (the next placement is the canary) and never refuses', () => {
  const lapsed = snapshot([failure(Date.now() - 1, 'interactive')]);
  assert.deepEqual(engines(buildRoutingPool(lapsed, { interactive: true })), ['claude-sonnet-medium', 'codex-sol-medium']);
  const only = snapshot([failure(Date.now() + 60_000, 'interactive')]);
  only.policy = { version: 1, candidates: [candidates[0]] };
  const result = buildRoutingPool(only, { interactive: true });
  assert.deepEqual(engines(result), ['claude-sonnet-medium'], 'nothing else left: narrowed with an advisory, not refused');
  assert(result.diagnostics.advisories?.some(row => row.reason === 'engine_unhealthy'));
});
