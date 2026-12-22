import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { eligibleCandidates } from '../src/routing-pool.ts';
import { MODEL_MAP_SEED, applyModelFamilyPatch, mergeModelMap, resolveModelFamily, routeLaunchesFamily, staleModelHint } from '../src/model-map.ts';
import { HttpError } from '../src/http.ts';

const root = resolve(import.meta.dirname, '../..');
const candidates = JSON.parse(readFileSync(resolve(root, 'config/model-policy.json'), 'utf8')).candidates;
const map = mergeModelMap(undefined);
const policy = { version: 1, candidates, model_map: map };
const pick = (input: Record<string, unknown>, from: any = policy) =>
  eligibleCandidates(from, { interactive: false, ...input } as any).map(candidate => candidate.id);
const refusal = (run: () => unknown): HttpError => {
  try { run(); } catch (caught) { assert.ok(caught instanceof HttpError); return caught; }
  throw new Error('expected a refusal');
};

test('the seed carries the frontier table Alexey confirmed', () => {
  const latest = Object.fromEntries(map.families.map(row => [row.family, row.latest_model]));
  assert.deepEqual(
    { astra: latest.astra, sol: latest.sol, terra: latest.terra, luna: latest.luna, fable: latest.fable, sonnet: latest.sonnet, opus: latest.opus, muse: latest.muse },
    { astra: 'gpt-6.3-astra', sol: 'gpt-6.2-sol', terra: 'gpt-6.1-terra', luna: 'gpt-6-luna', fable: 'claude-fable-5-2',
      sonnet: 'claude-sonnet-5-6', opus: 'claude-opus-5-6', muse: 'opencode-go/muse-ember-1.1' });
  assert.equal(latest.haiku, 'claude-haiku-5-5');
  // Google families carry plain names with no version number.
  for (const family of ['carbon', 'neon', 'hydrogen']) assert.equal(latest[family], family);
  assert.equal(new Set(MODEL_MAP_SEED.flatMap(row => [row.family, ...row.aliases])).size,
    MODEL_MAP_SEED.reduce((count, row) => count + 1 + row.aliases.length, 0));
});

test('every enabled policy route belongs to a family in the map', () => {
  for (const candidate of candidates)
    assert.ok(map.families.some(row => routeLaunchesFamily(row, candidate)), candidate.id);
});

test('a family name resolves to the current latest model and is case-insensitive', () => {
  assert.equal(resolveModelFamily(map, 'fable')?.latest_model, 'claude-fable-5-2');
  assert.equal(resolveModelFamily(map, 'Astra')?.latest_model, 'gpt-6.3-astra');
  assert.equal(resolveModelFamily(map, 'SOL')?.latest_model, 'gpt-6.2-sol');
  assert.equal(resolveModelFamily(map, 'flash')?.family, 'glm-flash');
  assert.equal(resolveModelFamily(map, 'muse')?.latest_model, 'opencode-go/muse-ember-1.1');
  assert.equal(resolveModelFamily(map, 'muse-ember')?.latest_model, 'opencode-go/muse-ember-1.1');
  assert.equal(resolveModelFamily(map, 'muse-spark')?.latest_model, 'opencode-go/muse-ember-1.1');
  assert.equal(resolveModelFamily(map, 'gpt-6.1-sol'), null);
  assert.equal(resolveModelFamily(undefined, 'sol'), null);
});

test('the latest id the map shows is itself startable', () => {
  assert.equal(resolveModelFamily(map, 'gpt-6.2-sol')?.family, 'sol');
  assert.equal(resolveModelFamily(map, 'claude-sonnet-5.5')?.family, 'copilot-sonnet');
  assert.deepEqual(pick({ model: 'claude-opus-5-6' }), ['claude-opus-medium']);
  assert.deepEqual(pick({ model: 'claude-sonnet-5-6' }), ['claude-sonnet-medium']);
  assert.deepEqual(pick({ model: 'claude-sonnet-5.5' }), ['copilot-sonnet-medium']);
  assert.deepEqual(pick({ model: 'claude-fable-5-2' }), ['claude-fable-5-2']);
  assert.deepEqual(pick({ model: 'gpt-6.2-sol' }), ['codex-sol-medium']);
  assert.deepEqual(pick({ model: 'opencode-go/muse-ember-1.1' }), ['go-muse']);
  assert.equal(staleModelHint(map, 'claude-sonnet-5.5'), null);
});

test('a start that names a family gets only routes for the latest model', () => {
  assert.deepEqual(pick({ model: 'sol' }), ['codex-sol-medium']);
  assert.deepEqual(pick({ model: 'fable' }), ['claude-fable-5-2']);
  assert.deepEqual(pick({ model: 'sonnet' }), ['claude-sonnet-medium']);
  assert.deepEqual(pick({ model: 'opus' }), ['claude-opus-medium']);
  assert.deepEqual(pick({ model: 'luna' }), ['codex-luna-max']);
  assert.deepEqual(pick({ model: 'muse' }), ['go-muse']);
  assert.deepEqual(pick({ model: 'carbon' }), ['antigravity-carbon-medium']);
  assert.deepEqual(pick({ model: 'hydrogen' }), ['antigravity-hydrogen-medium']);
  // Other Neon efforts and the orchestrator stay pinned-only.
  assert.deepEqual(pick({ model: 'neon' }), ['antigravity-neon-medium']);
});

test('family names keep working exactly as before when no map is loaded', () => {
  const bare = { version: 1, candidates };
  for (const model of ['fable', 'sonnet', 'opus', 'luna'])
    assert.deepEqual(pick({ model }, bare), pick({ model }), model);
  assert.equal(refusal(() => pick({ model: 'sol' }, bare)).code, 'model_policy_unavailable');
});

test('a family never lands on a route pinned to an older generation', () => {
  const old = candidates.map((candidate: any) => candidate.id === 'codex-sol-medium' ? { ...candidate, model: 'gpt-6.1-sol' } : candidate);
  const error = refusal(() => pick({ model: 'sol' }, { ...policy, candidates: old }));
  assert.equal(error.code, 'model_policy_unavailable');
  assert.match(error.detail ?? '', /sol resolves to gpt-6\.2-sol \(codex\)/);
  // After the operator moves the family forward, the same name follows it.
  const moved = applyModelFamilyPatch(map, 'sol', { latest_model: 'gpt-6.1-sol' }, 'human:admin', 5);
  assert.ok(typeof moved !== 'string');
  assert.deepEqual(pick({ model: 'sol' }, { version: 1, candidates: old, model_map: moved }), ['codex-sol-medium']);
});

test('astra resolves to gpt-6.3-astra and keeps its review-only rule', () => {
  assert.equal(refusal(() => pick({ model: 'astra' })).code, 'astra_not_for_implementation');
  const error = refusal(() => pick({ model: 'astra', purpose: 'review' }));
  assert.equal(error.code, 'model_policy_unavailable');
  assert.match(error.detail ?? '', /astra resolves to gpt-6\.3-astra/);
  const route = { id: 'codex-astra-medium', engine: 'codex', model: 'gpt-6.3-astra', effort: 'medium', account_id: 'codex',
    weight: 1, capabilities: ['review-only'], enabled: true };
  const stale = { ...route, id: 'codex-astra-old', model: 'gpt-6.2-astra' };
  assert.deepEqual(pick({ model: 'astra', purpose: 'review' }, { ...policy, candidates: [...candidates, stale, route] }), ['codex-astra-medium']);
});

test('a versioned id that is not the family latest is refused with the current model named', () => {
  assert.equal(staleModelHint(map, 'gpt-6.3-sol')?.latest_model, 'gpt-6.2-sol');
  assert.equal(staleModelHint(map, 'gpt-6.2-sol'), null);
  assert.equal(staleModelHint(map, 'sol'), null);
  const error = refusal(() => pick({ model: 'gpt-6.3-sol' }));
  assert.equal(error.code, 'model_policy_unavailable');
  assert.equal(error.detail, 'gpt-6.3-sol is not the current sol model; the latest is gpt-6.2-sol');
  const staleMuse = refusal(() => pick({ model: 'opencode-go/muse-spark-1.3-contributor' }));
  assert.equal(staleMuse.code, 'model_policy_unavailable');
  assert.equal(staleMuse.detail, 'opencode-go/muse-spark-1.3-contributor is not the current muse model; the latest is opencode-go/muse-ember-1.1');
});

test('a family that is not active is refused by name', () => {
  const error = refusal(() => pick({ model: 'flash' }));
  assert.equal(error.code, 'model_family_not_active');
  assert.equal(error.status, 400);
  assert.equal(refusal(() => pick({ model: 'haiku' })).code, 'model_family_not_active');
});

test('map writes validate input, bump the version and keep seed families', () => {
  assert.equal(applyModelFamilyPatch(map, 'sol', { latest_model: 'has space' }, 'a', 1), 'invalid_latest_model');
  assert.equal(applyModelFamilyPatch(map, 'Sol', { latest_model: 'gpt-6.3-sol' }, 'a', 1), 'invalid_model_family');
  assert.equal(applyModelFamilyPatch(map, 'sol', { latest_model: 'gpt-6.3-sol', extra: 1 } as any, 'a', 1), 'invalid_model_family_fields');
  assert.equal(applyModelFamilyPatch(map, 'nova', { latest_model: 'gpt-7-nova' }, 'a', 1), 'model_family_requires_latest_model_and_engine');
  assert.equal(applyModelFamilyPatch(map, 'nova', { latest_model: 'gpt-7-nova', engine: 'codex', aliases: ['sol'] }, 'a', 1), 'model_family_name_conflict');
  const next = applyModelFamilyPatch(map, 'sol', { latest_model: 'gpt-6.3-sol' }, 'human:admin', 42);
  assert.ok(typeof next !== 'string');
  assert.equal(next.version, 1);
  assert.deepEqual(next.families.find(row => row.family === 'sol'),
    { family: 'sol', latest_model: 'gpt-6.3-sol', engine: 'codex', status: 'active', aliases: [], note: 'There is no gpt-6.3-sol.', updated_at: 42, updated_by: 'human:admin' });
  assert.equal(next.families.length, map.families.length);
  // Only edited rows need to be stored: the rest keep coming from the seed.
  const reread = mergeModelMap({ version: 1, families: [next.families.find(row => row.family === 'sol')] });
  assert.equal(reread.families.length, map.families.length);
  assert.equal(mergeModelMap({ version: 3, families: [{ family: 'broken' }] }).version, 0);
});
