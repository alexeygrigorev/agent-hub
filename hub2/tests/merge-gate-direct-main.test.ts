import test from 'node:test';
import assert from 'node:assert/strict';
import { directMainAllowed, mergeGateAll } from '../src/merge-gate.ts';

const SHA = 'a'.repeat(40), MAIN = 'b'.repeat(40);
const direct = (over: Record<string, unknown> = {}) => ({
  kind: 'merge_gate', merge_path: 'direct_main', repository: 'org/app', checked_at: '2026-12-01T00:00:00Z',
  base_ref: 'main', merged_at: '2026-12-01T00:00:00Z', head_sha: SHA, checks_head_sha: SHA, checks_state: 'success',
  checks_total: 2, checks_successful: 2, checks_pending: 0, checks_failed: 0, merge_commit_sha: SHA,
  main_head_sha: MAIN, merge_commit_in_main: true, main_protected: false, ...over });

test('direct-main brief detection reads only explicit orders', () => {
  assert.ok(directMainAllowed('t', 'The owner orders straight-to-main pushes with no PR', []));
  assert.ok(directMainAllowed('t', 'x', ['commit direct-main on bots-management']));
  assert.ok(!directMainAllowed('Fix gate', 'Merge through a PR', ['tests green']));
  assert.ok(!directMainAllowed('t', 'x', ['Merge by PR. Do not push directly to main.']));
  assert.ok(!directMainAllowed('t', 'Never commit straight to main', []));
  assert.ok(!directMainAllowed('t', 'Direct pushes to main are forbidden', []));
  assert.ok(directMainAllowed('t', 'Merge by PR is skipped. Push directly to main, no PR.', []));
});

test('allowed: exact SHA in unprotected main with green exact-SHA checks, no PR', () => {
  const r = mergeGateAll(true, [direct()], 'org/app', () => true, true);
  assert.deepEqual(r.problems, []); assert.equal(r.ok, true);
});

for (const [name, over, allowed, needle] of [
  ['intake does not order direct main', {}, false, 'not allowed'],
  ['main protected', { main_protected: true }, true, 'protected'],
  ['protection unknown', { main_protected: undefined }, true, 'protected'],
  ['red checks', { checks_state: 'failure', checks_failed: 1, checks_successful: 1 }, true, 'green'],
  ['no checks at all', { checks_state: 'none', checks_total: 0, checks_successful: 0 }, true, 'green'],
  ['checks for another sha', { checks_head_sha: 'c'.repeat(40) }, true, 'exact pushed SHA'],
  ['sha not in main', { merge_commit_in_main: false }, true, 'origin/main'],
  ['commit differs from sha', { merge_commit_sha: 'c'.repeat(40) }, true, 'not the pushed SHA'],
  ['observation error', { observation_error: 'boom' }, true, 'boom'],
] as const) test(`denied: ${name}`, () => {
  const r = mergeGateAll(true, [direct(over as Record<string, unknown>)], 'org/app', () => true, allowed);
  assert.equal(r.ok, false); assert.ok(r.problems.join('|').includes(needle), r.problems.join('|'));
});

test('foreign repository direct commit must be cited', () => {
  const r = mergeGateAll(true, [direct({ repository: 'org/site' })], 'org/app', () => false, true);
  assert.equal(r.ok, false);
  assert.equal(mergeGateAll(true, [direct({ repository: 'org/site' })], 'org/app', () => true, true).ok, true);
});

test('PR evidence is unchanged and a missing PR still blocks', () => {
  const noPr = { kind: 'merge_gate', repository: 'org/app', checked_at: '2026-12-01T00:00:00Z', observation_error: 'no pull request' };
  assert.equal(mergeGateAll(true, [noPr], 'org/app', () => true, true).ok, false);
});

test('a later "no PR" re-check never supersedes direct exact-SHA evidence on a direct-main intake', () => {
  const noPr = { kind: 'merge_gate', repository: 'org/app', checked_at: '2026-12-02T00:00:00Z', observation_error: 'no pull request of org/app is cited in the intake' };
  const r = mergeGateAll(true, [noPr, direct()], 'org/app', () => true, true);
  assert.deepEqual(r.problems, []); assert.equal(r.ok, true);
  // Not ordered direct-to-main: the newer "no PR" observation still blocks.
  assert.equal(mergeGateAll(true, [noPr, direct()], 'org/app', () => true, false).ok, false);
  // A newer red direct re-observation of the same repository still blocks.
  assert.equal(mergeGateAll(true, [noPr, direct({ merge_commit_in_main: false }), direct()], 'org/app', () => true, true).ok, false);
});
