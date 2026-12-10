import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { eligibleCandidates } from '../src/routing-pool.ts';
import { isModelPolicyCandidateAllowed, isStrongModel, isThinkOnlyModel, modelPolicyCandidateViolation } from '../src/model-policy.ts';

const root = resolve(import.meta.dirname, '../..');
const policy = JSON.parse(readFileSync(resolve(root, 'config/model-policy.json'), 'utf8'));
const carbonId = 'antigravity-carbon-medium';
const carbonModel = 'gemini-4-carbon-medium';

test('Carbon joins ordinary, review, think and deep Antigravity pools while Argon never appears', () => {
  for (const input of [
    {interactive: false},
    {interactive: false, purpose: 'fix'},
    {interactive: false, purpose: 'implement'},
    {interactive: false, purpose: 'review'},
    {interactive: false, purpose: 'think'},
    {interactive: false, engine: 'antigravity'},
    {interactive: false, engine: 'antigravity', tier: 'deep'},
    {interactive: false, tier: 'deep', effort: 'medium'},
  ]) {
    const candidates = eligibleCandidates(policy, input as any);
    assert.ok(candidates.some(candidate => candidate.id === carbonId), JSON.stringify(input));
    assert.ok(!candidates.some(candidate => /argon/i.test(`${candidate.id} ${candidate.model}`)), JSON.stringify(input));
  }
  assert.ok(eligibleCandidates(policy, {interactive: false})
    .some(candidate => candidate.id === 'antigravity-hydrogen-medium'), 'Hydrogen remains in ordinary picks');
  assert.equal(isStrongModel({engine: 'antigravity', model: carbonModel}), true);
});

test('Argon is excluded from every pick even when present in a legacy policy snapshot', () => {
  const legacyArgon = {
    id: 'antigravity-argon-medium', engine: 'antigravity', model: 'gemini-pro-orchestrator-argon',
    effort: 'medium', account_id: 'gemini', weight: 1, capabilities: [], enabled: true,
  };
  assert.equal(modelPolicyCandidateViolation(legacyArgon), null, 'legacy v28 Argon remains restorable for rollback');
  assert.equal(isModelPolicyCandidateAllowed(legacyArgon), false, 'runtime picker never selects Argon');
  for (const input of [
    {interactive: false},
    {interactive: false, engine: 'antigravity'},
    {interactive: false, tier: 'deep'},
    {interactive: false, model: 'gemini-pro-orchestrator-argon'},
    {interactive: false, model: 'antigravity-argon-medium'},
  ]) {
    assert.throws(
      () => eligibleCandidates({version: 28, candidates: [legacyArgon]}, input as any),
      (error: any) => error.code === 'model_policy_unavailable' && error.status === 503,
    );
  }
});

test('explicit think-only capability still restricts a route to pinned thinking sessions', () => {
  const canonical = policy.candidates.find((candidate: any) => candidate.id === carbonId);
  assert.ok(canonical);
  const thinkOnlyCarbon = {...canonical, capabilities: ['think-only']};
  assert.equal(isThinkOnlyModel(canonical), false);
  assert.equal(isThinkOnlyModel(thinkOnlyCarbon), true);
  assert.equal(modelPolicyCandidateViolation(thinkOnlyCarbon), null);
  for (const model of [carbonModel, carbonId]) {
    const candidates = eligibleCandidates({version: 28, candidates: [thinkOnlyCarbon]}, {interactive: false, purpose: 'think', model});
    assert.deepEqual(candidates.map(candidate => candidate.id), [carbonId]);
  }
  for (const purpose of [undefined, 'fix', 'implement', 'review']) {
    assert.throws(
      () => eligibleCandidates({version: 28, candidates: [thinkOnlyCarbon]}, {interactive: false, purpose: purpose as any, model: carbonModel}),
      (error: any) => error.code === 'think_only_model_requires_think_purpose' && error.status === 400,
    );
  }
});

test('Carbon identity still rejects aliases, wrong engine/effort/account, and unknown capabilities', () => {
  const canonical = policy.candidates.find((candidate: any) => candidate.id === carbonId);
  assert.ok(canonical);
  const malformed = [
    {...canonical, id: 'generic-route'},
    {...canonical, id: 'generic-carbon-alias'},
    {...canonical, model: 'gemini-4-carbon-alias'},
    {...canonical, engine: 'codex'},
    {...canonical, effort: 'high'},
    {...canonical, account_id: 'codex'},
    {...canonical, capabilities: ['think-only', 'review-only']},
  ];
  for (const candidate of malformed) {
    assert.equal(modelPolicyCandidateViolation(candidate), 'carbon_policy_contract_invalid');
    assert.throws(
      () => eligibleCandidates({version: 1, candidates: [candidate]}, {interactive: false}),
      (error: any) => error.code === 'model_policy_unavailable' && error.status === 503,
    );
  }
});
