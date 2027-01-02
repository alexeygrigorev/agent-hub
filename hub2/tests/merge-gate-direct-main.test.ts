import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { commitCitesIntake, directMainAllowed, directMainDefaultAllowed, intakeIdsFromText, isNoBranchRepo, mergeEvidenceError, mergeGateAll, prOnlyOrdered, readOnlyBrief } from '../src/merge-gate.ts';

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

// ff6ba8d3 (t4013u): GitHub's `protected` flag is not a condition. A protected
// main can still admit our identity's push; the exact SHA in origin/main proves it.
for (const [name, over] of [
  ['protected main', { main_protected: true }],
  ['protection not reported', { main_protected: undefined }],
  ['protected custom default branch', { main_protected: true, default_branch: 'trunk', base_ref: 'trunk' }],
] as const) test(`allowed: ${name} + direct-main ordered + green + ancestor`, () => {
  const r = mergeGateAll(true, [direct(over as Record<string, unknown>)], 'org/app', () => true, true);
  assert.deepEqual(r.problems, []); assert.equal(r.ok, true);
  assert.equal(mergeEvidenceError(direct(over as Record<string, unknown>)), undefined);
});

test('allowed: the CLI collector\'s exact evidence for a protected main (shared fixture)', () => {
  // Written by host/tests/test_hub2_merge_check.py from hub2_merge_evidence.collect_direct.
  const e = JSON.parse(readFileSync(new URL('./fixtures/merge-gate-direct-main-protected.json', import.meta.url), 'utf8'));
  assert.equal(e.main_protected, true);
  const r = mergeGateAll(true, [e], 'org/project', () => true, true);
  assert.deepEqual(r.problems, []); assert.equal(r.ok, true);
  assert.equal(mergeGateAll(true, [e], 'org/project', () => true, false).ok, false);
  assert.equal(mergeGateAll(true, [{ ...e, checks_state: 'pending', checks_pending: 1, checks_successful: 0 }], 'org/project', () => true, true).ok, false);
});

test('allowed: protected main through the server path (directMainAllowed from the brief)', () => {
  const allowed = directMainAllowed('Fix gate', 'Alexey t4013u: push straight to main, no PRs.', []);
  const r = mergeGateAll(true, [direct({ main_protected: true })], 'org/app', () => true, allowed);
  assert.equal(allowed, true); assert.deepEqual(r.problems, []); assert.equal(r.ok, true);
});

for (const [name, over, allowed, needle] of [
  ['intake explicitly requests a PR', {}, false, 'explicitly orders'],
  ['protected main, intake explicitly requests a PR', { main_protected: true }, false, 'explicitly orders'],
  ['red checks', { checks_state: 'failure', checks_failed: 1, checks_successful: 1 }, true, 'green'],
  ['protected main, red checks', { main_protected: true, checks_state: 'failure', checks_failed: 1, checks_successful: 1 }, true, 'green'],
  ['pending checks', { checks_state: 'pending', checks_pending: 1, checks_successful: 1 }, true, 'green'],
  ['protected main, pending checks', { main_protected: true, checks_state: 'pending', checks_pending: 1, checks_successful: 1 }, true, 'green'],
  ['checks unknown', { checks_state: 'unknown', checks_total: 0, checks_successful: 0 }, true, 'green'],
  ['protected main, sha not in main', { main_protected: true, merge_commit_in_main: false }, true, 'origin/main'],
  ['protected main, observation error', { main_protected: true, observation_error: 'main of org/app could not be read' }, true, 'could not be read'],
  ['protected main, base is not the default branch', { main_protected: true, base_ref: 'feature' }, true, 'base is not'],
  ['protected main, sha missing', { main_protected: true, head_sha: '' }, true, 'full commit SHA'],
  ['no CI on a protected main', { main_protected: true, checks_state: 'none', checks_total: 0, checks_successful: 0 }, true, 'green'],
  ['no CI, protection not reported', { main_protected: undefined, checks_state: 'none', checks_total: 0, checks_successful: 0 }, true, 'green'],
  ['zero checks in a repository with workflows', { checks_state: 'failure', checks_total: 0, checks_successful: 0 }, true, 'green'],
  ['no CI but sha not in main', { checks_state: 'none', checks_total: 0, checks_successful: 0, merge_commit_in_main: false }, true, 'origin/main'],
  ['checks for another sha', { checks_head_sha: 'c'.repeat(40) }, true, 'exact pushed SHA'],
  ['sha not in main', { merge_commit_in_main: false }, true, 'origin/main'],
  ['commit differs from sha', { merge_commit_sha: 'c'.repeat(40) }, true, 'not the pushed SHA'],
  ['observation error', { observation_error: 'boom' }, true, 'boom'],
] as const) test(`denied: ${name}`, () => {
  const r = mergeGateAll(true, [direct(over as Record<string, unknown>)], 'org/app', () => true, allowed);
  assert.equal(r.ok, false); assert.ok(r.problems.join('|').includes(needle), r.problems.join('|'));
});

test('allowed: unprotected main of a repository without CI (zero checks)', () => {
  const e = direct({ checks_state: 'none', checks_total: 0, checks_successful: 0 });
  const r = mergeGateAll(true, [e], 'org/app', () => true, true);
  assert.deepEqual(r.problems, []); assert.equal(r.ok, true);
  assert.equal(mergeEvidenceError(e), undefined);
});

test('foreign repository direct commit must be cited', () => {
  const r = mergeGateAll(true, [direct({ repository: 'org/site' })], 'org/app', () => false, true);
  assert.equal(r.ok, false);
  assert.equal(mergeGateAll(true, [direct({ repository: 'org/site' })], 'org/app', () => true, true).ok, true);
});

test('da174cbb: a cited, verified cross-repo SHA corrects an earlier failed lookup in the intake project', () => {
  const site = 'DataTalksClub/website', content = 'DataTalksClub/content';
  const wrong = direct({repository: site, merge_commit_sha: '', checks_head_sha: '', checks_state: 'unknown',
    checks_total: 0, checks_successful: 0, merge_commit_in_main: false, merged_at: null,
    observation_error: `commit ${SHA} of ${site} could not be read`});
  const right = direct({repository: content});
  const gate = (records: unknown[]) => mergeGateAll(true, records, site, value => value === SHA);
  const corrected = gate([right, wrong]);
  assert.equal(corrected.ok, true, corrected.problems.join('|'));
  assert.equal(corrected.evidence?.repository, content);
  assert.equal(gate([wrong, right]).ok, false, 'a newer failure still blocks');
  assert.equal(gate([right, {...wrong, head_sha: MAIN}]).ok, false, 'another SHA is independent');
  assert.equal(mergeGateAll(true, [right, wrong], site, () => false).ok, false);
  assert.equal(mergeGateAll(true, [right, wrong], site, () => true, false).ok, false);
  assert.equal(gate([{...right, merge_commit_in_main: false}, wrong]).ok, false);
  const red = direct({repository: site, checks_state: 'failure', checks_failed: 1, checks_successful: 1});
  assert.equal(gate([right, red]).ok, false, 'real red checks in another repository still block');
  assert.equal(gate([right, wrong, red]).ok, false, 'a transient read failure must not hide a known commit');
  assert.equal(gate([right, wrong, {...red, repository: 'org/third'}]).ok, false);
});

test('PR evidence is unchanged and a missing PR still blocks', () => {
  const noPr = { kind: 'merge_gate', repository: 'org/app', checked_at: '2026-12-01T00:00:00Z', observation_error: 'no pull request' };
  assert.equal(mergeGateAll(true, [noPr], 'org/app', () => true, true).ok, false);
});

test('direct-to-main is the default: silent briefs allow it, explicit PR orders deny it', () => {
  // Silent briefs: no PR ordered, no direct order either -> default allow.
  assert.equal(prOnlyOrdered('Fix gate', 'Fix the bug and verify.', ['tests green']), false);
  assert.equal(directMainDefaultAllowed('Fix gate', 'Fix the bug and verify.', ['tests green']), true);
  // Explicit PR orders deny the default.
  assert.equal(prOnlyOrdered('Fix gate', 'Merge through a PR', ['tests green']), true);
  assert.equal(directMainDefaultAllowed('Fix gate', 'Merge through a PR', ['tests green']), false);
  assert.equal(prOnlyOrdered('t', 'x', ['Merge by PR.']), true);
  assert.equal(prOnlyOrdered('t', 'Do not push directly to main.', []), true);
  assert.equal(prOnlyOrdered('t', 'Direct pushes to main are forbidden', []), true);
  assert.equal(prOnlyOrdered('t', 'use gh pr merge after green CI', []), true);
  // An explicit direct-push order wins over nothing; a PR order elsewhere still denies.
  assert.equal(directMainDefaultAllowed('t', 'Push directly to main, no PR.', []), true);
  assert.equal(directMainAllowed('t', 'Push directly to main, no PR.', []), true);
  // Prohibitions of direct pushes are not direct orders.
  assert.equal(directMainAllowed('t', 'Do not push directly to main.', []), false);
});

test('an explicit open-a-PR order denies the direct-to-main default', () => {
  // 'Open a PR for the fix' is a PR order, not a silent brief.
  assert.equal(prOnlyOrdered('Open a PR for the fix', '', []), true);
  assert.equal(directMainDefaultAllowed('Open a PR for the fix', '', []), false);
  assert.equal(prOnlyOrdered('t', 'Create a PR with the fix and tests', []), true);
  assert.equal(prOnlyOrdered('t', 'Put up a pull request for review', []), true);
  // A negated order ('do not open a PR, push straight') orders no PR.
  assert.equal(prOnlyOrdered('t', 'Do not open a PR, push straight to main.', []), false);
  // Markdown backticks around `main` and negated `no PR, no review hold` allow direct-to-main (intake 36798ccd).
  const ac6 = 'AC6: The fix is pushed straight to `main` with a normal fast-forward push; no PR, no review hold; CI is green on the pushed commit (t179u).';
  assert.equal(directMainAllowed('t', 'x', [ac6]), true);
  assert.equal(prOnlyOrdered('t', 'x', [ac6]), false);
  assert.equal(directMainDefaultAllowed('t', 'x', [ac6]), true);
  // A bare prohibition of pushing still denies the default.
  assert.equal(prOnlyOrdered('t', 'There is no push to main here.', []), true);
});

test('canary and diagnostic probes default to non-code intakes', () => {
  // A probe names the deployment it watches: the deploy word belongs to
  // the probe, not to code delivery.
  assert.equal(readOnlyBrief('Run deployment canary', '', []), true);
  assert.equal(readOnlyBrief('Run deployment diagnostic', '', []), true);
  assert.equal(readOnlyBrief('canary check', 'Probe production health.', []), true);
  assert.equal(readOnlyBrief('Live canary', 'Read-only: do not edit files, commit, push or start sessions.',
    ['No repository changes. The merge gate (PR cited, merged, checks green) does not apply.']), true);
  assert.equal(readOnlyBrief('Read-only diagnostic', 'Do not edit/delete files, commit, push, start/stop sessions or restart services.', []), true);
  // Real delivery still keeps the gate, even next to a canary phrase.
  assert.equal(readOnlyBrief('Ship it', 'Implement the feature.', []), false);
  assert.equal(readOnlyBrief('t', 'Deploy the fix and run a canary to verify.', []), false);
  // A canary deployment is a delivery strategy, not a probe.
  assert.equal(readOnlyBrief('t', 'Roll out the canary deployment.', []), false);
  assert.equal(readOnlyBrief('Run a diagnostic', 'Do not edit files, commit the fix and open a PR.', []), false);
  // Ordinary commit references in an explicitly no-code diagnostic probe name
  // existing observations for discovery and never order delivery (77c4d069).
  assert.equal(readOnlyBrief(
    'Probe: landed-commit sweep discovers trailer-cited main commit',
    'Diagnostic probe for the landed-commit sweep (AC1 trigger E2E). No code work is ordered: this intake exists so the sweep and bare merge-check can discover a trailer-cited main commit. It must never be implemented; archive when done.',
    ['A main commit citing this intake ID is discoverable via bare merge-check dry-run.']), true);
  // Negated past-tense delivery ("never be implemented/deployed") stays read-only.
  assert.equal(readOnlyBrief('t', 'It must never be implemented; archive when done. Diagnostic probe.', []), true);
});

test('Hub-Task trailer recognition: commit messages cite their intake (commit-based reconciliation)', () => {
  const id = '77c4d069-318c-45c5-86bb-4c9605cd4a4a';
  assert.deepEqual(intakeIdsFromText(`fix gate\n\nHub-Task: ${id}`), [id]);
  assert.deepEqual(intakeIdsFromText(`done\nCloses hub:${id}`), [id]);
  assert.deepEqual(intakeIdsFromText('no ids here'), []);
  assert.ok(commitCitesIntake(`fix\n\nHub-Task: ${id}`, id));
  assert.ok(commitCitesIntake(`fix ${id} done`, id));
  assert.ok(!commitCitesIntake('unrelated message', id));
  assert.ok(!commitCitesIntake(undefined, id));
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

test('t4496u: isNoBranchRepo enables no-branch/direct-to-main for bots-management and repo metadata', () => {
  assert.equal(isNoBranchRepo('alexeygrigorev/bots-management'), true);
  assert.equal(isNoBranchRepo('AlexeyGrigorev/Bots-Management'), true);
  assert.equal(isNoBranchRepo('bots-management'), true);
  assert.equal(isNoBranchRepo('alexeygrigorev/agent-hub'), false);
  assert.equal(isNoBranchRepo('org/custom', { no_branches: true }), true);
  assert.equal(isNoBranchRepo('org/custom', { direct_to_main: true }), true);
  assert.equal(isNoBranchRepo('org/custom', { branch_policy: 'no_branches' }), true);
  assert.equal(isNoBranchRepo('org/custom', { branch_policy: 'direct_to_main' }), true);
  assert.equal(isNoBranchRepo('alexeygrigorev/bots-management', { no_branches: false }), false);
  assert.equal(isNoBranchRepo('alexeygrigorev/bots-management', { branch_policy: 'branches' }), false);
  // Direct-to-main commits on alexeygrigorev/bots-management pass merge-gate cleanly without any PR.
  const r = mergeGateAll(true, [direct({ repository: 'alexeygrigorev/bots-management' })], 'alexeygrigorev/bots-management', () => true, true);
  assert.deepEqual(r.problems, []);
  assert.equal(r.ok, true);
});

test('operational/non-code host repair briefs default to non-code while conditional or code-fix briefs stay gated', () => {
  // dc373b8c-style operational daemon/bridge repair on a host machine.
  assert.equal(readOnlyBrief('Repair Agent Browser Daemon and Orin bridge on DESKTOP-FP4OP26',
    'Restart the daemon and verify the Orin bridge responds on DESKTOP-FP4OP26.',
    ['Daemon and Orin bridge are healthy on DESKTOP-FP4OP26.']), true);
  assert.equal(readOnlyBrief('Verify publisher recovery on hetzner-aplexer',
    'Confirm claude quota publisher is fresh.', ['Quota state is fresh.']), true);
  assert.equal(readOnlyBrief('Non-code operational check', 'Ops-only verification of tunnel health.', ['Report status.']), true);
  // 4237204f-style conditional brief ("or fix retry path") keeps code_task=true at creation so code changes stay gated.
  assert.equal(readOnlyBrief(
    'claude quota_stale: quse HTTP 429 at 20:55Z, retry after 21:40Z - verify publisher recovery or fix retry path',
    'Verify publisher recovery or fix the retry path if still broken.',
    ['Live claude quota publication is fresh.']), false);
  // Code fixes referencing source files or delivery actions stay code_task=true.
  assert.equal(readOnlyBrief('Repair daemon crash in host/daemon.py', 'Update host/daemon.py to handle reconnects.', ['Tests pass.']), false);
  assert.equal(readOnlyBrief('Restart service after deploying fix', 'Deploy the fix and restart the daemon.', ['Service healthy.']), false);
});
