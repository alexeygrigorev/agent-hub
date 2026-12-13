import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  bucketEndReason,
  buildProjectFunnel,
  mergeProjectFunnels,
  parseFunnelOrder,
  parseFunnelSort,
  parseFunnelWindow,
  sortProjectFunnels,
  startToMergeSamples,
} from '../src/outcome-funnel';

const H = 3_600_000;

test('bucketEndReason maps the named funnel outcomes and passes slugs through', () => {
  assert.equal(bucketEndReason('completion_claimed'), 'completion_claimed');
  assert.equal(bucketEndReason('exit_without_completion_claim'), 'exit_without_completion_claim');
  assert.equal(bucketEndReason('native_deadline_exceeded'), 'deadline_exceeded');
  assert.equal(bucketEndReason('deadline_exceeded'), 'deadline_exceeded');
  assert.equal(bucketEndReason('launch_failed'), 'launch_failed');
  assert.equal(bucketEndReason('session_launch_failed'), 'launch_failed');
  assert.equal(bucketEndReason('launch_expired_unconfirmed'), 'launch_failed');
  assert.equal(bucketEndReason('blocked_waiting'), 'blocked_waiting');
  assert.equal(bucketEndReason('blocked_credentials'), 'blocked_credentials');
  assert.equal(bucketEndReason('native_exit_0'), 'native_exit_0');
  assert.equal(bucketEndReason('session_stop_confirmed'), 'session_stop_confirmed');
  assert.equal(bucketEndReason('unknown'), 'unknown');
  assert.equal(bucketEndReason(undefined), 'unknown');
});

test('funnel window/sort/order parsing', () => {
  assert.equal(parseFunnelWindow(null), '24h');
  assert.equal(parseFunnelWindow('7d'), '7d');
  assert.equal(parseFunnelWindow('bogus'), null);
  assert.equal(parseFunnelSort(null), 'sessions_started');
  assert.equal(parseFunnelSort('attempt_count'), 'sessions_started');
  assert.equal(parseFunnelSort('project'), 'project');
  assert.equal(parseFunnelSort('secret'), null);
  assert.equal(parseFunnelOrder(null), 'desc');
  assert.equal(parseFunnelOrder('asc'), 'asc');
  assert.equal(parseFunnelOrder('sideways'), null);
});

test('buildProjectFunnel buckets windowed ends and dedupes intakes', () => {
  const now = 1_800_000_000_000;
  const funnel = buildProjectFunnel({
    project: 'org/a',
    sagas: [
      { intake_id: 't1', session_id: 's1', created_at: now - 2 * H },
      { intake_id: 't2', session_id: 's2', created_at: now - 3 * H },
      { intake_id: 't3', session_id: 's3', created_at: now - 30 * H },
      { intake_id: 'future', session_id: 's9', created_at: now + H },
    ],
    completions: [
      { reason: 'completion_claimed', at: now - H },
      { reason: 'exit_without_completion_claim', at: now - 2 * H },
      { reason: 'native_deadline_exceeded', at: now - 29 * H },
      { reason: 'session_launch_failed', at: now - H },
      { reason: 'blocked_waiting', at: now - H },
      { reason: 'stale', at: now + H },
    ],
    recoveryExhausted: [
      { task_id: 't1', at: now - H },
      { task_id: 't1', at: now - H / 2 },
      { task_id: 'stale', at: now + H },
    ],
    merges: [
      { task_id: 't2', at: now - H },
      { task_id: 't2', at: now - H / 2 },
    ],
    starts: [
      { task_id: 't2', at: now - 3 * H },
      { task_id: 't2', at: now - 2 * H },
      { task_id: 't9', at: now - H },
    ],
    now,
  });
  assert.equal(funnel.project, 'org/a');
  assert.equal(funnel.sessions_started, 3);
  assert.deepEqual(funnel.ended_by_reason, {
    completion_claimed: 1,
    exit_without_completion_claim: 1,
    deadline_exceeded: 1,
    launch_failed: 1,
    blocked_waiting: 1,
  });
  assert.equal(funnel.intakes_recovery_exhausted, 1);
  assert.equal(funnel.intakes_merged, 1);
  // Earliest merge (now-H) minus earliest start (now-3H) = 2H.
  assert.deepEqual(funnel.start_to_merge_ms, { measured: 1, avg_ms: 2 * H, p50_ms: 2 * H, max_ms: 2 * H });
});

test('startToMergeSamples skips merges without a prior start', () => {
  const now = 1_800_000_000_000;
  assert.deepEqual(
    startToMergeSamples([{ task_id: 't1', at: now - H }], [], now),
    [],
  );
  assert.deepEqual(
    startToMergeSamples(
      [{ task_id: 't1', at: now - H }],
      [{ task_id: 't1', at: now - H / 2 }],
      now,
    ),
    [],
  );
  assert.deepEqual(
    startToMergeSamples(
      [{ task_id: 't1', at: now - H }, { task_id: 't2', at: now - 2 * H }],
      [{ task_id: 't1', at: now - 2 * H }, { task_id: 't2', at: now - 3 * H }],
      now,
    ).sort((a, b) => a - b),
    [H, H],
  );
});

test('mergeProjectFunnels sums counts and pools timing samples', () => {
  const totals = mergeProjectFunnels(
    [
      {
        project: 'org/a', sessions_started: 2, sessions_ended: 2,
        ended_by_reason: { completion_claimed: 1, launch_failed: 1 },
        intakes_recovery_exhausted: 1, intakes_merged: 1,
        start_to_merge_ms: { measured: 1, avg_ms: H, p50_ms: H, max_ms: H },
      },
      {
        project: 'org/b', sessions_started: 1, sessions_ended: 1,
        ended_by_reason: { completion_claimed: 1 },
        intakes_recovery_exhausted: 0, intakes_merged: 1,
        start_to_merge_ms: { measured: 1, avg_ms: 3 * H, p50_ms: 3 * H, max_ms: 3 * H },
      },
    ],
    [[H], [3 * H]],
  );
  assert.equal(totals.sessions_started, 3);
  assert.equal(totals.sessions_ended, 3);
  assert.deepEqual(totals.ended_by_reason, { completion_claimed: 2, launch_failed: 1 });
  assert.equal(totals.intakes_recovery_exhausted, 1);
  assert.equal(totals.intakes_merged, 2);
  assert.deepEqual(totals.start_to_merge_ms, { measured: 2, avg_ms: 2 * H, p50_ms: 2 * H, max_ms: 3 * H });
});

test('mergeProjectFunnels with no samples reports null timing', () => {
  const totals = mergeProjectFunnels([], []);
  assert.deepEqual(totals.start_to_merge_ms, { measured: 0, avg_ms: null, p50_ms: null, max_ms: null });
  assert.deepEqual(totals.ended_by_reason, {});
});

test('sortProjectFunnels orders by the requested field with project tiebreak', () => {
  const rows = [
    { project: 'org/b', sessions_started: 1, sessions_ended: 0, ended_by_reason: {}, intakes_recovery_exhausted: 0, intakes_merged: 0, start_to_merge_ms: { measured: 0, avg_ms: null, p50_ms: null, max_ms: null } },
    { project: 'org/a', sessions_started: 1, sessions_ended: 0, ended_by_reason: {}, intakes_recovery_exhausted: 0, intakes_merged: 0, start_to_merge_ms: { measured: 0, avg_ms: null, p50_ms: null, max_ms: null } },
    { project: 'org/c', sessions_started: 5, sessions_ended: 0, ended_by_reason: {}, intakes_recovery_exhausted: 0, intakes_merged: 0, start_to_merge_ms: { measured: 0, avg_ms: null, p50_ms: null, max_ms: null } },
  ];
  assert.deepEqual(sortProjectFunnels(rows, 'sessions_started', 'desc').map(r => r.project), ['org/c', 'org/a', 'org/b']);
  assert.deepEqual(sortProjectFunnels(rows, 'project', 'asc').map(r => r.project), ['org/a', 'org/b', 'org/c']);
});
