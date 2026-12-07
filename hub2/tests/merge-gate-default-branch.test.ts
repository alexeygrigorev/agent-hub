import test from 'node:test';
import assert from 'node:assert/strict';
import { evidenceDefaultBranch, mergeEvidenceError, mergeGate, mergeGateAll } from '../src/merge-gate.ts';

const SHA = 'a'.repeat(40), MERGE = 'b'.repeat(40), HEAD = 'c'.repeat(40);
const pr = (over: Record<string, unknown> = {}) => ({
  kind: 'merge_gate', repository: 'org/app', checked_at: '2026-12-01T00:00:00Z',
  pr_url: 'https://github.com/org/app/pull/1', base_ref: 'main', merged_at: '2026-12-01T00:00:00Z',
  head_sha: SHA, checks_head_sha: SHA, checks_state: 'success',
  checks_total: 2, checks_successful: 2, checks_pending: 0, checks_failed: 0,
  merge_commit_sha: MERGE, main_head_sha: HEAD, merge_commit_in_main: true, ...over });
const direct = (over: Record<string, unknown> = {}) => ({
  kind: 'merge_gate', merge_path: 'direct_main', repository: 'org/app', checked_at: '2026-12-01T00:00:00Z',
  base_ref: 'main', default_branch: 'main', merged_at: '2026-12-01T00:00:00Z', head_sha: SHA, checks_head_sha: SHA,
  checks_state: 'success', checks_total: 2, checks_successful: 2, checks_pending: 0, checks_failed: 0,
  merge_commit_sha: SHA, main_head_sha: HEAD, default_head_sha: HEAD, merge_commit_in_main: true,
  main_protected: false, ...over });

test('evidenceDefaultBranch reads the resolved default, empty for legacy evidence', () => {
  assert.equal(evidenceDefaultBranch({ default_branch: 'master' }), 'master');
  assert.equal(evidenceDefaultBranch({ default_branch: 'production' }), 'production');
  assert.equal(evidenceDefaultBranch({}), '');
  assert.equal(evidenceDefaultBranch({ default_branch: 'evil;rm' }), '');
});

for (const def of ['main', 'master', 'production']) test(`PR merged to the ${def} default passes`, () => {
  const e = pr({ base_ref: def, default_branch: def, default_head_sha: HEAD });
  assert.equal(mergeEvidenceError(e), undefined);
  const r = mergeGate(true, e, 'org/app');
  assert.deepEqual(r.problems, []); assert.equal(r.ok, true);
});

test('legacy evidence without default_branch keeps the main/master rule', () => {
  assert.equal(mergeEvidenceError(pr()), undefined);
  assert.ok(mergeGate(true, pr(), 'org/app').ok);
  assert.ok(mergeGate(true, pr({ base_ref: 'master' }), 'org/app').ok);
  assert.equal(mergeEvidenceError(pr({ base_ref: 'release' })), 'pull request base_ref must be main or master');
});

test('a PR against the wrong branch fails naming the resolved default', () => {
  const e = pr({ base_ref: 'main', default_branch: 'master', default_head_sha: HEAD });
  assert.equal(mergeEvidenceError(e), 'pull request base_ref must be master');
  const r = mergeGate(true, e, 'org/app');
  assert.equal(r.ok, false);
  assert.ok(r.problems.some(p => p.includes('not master')), r.problems.join('|'));
});

test('custom default: ancestry problems name that branch', () => {
  const r = mergeGate(true, pr({ base_ref: 'production', default_branch: 'production', merge_commit_in_main: false }), 'org/app');
  assert.equal(r.ok, false);
  assert.ok(r.problems.some(p => p.includes('origin/production')), r.problems.join('|'));
  const missing = mergeGate(true, pr({ base_ref: 'production', default_branch: 'production', main_head_sha: 'zz' }), 'org/app');
  assert.ok(missing.problems.some(p => p.includes('origin/production') && p.includes('head SHA')), missing.problems.join('|'));
});

test('invalid default_branch is rejected', () => {
  assert.equal(mergeEvidenceError(pr({ base_ref: 'main', default_branch: 'evil;rm' })), 'default_branch must be a branch name');
  const bad = mergeGate(true, pr({ base_ref: 'main', default_branch: 'evil;rm' }), 'org/app');
  assert.equal(bad.ok, false);
  assert.ok(bad.problems.some(p => p.includes('default branch is unknown')), bad.problems.join('|'));
});

test('direct pushes to master and custom defaults pass; problems name the branch', () => {
  assert.ok(mergeGate(true, direct({ base_ref: 'master', default_branch: 'master' }), 'org/app', () => true, true).ok);
  assert.ok(mergeGate(true, direct({ base_ref: 'production', default_branch: 'production' }), 'org/app', () => true, true).ok);
  const wrong = mergeGateAll(true, [direct({ base_ref: 'main', default_branch: 'master' })], 'org/app', () => true, true);
  assert.equal(wrong.ok, false); assert.ok(wrong.problems.join('|').includes('not master'));
  const unmerged = mergeGateAll(true, [direct({ merge_commit_in_main: false })], 'org/app', () => true, true);
  assert.ok(unmerged.problems.join('|').includes('origin/main'));
});
