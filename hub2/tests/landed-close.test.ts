import test from 'node:test';
import assert from 'node:assert/strict';
import {
  commitMessageForEvidence, findTrailerCommit, githubClient, hubGitHubToken, observeLandedCommit,
  readSweepMarker, suiteOwners, sweepDue, tallyChecks, LANDED_SWEEP_MIN_INTERVAL_MS,
  type CheckRun, type GitHubClient, type WorkflowRun,
} from '../src/landed-close.ts';
import { mergeEvidenceShapeError, mergeGateAll } from '../src/merge-gate.ts';

const SHA = 'a'.repeat(40), MAIN = 'b'.repeat(40), OLD = 'c'.repeat(40);

const run = (over: Record<string, unknown> = {}): CheckRun => ({
  id: 1, name: 'checks', status: 'completed', conclusion: 'success',
  started_at: '2026-12-01T00:00:00Z', completed_at: '2026-12-01T00:01:00Z',
  app: { id: 100 }, check_suite: { id: 10 }, ...over,
});
const wf = (over: Record<string, unknown> = {}): WorkflowRun => ({
  id: 50, check_suite_id: 10, head_sha: SHA, workflow_id: 7,
  event: 'push', head_branch: 'main', created_at: '2026-12-01T00:00:00Z',
  display_title: 'hub2', ...over,
});

test('all-green check runs tally to success', () => {
  const t = tallyChecks(SHA, [run(), run({ id: 2, name: 'deploy' })], [], 'success', [wf()]);
  assert.equal(t.checks_state, 'success');
  assert.deepEqual([t.checks_total, t.checks_successful, t.checks_pending, t.checks_failed],
    [2, 2, 0, 0]);
});

test('skipped and neutral conclusions count as successful but need a strict success', () => {
  const t = tallyChecks(SHA,
    [run({ id: 2, name: 'rollback', conclusion: 'skipped' })],
    [], 'success', [wf(), wf({ id: 51, check_suite_id: 11 })]);
  assert.equal(t.checks_successful, 1);
  assert.notEqual(t.checks_state, 'success');
});

test('pending execution blocks success', () => {
  const t = tallyChecks(SHA,
    [run(), run({ id: 2, name: 'deploy', status: 'in_progress', conclusion: null })],
    [], 'pending', [wf()]);
  assert.equal(t.checks_state, 'pending');
  assert.equal(t.checks_pending, 1);
});

test('failed execution fails the tally', () => {
  const t = tallyChecks(SHA, [run({ conclusion: 'failure' })], [], 'failure', [wf()]);
  assert.equal(t.checks_state, 'failure');
  assert.equal(t.checks_failed, 1);
});

test('a later completed rerun supersedes an older red execution', () => {
  const oldRun = run({ id: 1, conclusion: 'failure', completed_at: '2026-12-01T00:01:00Z' });
  const newRun = run({
    id: 2, check_suite: { id: 11 }, conclusion: 'success', started_at: '2026-12-01T00:02:00Z',
    completed_at: '2026-12-01T00:03:00Z',
  });
  const oldWf = wf({ id: 50, check_suite_id: 10, created_at: '2026-12-01T00:00:00Z' });
  const newWf = wf({ id: 51, check_suite_id: 11, created_at: '2026-12-01T00:02:00Z' });
  const t = tallyChecks(SHA, [oldRun, newRun], [], 'success', [oldWf, newWf]);
  assert.equal(t.checks_state, 'success');
  assert.equal(t.checks_superseded, 1);
  assert.deepEqual([t.checks_total, t.checks_successful, t.checks_failed], [1, 1, 0]);
});

test('a later workflow_dispatch success supersedes a push failure on the same SHA (ac111817)', () => {
  const oldRun = run({ id: 1, name: 'deploy', conclusion: 'failure', completed_at: '2026-12-13T00:48:37Z' });
  const newRun = run({
    id: 2, name: 'deploy', check_suite: { id: 11 }, conclusion: 'success',
    started_at: '2026-12-13T01:03:39Z', completed_at: '2026-12-13T01:06:11Z',
  });
  const push = wf({ id: 49046574897, check_suite_id: 10, event: 'push', created_at: '2026-12-13T00:36:36Z' });
  const dispatch = wf({ id: 49048321853, check_suite_id: 11, event: 'workflow_dispatch', created_at: '2026-12-13T00:56:00Z' });
  const t = tallyChecks(SHA, [oldRun, newRun], [], 'success', [push, dispatch]);
  assert.equal(t.checks_state, 'success');
  assert.equal(t.checks_superseded, 1);
  assert.deepEqual([t.checks_total, t.checks_successful, t.checks_failed], [1, 1, 0]);
});

test('same-run duplicate check names all count (no silent drop)', () => {
  const dupe = (id: number) => run({ id, name: 'matrix' });
  const t = tallyChecks(SHA, [dupe(1), dupe(2)], [], 'success', [wf()]);
  assert.equal(t.checks_total, 2);
  assert.equal(t.checks_superseded, 0);
});

test('checks from an unknown suite always count', () => {
  const t = tallyChecks(SHA, [run({ check_suite: { id: 999 } })], [], 'success', [wf()]);
  assert.equal(t.checks_total, 1);
  assert.equal(t.checks_state, 'success');
});

test('legacy statuses count alongside check runs', () => {
  const t = tallyChecks(SHA, [run()], [{ state: 'success' }], 'success', [wf()]);
  assert.equal(t.checks_successful, 2);
  assert.equal(t.checks_state, 'success');
  const red = tallyChecks(SHA, [run()], [{ state: 'failure' }], 'failure', [wf()]);
  assert.equal(red.checks_state, 'failure');
  assert.equal(red.checks_failed, 1);
});

test('suite shared by two runs maps to nothing usable', () => {
  const owners = suiteOwners(SHA, [wf({ id: 50 }), wf({ id: 51, check_suite_id: 10 })]);
  assert.equal(owners.get(10), null);
});

test('workflow runs for another SHA are ignored', () => {
  const owners = suiteOwners(SHA, [wf({ head_sha: OLD })]);
  assert.equal(owners.size, 0);
});

test('trailer discovery matches Hub-Task, Closes and bare UUID forms', () => {
  const id = '77c4d069-318c-45c5-86bb-4c9605cd4a4a';
  const commits = [
    { sha: OLD, message: 'unrelated work' },
    { sha: SHA, message: `fix: a thing\n\nHub-Task: ${id}` },
  ];
  assert.equal(findTrailerCommit(commits, id)?.sha, SHA);
  assert.equal(findTrailerCommit([{ sha: SHA, message: `x\n\nCloses hub:${id}` }], id)?.sha, SHA);
  assert.equal(findTrailerCommit([{ sha: SHA, message: `x ${id} y` }], id)?.sha, SHA);
  assert.equal(findTrailerCommit([{ sha: SHA, message: `x HUB-TASK: ${id.toUpperCase()}` }], id)?.sha, SHA);
  assert.equal(findTrailerCommit([{ sha: SHA, message: 'nothing here' }], id), undefined);
});

test('commit message truncation keeps trailer lines within the bound', () => {
  const short = 'fix: one line\n\nHub-Task: 77c4d069-318c-45c5-86bb-4c9605cd4a4a';
  assert.equal(commitMessageForEvidence(short), short);
  const long = 'x'.repeat(2000) + '\n\nHub-Task: 77c4d069-318c-45c5-86bb-4c9605cd4a4a';
  const cut = commitMessageForEvidence(long);
  assert.ok(cut.length <= 1000);
  assert.ok(cut.includes('Hub-Task: 77c4d069-318c-45c5-86bb-4c9605cd4a4a'));
});

test('sweep markers parse and throttle', () => {
  assert.equal(readSweepMarker(null), undefined);
  assert.equal(readSweepMarker('not json'), undefined);
  const at = Date.now();
  const marker = readSweepMarker(JSON.stringify({ landed_sweep: { at, result: 'checks_not_green' } }));
  assert.equal(marker?.result, 'checks_not_green');
  assert.equal(sweepDue(undefined, at), true);
  assert.equal(sweepDue(marker, at), false);
  assert.equal(sweepDue(marker, at + LANDED_SWEEP_MIN_INTERVAL_MS), true);
});

const ID = '77c4d069-318c-45c5-86bb-4c9605cd4a4a';

function mockGh(over: Partial<GitHubClient> = {}): GitHubClient {
  const message = `fix(hub2): sweep\n\nHub-Task: ${ID}`;
  const base: GitHubClient = {
    repoDefaultBranch: async () => ({ branch: 'main' }),
    recentCommits: async () => ({ commits: [{ sha: SHA, message, date: '2026-12-12T00:00:00Z' }] }),
    searchCommits: async () => ({ commits: [{ sha: SHA, message }] }),
    commit: async () => ({ sha: SHA, message, date: '2026-12-12T00:00:00Z' }),
    branchHead: async () => ({ sha: MAIN, protectionKnown: true, isProtected: true }),
    compare: async () => ({ status: 'identical' }),
    checkRuns: async () => ({ runs: [run()], statuses: [], combinedState: 'success' }),
    workflowRuns: async () => ({ runs: [wf()] }),
  };
  return { ...base, ...over };
}

test('green trailer-cited commit yields gate-passing direct evidence', async () => {
  const { evidence, marker } = await observeLandedCommit(mockGh(), 'org/app', ID, [], true);
  assert.equal(marker.result, 'accepted');
  assert.equal(marker.sha, SHA);
  assert.ok(evidence);
  assert.equal(mergeEvidenceShapeError(evidence), undefined);
  const gate = mergeGateAll(true, [evidence], 'org/app', () => true, true);
  assert.deepEqual(gate.problems, []);
  assert.equal(gate.ok, true);
});

test('red checks stay quiet (no evidence journaled)', async () => {
  const gh = mockGh({ checkRuns: async () => ({ runs: [run({ conclusion: 'failure' })], statuses: [], combinedState: 'failure' }) });
  const { evidence, marker } = await observeLandedCommit(gh, 'org/app', ID, [], true);
  assert.equal(evidence, undefined);
  assert.equal(marker.result, 'checks_not_green');
  assert.equal(marker.sha, SHA);
});

test('commit outside main stays quiet', async () => {
  const gh = mockGh({ compare: async () => ({ status: 'diverged' }) });
  const { evidence, marker } = await observeLandedCommit(gh, 'org/app', ID, [], true);
  assert.equal(evidence, undefined);
  assert.equal(marker.result, 'checks_not_green');
});

test('no citing commit is reported without evidence', async () => {
  const gh = mockGh({
    searchCommits: async () => ({ commits: [] }),
    recentCommits: async () => ({ commits: [{ sha: OLD, message: 'unrelated' }] }),
  });
  const { evidence, marker } = await observeLandedCommit(gh, 'org/app', ID, [], true);
  assert.equal(evidence, undefined);
  assert.equal(marker.result, 'no_commit');
});

test('rate limiting fails closed with a rate_limited marker', async () => {
  const gh = mockGh({ checkRuns: async () => ({ rateLimited: true, error: 'limited', runs: [], statuses: [] }) });
  const { evidence, marker } = await observeLandedCommit(gh, 'org/app', ID, [], true);
  assert.equal(evidence, undefined);
  assert.equal(marker.result, 'rate_limited');
});

test('known SHAs are re-observed even without a trailer in the message', async () => {
  const gh = mockGh({
    searchCommits: async () => ({ commits: [] }),
    recentCommits: async () => ({ commits: [{ sha: OLD, message: 'unrelated' }] }),
    commit: async () => ({ sha: SHA, message: 'no trailer here', date: '2026-12-12T00:00:00Z' }),
  });
  const { evidence, marker } = await observeLandedCommit(gh, 'org/app', ID, [SHA], true);
  assert.equal(marker.result, 'accepted');
  assert.ok(evidence);
});

test('hubGitHubToken reads the environment', () => {
  const token = hubGitHubToken();
  assert.ok(token === undefined || (typeof token === 'string' && token.length > 0));
  void githubClient;
});
