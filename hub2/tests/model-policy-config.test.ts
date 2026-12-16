// The committed routing policy must satisfy the operator's model rules on its
// own, so a policy change can never silently reintroduce a banned route.
// Shape rules mirror the /api/model-policy validation in hub2/src/control-do.ts.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { filterLatestModelGenerations, isDeepWorkModel, isModelPolicyCandidateAllowed, isOrdinaryWorkModel, isThinkOnlyModel, modelPolicyCandidateViolation } from '../src/model-policy.ts';

const root = resolve(import.meta.dirname, '../..');
const policy = JSON.parse(readFileSync(resolve(root, 'config/model-policy.json'), 'utf8')) as {
  candidates: {
    id: string; engine: string; model: string; effort?: string;
    account_id: string; weight: number; capabilities: string[]; enabled: boolean;
  }[];
};
const routing = JSON.parse(readFileSync(resolve(root, 'config/model-routing.json'), 'utf8')) as {
  models: {id:string; model:string; provider:string; engine:string; effort:string|null}[];
  tiers: Record<string,string[]>;
  rules: {auto_start_models:string[]};
};

const FIELD_PATTERN = /^[A-Za-z0-9_.:/-]+$/;
const EFFORTS = new Set(['low', 'medium', 'high', 'max']);

test('policy candidates pass the model-policy wire validation', () => {
  assert.ok(Array.isArray(policy.candidates) && policy.candidates.length > 0);
  assert.ok(policy.candidates.length <= 32, 'policy stays inside the wire bound');
  const ids = new Set<string>();
  for (const candidate of policy.candidates) {
    assert.deepEqual(
      Object.keys(candidate).filter(key => !['id', 'engine', 'model', 'effort', 'account_id', 'weight', 'capabilities', 'enabled'].includes(key)),
      [], `candidate ${candidate.id} has unknown fields`);
    for (const key of ['id', 'engine', 'model', 'account_id'] as const) {
      assert.equal(typeof candidate[key], 'string', `${key} must be a string`);
      assert.match(candidate[key]!, FIELD_PATTERN, `${candidate.id}: ${key} must match the wire pattern`);
      assert.ok(candidate[key]!.length >= 1 && candidate[key]!.length <= 120);
    }
    assert.equal(typeof candidate.weight, 'number');
    assert.ok(Number.isFinite(candidate.weight) && candidate.weight > 0 && candidate.weight <= 1_000_000);
    assert.equal(typeof candidate.enabled, 'boolean');
    assert.ok(candidate.enabled, 'committed policy ships only enabled candidates');
    assert.ok(Array.isArray(candidate.capabilities) && candidate.capabilities.length <= 32);
    if (candidate.effort !== undefined) assert.ok(EFFORTS.has(candidate.effort), `effort ${candidate.effort} is outside the wire enum`);
    assert.ok(!ids.has(candidate.id), 'candidate ids are unique');
    ids.add(candidate.id);
  }
});

test('the Hub policy validator accepts the committed pool and rejects banned candidates', () => {
  for (const candidate of policy.candidates) {
    assert.equal(modelPolicyCandidateViolation(candidate), null, `${candidate.id} must remain eligible`);
  }
  const route = (overrides: Partial<(typeof policy.candidates)[number]>) => ({
    id: 'test-candidate', engine: 'codex', model: 'gpt-6.1-sol', account_id: 'codex', weight: 1,
    capabilities: [], enabled: true, ...overrides,
  });
  // GLM 5.3 Flash: the zcodex engine is writable only on zai-central; the
  // retired shared-zai/zcodex accounts and every other account stay forbidden.
  assert.equal(modelPolicyCandidateViolation(route({id: 'glm-flash-zcodex', engine: 'zcodex', model: 'glm-5.3-flash', account_id: 'zai-central'})), null);
  assert.equal(modelPolicyCandidateViolation(route({id: 'zai-central', engine: 'zcodex', model: 'glm-flash', account_id: 'shared-zai'})), 'zai_picker_route_forbidden');
  assert.equal(modelPolicyCandidateViolation(route({id: 'zai-central', engine: 'zcodex', model: 'glm-flash', account_id: 'zai-other'})), 'zai_picker_route_forbidden');
  assert.equal(modelPolicyCandidateViolation(route({id: 'zai-glm', engine: 'zai', model: 'glm-5.3-flash', account_id: 'shared-zai'})), 'zai_picker_route_forbidden');
  // Standing policy: "No zai-central in the Hub picker" applies to every shape
  // except the GLM 5.3 Flash zcodex route. Writes still accept the previously deployed
  // zai-engine zai-central shape so a deploy can prove v22 restorable, but the
  // runtime picker never selects it.
  const central = route({id: 'zai-glm', engine: 'zai', model: 'glm-5.3-flash', account_id: 'zai-central'});
  const glmFlash = route({id: 'glm-flash-zcodex', engine: 'zcodex', model: 'glm-5.3-flash', effort: 'medium', account_id: 'zai-central'});
  assert.equal(modelPolicyCandidateViolation(central), null);
  assert.equal(isModelPolicyCandidateAllowed(central), false);
  assert.equal(modelPolicyCandidateViolation(glmFlash), null);
  assert.equal(isModelPolicyCandidateAllowed(glmFlash), true);
  assert.equal(modelPolicyCandidateViolation(route({id: 'goz-central', engine: 'goz', model: 'glm-5.3-flash', account_id: 'zai-central'})), 'zai_picker_route_forbidden');
  // zai-central never pairs with an unrelated engine (review of 10fade21f): the
  // account is reachable only through the zai and zcodex Z.ai engines.
  assert.equal(modelPolicyCandidateViolation(route({id: 'bad-zai-account', engine: 'codex', model: 'glm-5.3-flash', effort: 'medium', account_id: 'zai-central'})), 'zai_picker_route_forbidden');
  assert.equal(modelPolicyCandidateViolation(route({id: 'bad-zai-account', engine: 'claude', model: 'glm-5.3-flash', effort: 'medium', account_id: 'zai-central'})), 'zai_picker_route_forbidden');
  assert.equal(isModelPolicyCandidateAllowed(route({id: 'sneaky', engine: 'codex', model: 'gpt-6.1-sol', effort: 'medium', account_id: 'zai-central'})), false);
  assert.equal(modelPolicyCandidateViolation(route({id: 'zai-glm', engine: 'zai', model: 'glm-5.3-flash', account_id: 'zai-other'})), 'zai_picker_route_forbidden');
  assert.equal(isModelPolicyCandidateAllowed(route({id: 'sol', engine: 'codex', model: 'gpt-6.1-sol', effort: 'medium', account_id: 'codex'})), true);
  const zaiRoutes = policy.candidates.filter(c => c.account_id === 'zai-central' || c.engine === 'zai');
  assert.deepEqual(zaiRoutes.map(c => [c.id, c.engine, c.model, c.account_id]),
    [['glm-flash-zcodex', 'zcodex', 'glm-5.3-flash', 'zai-central']],
    'the committed policy carries exactly the GLM 5.3 Flash zcodex route');
  assert.equal(modelPolicyCandidateViolation(route({id: 'go-orin-muse', engine: 'go', model: 'opencode-go/muse-spark-1.3-contributor', account_id: 'go-orin'})), null);
  assert.equal(modelPolicyCandidateViolation(route({id: 'opencode-go', engine: 'opencode', model: 'opencode-go/muse-spark-1.3-contributor', account_id: 'go-orin'})), null);
  assert.equal(modelPolicyCandidateViolation(route({id: 'go-orin-claude', engine: 'claude', model: 'sonnet', effort: 'medium', account_id: 'go-orin'})), 'go_orin_picker_route_forbidden');
  assert.equal(modelPolicyCandidateViolation(route({id: 'go-orin', engine: 'opencode', model: 'opencode-go/muse-spark-1.3-contributor', account_id: 'shared-go'})), 'go_orin_picker_route_forbidden');
  assert.equal(modelPolicyCandidateViolation(route({id: 'opencode-go', engine: 'go-orin', model: 'opencode-go/muse-spark-1.3-contributor', account_id: 'shared-go'})), 'go_orin_picker_route_forbidden');
  assert.equal(modelPolicyCandidateViolation(route({engine: 'claude', model: 'haiku', effort: 'medium'})), 'haiku_picker_route_forbidden');
  assert.equal(modelPolicyCandidateViolation(route({engine: 'claude', model: 'opus', effort: 'medium'})), null);
  assert.equal(modelPolicyCandidateViolation(route({engine: 'claude', model: 'opus', effort: 'max'})), 'claude_picker_route_forbidden');
  assert.equal(modelPolicyCandidateViolation(route({id: 'claude-fable-5-2', engine: 'claude', model: 'fable', effort: 'medium', account_id: 'claude'})), null);
  assert.equal(modelPolicyCandidateViolation(route({engine: 'claude', model: 'fable', effort: 'medium'})), 'claude_picker_route_forbidden');
  assert.equal(modelPolicyCandidateViolation(route({model: 'gpt-6-luna', effort: 'medium'})), 'luna_effort_forbidden');
  assert.equal(modelPolicyCandidateViolation(route({model: 'gpt-6.1-sol', effort: 'max'})), 'bounded_effort_required');
  assert.equal(modelPolicyCandidateViolation(route({model: 'gpt-6.2-sol', effort: 'high'})), 'bounded_effort_required');
  assert.equal(modelPolicyCandidateViolation(route({model: 'gpt-6.3-sol', effort: 'high'})), 'bounded_effort_required');
  assert.equal(modelPolicyCandidateViolation(route({model: 'gpt-6-astra'})), 'bounded_effort_required');
  assert.equal(modelPolicyCandidateViolation(route({model: 'gpt-6.2-astra', effort: 'high'})), 'bounded_effort_required');
  assert.equal(modelPolicyCandidateViolation(route({model: 'gemini-4-argon-medium', effort: 'max'})), 'bounded_effort_required');
  assert.equal(isDeepWorkModel({engine: 'codex', model: 'gpt-6.2-sol'}), true);
  assert.equal(isDeepWorkModel({engine: 'codex', model: 'gpt-6.3-sol'}), true);
});

test('Z.ai reaches the picker only through the GLM 5.3 Flash zcodex route on zai-central', () => {
  const zai = policy.candidates.filter(candidate => ['zai', 'zcodex', 'goz'].includes(candidate.engine)
    || ['zai-central', 'shared-zai', 'zcodex'].includes(candidate.account_id));
  assert.deepEqual(zai.map(candidate => [candidate.id, candidate.engine, candidate.model, candidate.effort, candidate.account_id]),
    [['glm-flash-zcodex', 'zcodex', 'glm-5.3-flash', 'medium', 'zai-central']],
    'exactly one Z.ai route exists: the GLM 5.3 Flash zcodex candidate');
  for (const candidate of policy.candidates) {
    assert.ok(candidate.engine !== 'zai' && candidate.engine !== 'goz', `candidate ${candidate.id} uses a bare zai engine`);
    assert.ok(!['shared-zai', 'zcodex'].includes(candidate.account_id), `candidate ${candidate.id} uses a retired zai account`);
    if (candidate.account_id === 'zai-central') assert.equal(candidate.engine, 'zcodex', 'zai-central is picker-reachable only via zcodex');
    assert.ok(!/astra/i.test(candidate.model + ' ' + candidate.id), 'astra is explicit-only, never a default candidate');
  }
});

test('Gemini 4 Hydrogen via Antigravity replaces the flash route for ordinary picks (intake aaeee7b1)', () => {
  const hydrogen = policy.candidates.find(candidate => candidate.id === 'antigravity-hydrogen-medium');
  assert.ok(hydrogen, 'Hydrogen candidate is in the pool');
  assert.equal(hydrogen.engine, 'antigravity');
  assert.equal(hydrogen.model, 'gemini-4-hydrogen-medium');
  assert.equal(hydrogen.effort, 'medium');
  assert.equal(hydrogen.enabled, true);
  assert.deepEqual(hydrogen.capabilities ?? [], [], 'ordinary: not review-only');
  const ordinary = policy.candidates.filter(isOrdinaryWorkModel);
  assert.ok(!ordinary.some(candidate => candidate.engine === 'antigravity' && /flash|argon/i.test(`${candidate.id} ${candidate.model}`)), 'no antigravity flash/argon route remains in the ordinary automatic pool');
  assert.ok(ordinary.filter(candidate => candidate.account_id === 'zai-central')
    .every(candidate => candidate.id === 'glm-flash-zcodex' && candidate.engine === 'zcodex' && candidate.model === 'glm-5.3-flash'),
    'zai-central reaches the ordinary pool only through the GLM 5.3 Flash zcodex route');
  assert.equal(modelPolicyCandidateViolation({id: hydrogen.id, engine: 'antigravity', model: hydrogen.model, effort: 'medium', account_id: 'gemini', capabilities: []}), null);
});

test('Gemini 4 Carbon replaces retired Argon across policy and routing tiers', () => {
  const carbon = policy.candidates.find(candidate => candidate.id === 'antigravity-carbon-medium');
  assert.ok(carbon, 'Carbon candidate is in the Hub pool');
  assert.equal(carbon.engine, 'antigravity');
  assert.equal(carbon.model, 'gemini-4-carbon-medium');
  assert.equal(carbon.effort, 'medium');
  assert.equal(carbon.account_id, 'gemini');
  assert.deepEqual(carbon.capabilities, []);
  assert.equal(carbon.enabled, true);
  assert.equal(isThinkOnlyModel(carbon), false);
  assert.equal(modelPolicyCandidateViolation(carbon), null);

  const localCarbon = routing.models.find(model => model.id === 'antigravity-carbon-medium');
  assert.deepEqual(localCarbon, {
    id: 'antigravity-carbon-medium', model: 'gemini-4-carbon-medium', provider: 'gemini',
    engine: 'antigravity', profile: null, effort: 'medium',
  });
  for (const tier of ['deep', 'ask', 'review']) {
    assert.ok(routing.tiers[tier].includes('antigravity-carbon-medium'), `Carbon is in ${tier} tier`);
  }
  assert.ok(routing.rules.auto_start_models.includes('antigravity-carbon-medium'),
    'Carbon replaces Argon in auto_start_models');
  assert.ok(policy.candidates.some(candidate => candidate.id === 'antigravity-hydrogen-medium'
    && candidate.model === 'gemini-4-hydrogen-medium'), 'Hydrogen remains an ordinary Gemini candidate');
});

test('Carbon identity enforces the verified route contract while keeping think-only restorable', () => {
  const canonical = policy.candidates.find(candidate => candidate.id === 'antigravity-carbon-medium')!;
  assert.equal(modelPolicyCandidateViolation({...canonical, capabilities: []}), null);
  assert.equal(modelPolicyCandidateViolation({...canonical, capabilities: ['think-only']}), null);
  assert.equal(isThinkOnlyModel({...canonical, capabilities: []}), false);
  assert.equal(isThinkOnlyModel({...canonical, capabilities: ['think-only']}), true);
  const malformed = [
    {...canonical, id: 'generic-route', capabilities: []},
    {...canonical, id: 'generic-carbon-alias'},
    {...canonical, model: 'gemini-4-carbon-alias'},
    {...canonical, engine: 'codex'},
    {...canonical, effort: 'low'},
    {...canonical, account_id: 'codex'},
    {...canonical, capabilities: ['think-only', 'review-only']},
  ];
  for (const candidate of malformed) {
    assert.equal(modelPolicyCandidateViolation(candidate), 'carbon_policy_contract_invalid');
  }
});

test('no haiku anywhere in the pool', () => {
  for (const candidate of policy.candidates) assert.ok(!/haiku/i.test(candidate.model + ' ' + candidate.id));
});

test('claude exposes Sonnet and Opus by default and Fable only under its explicit policy id', () => {
  const claude = policy.candidates.filter(candidate => candidate.engine === 'claude');
  assert.deepEqual(claude.map(candidate => [candidate.id, candidate.model, candidate.effort]), [
    ['claude-sonnet-medium', 'sonnet', 'medium'],
    ['claude-fable-5-2', 'fable', 'medium'],
    ['claude-opus-medium', 'opus', 'medium'],
    ['claude-opus-high', 'opus', 'high'],
  ]);
});

test('Opus is the only Claude route allowed at high effort (intake 10a76faa)', () => {
  const route = {id: 'r', engine: 'claude', account_id: 'claude', capabilities: []};
  assert.equal(modelPolicyCandidateViolation({...route, model: 'opus', effort: 'high'}), null);
  assert.equal(modelPolicyCandidateViolation({...route, model: 'sonnet', effort: 'high'}), 'claude_picker_route_forbidden');
  assert.equal(modelPolicyCandidateViolation({...route, id: 'claude-fable-5-2', model: 'fable', effort: 'high'}), 'claude_picker_route_forbidden');
  assert.equal(modelPolicyCandidateViolation({...route, engine: 'codex', account_id: 'codex', model: 'gpt-6.1-sol', effort: 'high'}), 'bounded_effort_required');
  assert.equal(modelPolicyCandidateViolation({...route, engine: 'antigravity', account_id: 'gemini', model: 'gemini-4-argon-medium', effort: 'high'}), 'bounded_effort_required');
});

test('luna is max-only and one option among many, never the default', () => {
  const luna = policy.candidates.filter(candidate => /luna/i.test(candidate.model));
  assert.ok(luna.length > 0, 'luna must be part of the pool');
  for (const candidate of luna) assert.equal(candidate.effort, 'max');
  const others = policy.candidates.filter(candidate => !/luna/i.test(candidate.model));
  assert.ok(others.length >= 3, 'luna must not dominate the pool');
  const lunaWeight = luna.reduce((sum, candidate) => sum + candidate.weight, 0);
  const otherWeight = others.reduce((sum, candidate) => sum + candidate.weight, 0);
  assert.ok(lunaWeight <= otherWeight, 'luna weight must not exceed the rest of the pool combined');
});

test('sol, argon and astra are never routed at high effort', () => {
  for (const candidate of policy.candidates) {
    if (!/^gpt-\d+(?:\.\d+)*-(sol|astra)$/.test(candidate.model) && !/argon/.test(candidate.model)) continue;
    assert.ok(candidate.effort === 'low' || candidate.effort === 'medium', `${candidate.id} must stay at a bounded effort`);
  }
});

test('no retired Argon routes remain in model-policy or model-routing configs', () => {
  assert.deepEqual(
    policy.candidates.filter(candidate => /argon/i.test(`${candidate.id} ${candidate.model}`)),
    [], 'no Argon candidate in config/model-policy.json');
  assert.deepEqual(
    routing.models.filter(model => /argon/i.test(`${model.id} ${model.model}`)),
    [], 'no Argon model in config/model-routing.json');
  for (const [tier, members] of Object.entries(routing.tiers)) {
    assert.deepEqual(members.filter(id => /argon/i.test(id)), [], `no Argon in tier ${tier}`);
  }
  assert.deepEqual(
    routing.rules.auto_start_models.filter(id => /argon/i.test(id)),
    [], 'no Argon in auto_start_models');
  const legacyArgon = {
    id: 'antigravity-argon-medium', engine: 'antigravity', model: 'gemini-pro-orchestrator-argon',
    effort: 'medium', account_id: 'gemini', capabilities: [],
  };
  assert.equal(modelPolicyCandidateViolation(legacyArgon), null, 'legacy v28 Argon remains writable for deploy rollback');
  assert.equal(isModelPolicyCandidateAllowed(legacyArgon), false, 'retired Argon is excluded from runtime picks');
});

test('the pool spreads across several engines and quota accounts', () => {
  const engines = new Set(policy.candidates.map(candidate => candidate.engine));
  const accounts = new Set(policy.candidates.map(candidate => candidate.account_id));
  assert.ok(engines.size >= 3, `pool needs >=3 engines, has ${[...engines].join(',')}`);
  assert.ok(accounts.size >= 3, `pool needs >=3 quota accounts, has ${[...accounts].join(',')}`);
});


test('Astra policy writes require review-only capability for both id and model aliases',()=>{
 const base={id:'review-route',engine:'codex',model:'gpt-6-astra',effort:'medium',account_id:'codex'};
 for(const route of [base,{...base,id:'ASTRA-review',model:'synthetic'}]){
  assert.equal(modelPolicyCandidateViolation(route),'astra_review_only_required');
  assert.equal(modelPolicyCandidateViolation({...route,capabilities:['headless']}),'astra_review_only_required');
  assert.equal(modelPolicyCandidateViolation({...route,capabilities:['review-only']}),null);
 }
});


test('The committed Z.ai route is the GLM 5.3 Flash zcodex candidate, Go stays on Muse, and PGX is the self-hosted GLM route', () => {
  assert.deepEqual(policy.candidates.filter(candidate => /glm/i.test(candidate.model)),
    [{id: 'glm-flash-zcodex', engine: 'zcodex', model: 'glm-5.3-flash', effort: 'medium', account_id: 'zai-central', weight: 1, capabilities: [], enabled: true},
     {id: 'pgx-glm53-flash', engine: 'pgx', model: 'pgx/glm-5.3-flash', account_id: 'pgx', weight: 100, capabilities: [], enabled: true}]);
  assert.deepEqual(policy.candidates.filter(candidate => candidate.engine === 'go').map(candidate => candidate.model),
    ['opencode-go/muse-spark-1.3-contributor']);
  const pgx = policy.candidates.find(candidate => candidate.id === 'pgx-glm53-flash')!;
  assert.equal(modelPolicyCandidateViolation(pgx), null, 'the committed PGX route stays eligible');
  assert.equal(isModelPolicyCandidateAllowed(pgx), true);
  // The PGX engine/account/model triple is exact: no neighboring shape routes.
  assert.equal(modelPolicyCandidateViolation({...pgx, engine: 'go'}), 'pgx_picker_route_forbidden');
  assert.equal(modelPolicyCandidateViolation({...pgx, engine: 'opencode'}), 'pgx_picker_route_forbidden');
  assert.equal(modelPolicyCandidateViolation({...pgx, account_id: 'shared-go'}), 'pgx_picker_route_forbidden');
  assert.equal(modelPolicyCandidateViolation({...pgx, model: 'glm-5.3-flash'}), 'pgx_picker_route_forbidden');
  // The policy id is bound to the triple: no alias may ride the pgx account,
  // and the pgx id may not label another route.
  assert.equal(modelPolicyCandidateViolation({...pgx, id: 'pgx-other'}), 'pgx_picker_route_forbidden');
  for (const invalid of [{...pgx, id: 'PGX-GLM53-FLASH'},
    {...pgx, id: 'go-muse', engine: 'go', account_id: 'shared-go'}]) {
    assert.equal(modelPolicyCandidateViolation(invalid), 'pgx_picker_route_forbidden');
    assert.equal(isModelPolicyCandidateAllowed(invalid), false);
  }
  assert.equal(modelPolicyCandidateViolation({id: 'pgx-glm53-flash', engine: 'go', model: 'opencode-go/muse-spark-1.3-contributor', account_id: 'shared-go', weight: 1, capabilities: [], enabled: true}), 'pgx_picker_route_forbidden');
  assert.equal(modelPolicyCandidateViolation({id: 'pgx-other', engine: 'pgx', model: 'pgx/other', account_id: 'pgx', weight: 1, capabilities: [], enabled: true}), 'pgx_picker_route_forbidden');
  assert.equal(modelPolicyCandidateViolation({id: 'pgx-impostor', engine: 'codex', model: 'pgx/glm-5.3-flash', account_id: 'pgx', weight: 1, capabilities: [], enabled: true}), 'pgx_picker_route_forbidden');
});

test('Copilot provides an enabled review fallback on the latest sonnet generation (intake t4448u)', () => {
  const copilot = policy.candidates.find(candidate => candidate.id === 'copilot-sonnet-medium');
  assert.deepEqual(copilot, {
    id: 'copilot-sonnet-medium', engine: 'copilot', model: 'claude-sonnet-5.5',
    effort: 'medium', account_id: 'copilot', weight: 1, capabilities: [], enabled: true,
  });
  assert.equal(modelPolicyCandidateViolation(copilot!), null);
  const route = routing.models.find(model => model.id === 'copilot-sonnet-medium');
  assert.deepEqual(route, {
    id: 'copilot-sonnet-medium', model: 'claude-sonnet-5.5', provider: 'copilot',
    engine: 'copilot', profile: null, effort: 'medium',
  });
  assert.ok(routing.tiers.review.includes('copilot-sonnet-medium'), 'copilot is in the review tier');
});

test('latest-generation filter prefers newest generation per engine and family, and CI check rejects older pins', () => {
  const sol = policy.candidates.find(candidate => candidate.id === 'codex-sol-medium');
  assert.equal(sol?.model, 'gpt-6.2-sol');
  assert.equal(sol?.effort, 'medium');

  const filtered = filterLatestModelGenerations([
    {id: 'sol-61', engine: 'codex', model: 'gpt-6.1-sol', effort: 'medium', account_id: 'codex'},
    {id: 'sol-62', engine: 'codex', model: 'gpt-6.2-sol', effort: 'medium', account_id: 'codex'},
    {id: 'glm-53', engine: 'zcodex', model: 'glm-5.3', effort: 'medium', account_id: 'zai-central'},
    {id: 'glm-54', engine: 'zcodex', model: 'glm-5.4', effort: 'medium', account_id: 'zai-central'},
    {id: 'muse-12', engine: 'go', model: 'opencode-go/muse-spark-1.2-contributor', account_id: 'shared-go'},
    {id: 'muse-13', engine: 'go', model: 'opencode-go/muse-spark-1.3-contributor', account_id: 'shared-go'},
    {id: 'sonnet', engine: 'claude', model: 'sonnet', effort: 'medium', account_id: 'claude'},
  ]);
  assert.deepEqual(filtered.map(c => c.id), ['sol-62', 'glm-54', 'muse-13', 'sonnet']);

  const script = resolve(root, 'scripts/check-model-generations.py');
  const tmp = mkdtempSync(join(tmpdir(), 'hub-gen-check-'));
  try {
    const cachePath = join(tmp, 'models_cache.json');
    writeFileSync(cachePath, JSON.stringify({
      models: [
        {slug: 'gpt-6.2-sol', visibility: 'list'},
        {slug: 'gpt-6.1-sol', visibility: 'list'},
        {slug: 'gpt-6.2-astra', visibility: 'list'},
        {slug: 'gpt-6-astra', visibility: 'list'},
        {slug: 'gpt-6-luna', visibility: 'list'},
      ],
    }));
    const okOut = execFileSync('python3', [script, '--codex-cache', cachePath], {encoding: 'utf8'});
    assert.match(okOut, /check-model-generations: OK/);

    const stalePolicyPath = join(tmp, 'model-policy.json');
    const stalePolicy = structuredClone(policy);
    stalePolicy.candidates.find(c => c.id === 'codex-sol-medium')!.model = 'gpt-6.1-sol';
    writeFileSync(stalePolicyPath, JSON.stringify(stalePolicy));
    const fail = spawnSync('python3', [script, '--policy', stalePolicyPath, '--codex-cache', cachePath], {encoding: 'utf8'});
    assert.notEqual(fail.status, 0, 'older generation pin must fail CI check');
    assert.match(fail.stderr, /gpt-6\.1-sol.*gpt-6\.2-sol|model mismatch/);
  } finally {
    rmSync(tmp, {recursive: true, force: true});
  }
});
