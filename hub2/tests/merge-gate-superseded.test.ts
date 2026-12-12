import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { mergeEvidenceShapeError, mergeGateAll } from '../src/merge-gate.ts';

const SHA = '18aecfa5138920c8b67c0a58cf430cedb502228c', WIKI = 'DataTalksClub/website';
const fixture = (name: string) => JSON.parse(readFileSync(new URL(`./fixtures/${name}`, import.meta.url), 'utf8'));

test('exact-head Wiki runs: superseded executions left out, the evidence passes the direct-main gate', () => {
  // Produced by host/tests/test_hub2_merge_check.py from hub2_merge_evidence.collect_direct over the
  // captured exact-head runs (host/tests/fixtures/merge-check-website-18aecfa5.json): 63 check runs
  // of 15 workflow runs, 44 older executions superseded, the two obsolete podwiki jobs among them.
  const e = fixture('merge-gate-direct-main-website-superseded.json');
  assert.equal(e.repository, WIKI); assert.equal(e.merge_path, 'direct_main'); assert.equal(e.head_sha, SHA);
  assert.equal(mergeEvidenceShapeError(e), undefined);
  assert.equal(e.checks_superseded, 44);
  assert.deepEqual([e.checks_state, e.checks_total, e.checks_successful, e.checks_pending, e.checks_failed], ['success', 19, 19, 0, 0]);
  const r = mergeGateAll(true, [e], WIKI, () => true, true);
  assert.deepEqual(r.problems, []); assert.equal(r.ok, true);
});

test('the superseded count never stands in for a green current execution', () => {
  const e = fixture('merge-gate-direct-main-website-superseded.json');
  for (const [name, over, needle] of [
    ['a red current check', { checks_state: 'failure', checks_failed: 1 }, 'green'],
    ['a pending current check', { checks_state: 'pending', checks_pending: 1 }, 'green'],
    ['a count the superseded executions were smuggled into', { checks_state: 'failure', checks_total: 63, checks_successful: 61, checks_failed: 2 }, 'green'],
  ] as const) {
    const r = mergeGateAll(true, [{ ...e, ...over }], WIKI, () => true, true);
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
    for (const bad of [-1, 1.5, '2', true, Number.MAX_SAFE_INTEGER + 1])
      assert.match(mergeEvidenceShapeError({ ...evidence, checks_superseded: bad }) ?? '', /checks_superseded must be a non-negative integer/, String(bad));
  }
});
