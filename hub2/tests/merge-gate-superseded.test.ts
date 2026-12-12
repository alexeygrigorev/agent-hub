import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { mergeEvidenceShapeError, mergeGateAll } from '../src/merge-gate.ts';

const SHA = 'd4'.repeat(20), REPO = 'example-org/docs';
const fixture = (name: string) => JSON.parse(readFileSync(new URL(`./fixtures/${name}`, import.meta.url), 'utf8'));

test('the direct-main gate accepts evidence after older exact-head executions are omitted', () => {
  // Produced by host/tests/test_hub2_merge_check.py from hub2_merge_evidence.collect_direct over the
  // synthetic fixture: 63 check runs from 15 workflow runs, with 44 superseded checks.
  const e = fixture('merge-gate-direct-main-repeated-workflows.json');
  assert.equal(e.repository, REPO); assert.equal(e.merge_path, 'direct_main'); assert.equal(e.head_sha, SHA);
  assert.equal(mergeEvidenceShapeError(e), undefined);
  assert.equal(e.checks_superseded, 44);
  assert.deepEqual([e.checks_state, e.checks_total, e.checks_successful, e.checks_pending, e.checks_failed], ['success', 19, 19, 0, 0]);
  const r = mergeGateAll(true, [e], REPO, () => true, true);
  assert.deepEqual(r.problems, []); assert.equal(r.ok, true);
});

test('the superseded count never stands in for a green current execution', () => {
  const e = fixture('merge-gate-direct-main-repeated-workflows.json');
  for (const [name, over, needle] of [
    ['a red current check', { checks_state: 'failure', checks_failed: 1 }, 'green'],
    ['a pending current check', { checks_state: 'pending', checks_pending: 1 }, 'green'],
    ['a count the superseded executions were smuggled into', { checks_state: 'failure', checks_total: 63, checks_successful: 61, checks_failed: 2 }, 'green'],
  ] as const) {
    const r = mergeGateAll(true, [{ ...e, ...over }], REPO, () => true, true);
    assert.equal(r.ok, false, name); assert.ok(r.problems.some(p => p.includes(needle)), `${name}: ${r.problems}`);
  }
  // A direct-main observation of another repository must be cited in the intake, superseded runs or not.
  assert.equal(mergeGateAll(true, [e], 'org/project', () => false, true).ok, false);
});

test('checks_superseded is an optional non-negative integer on either evidence path', () => {
  const pr = fixture('merge-gate-direct-main-protected.json');
  const pull = { ...pr, merge_path: undefined, pr_url: 'https://github.com/org/project/pull/7', base_ref: 'main', merged_at: '2026-11-13T10:00:00Z', merge_commit_sha: 'b'.repeat(40) };
  for (const evidence of [pull, pr]) {
    assert.equal(mergeGateAll(true, [evidence], 'org/project', () => true, true).ok, true);
    assert.equal(mergeGateAll(true, [{ ...evidence, checks_superseded: 3 }], 'org/project', () => true, true).ok, true);
    for (const bad of [-1, 1.5, '2', true, null, {}, [], NaN, Infinity, Number.MAX_SAFE_INTEGER + 1] as const)
      assert.match(mergeEvidenceShapeError({ ...evidence, checks_superseded: bad }) ?? '', /checks_superseded must be a non-negative integer/, String(bad));
  }
});
