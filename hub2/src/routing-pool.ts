/// <reference types="node" />
// Production SHA-256 uses the Node builtin; the standalone Hub2 typecheck
// otherwise loads only Workers globals. @types/node is already a dependency.
import { createHash } from 'node:crypto';
import { HttpError } from './http';
import { explicitLunaIntent, filterLatestModelGenerations, isLunaModel, matchesModelIntent, isDeepWorkModel, isElevatedEffort, isExplicitOnlyModel, isModelPolicyCandidateAllowed, isNeonPinnedOnlyModel, isNonDefaultEffort, isOrdinaryWorkModel, isStrongModel, isThinkOnlyModel } from './model-policy';
import { allowsAstra, sessionPurpose, type SessionPurpose } from './session-purpose';
import {modelConstraintsAllow,normalizeModelConstraint,type ModelConstraint} from './intake-model-constraints';
import { resolveModelFamily, routeLaunchesFamily, staleModelHint, type ModelMap, type ModelResolution } from './model-map';

export type Candidate = { id: string; engine: string; model: string; effort?: string; account_id: string; weight: number; capabilities: string[]; enabled: boolean };
export type AccountView = { read_failed?: boolean; quota_refusal?: {reset_at: number | null}; credential_status?: string; account?: { min_remaining?: number; enabled?: boolean | number } | null; quota?: { remaining?: number; captured_at?: number; valid_until?: number } | null; fresh?: boolean; hosts?: string[]; credential_usable?: boolean };
export type UnhealthyEngineEntry = { engine: string; mode?: 'interactive' | 'headless'; reason: string; detail?: string; session_id?: string; failed_at?: number; gated?: boolean; until?: number };
export type MachineView = { machine_id?: string; engines?: string[]; capabilities?: string[]; connected?: boolean; last_seen?: number; os?: string;
  unhealthy_engines?: UnhealthyEngineEntry[] };
export type PickedRoute = {
  machine_id: string; engine: string; model: string; effort?: string; account_id: string;
  policy_id: string; policy_version: unknown; override_reason: string | null;
  weight: number; quota_remaining: number | null; required_capabilities: string[];
};
export type PickDiagnostics = {
  pool: Array<{ policy_id: string; engine: string; model: string; effort: string | null; weight: number; share: number }>;
  excluded: Array<{ policy_id: string; account_id: string; reason: string }>;
  warnings?: Array<{ account_id: string; reason: 'quota_stale'; captured_at: number | null }>;
  advisories?: Array<{policy_id: string; account_id: string; reason: string}>;
  pool_degraded?: boolean;
  /** Present when the request named a model family that the model map resolved. */
  model_resolution?: ModelResolution;
  share_floor?: { minimum_share: number; applied: boolean; reason: 'pool_too_large' | null };
};
// Base headroom knobs follow model-roulette; Hub adds exploration after Luna clipping.
// OpenAI Codex only: fresh known quota must be strictly above this reserve (AGENTS.md quota gate, fail closed).
const CODEX_RESERVE = 15;
// Orin's Go account (go-orin) keeps a hard assistant reserve: Hub coding sessions
// fail closed at or below this floor (or a higher configured account.min_remaining).
export const GO_ORIN_ASSISTANT_RESERVE = 25;
const MIN_HEADROOM = 5;      // % quota left below which a pool has no headroom
// Intake f4575aca: Antigravity's weekly quota reads coarse — 0.4% left is
// already unusable (the next start reports "Individual quota reached"). A
// fresh observation at or below this floor is exhaustion, not headroom. The
// operator's account.min_remaining still raises the floor, never lowers it.
const ENGINE_EXHAUSTED_FLOOR: Record<string, number> = { antigravity: 2, gemini: 2 };
// A fresh, valid observation at or below the account floor (account.min_remaining,
// default 0). It is the quota projection's `exhausted` state and the managed
// admission's `quota_exhausted`. Stale, unknown or invalidated observations never qualify.
export const QUOTA_EXHAUSTED = 'quota_exhausted';
const DEEP_BIAS = 3;         // opus/sol multiplier for tier deep/complex/serious
const NEUTRAL_QUOTA = 50;    // unknown observations get a neutral weight, never fabricated quota
const MIN_SHARE = 0.03;     // per eligible candidate; the remaining mass follows headroom
const QUOTA_MAX_AGE_MS = 30 * 60 * 1000;
const DEEP_TIERS = new Set(['deep', 'complex', 'serious']);
export type PickInput = {
  /** ProjectDO-derived intake ancestry; never a start-body preference. */
  model_constraints?: ModelConstraint[];
  purpose?: SessionPurpose;
  /** Server-authorized explicit central delivery, never inferred from a capability hint. */
  managed_credential_label?: 'hub-claude';
  machine_id?: string; engine?: string; model?: string; effort?: string; override_reason?: string;
  /** Hub recovery must not reuse a route with an active engine health failure. */
  require_healthy_engine?: boolean;
  /** Hub workshop webhooks can repick on their configured host before dispatch. */
  workshop_preparation_fallback?: true;
  /** Hub recovery can lift its inherited host pin and use a portable workspace. */
  host_fallback?: { workspace: string; repository_clone_url?: string };
  tier?: string; interactive: boolean; with_goal?: boolean; required_capabilities?: string[]; exclude_policy_ids?: string[];
  /** Launch workspace: a label or an absolute path on the target host. */
  workspace?: string;
  /** Only Hub's authenticated full start probe needs native tool-output proof. */
  start_canary?: boolean;
  /** Registry origin a repo-clone:v1 host may clone when no host has the qualified checkout. */
  repository_clone_url?: string;
};

// Match scripts/hub_start_canary.py output_has_marker. Plain assistant
// output (including silent Copilot) cannot prove a command ran.
const CANARY_CAPTURE_ENGINES = new Set(['codex','zai','zcodex','go','claude','antigravity']);
const REPOSITORY_IDENTITY_CAPABILITY = 'repo-identity:v1';
const REPOSITORY_CLONE_CAPABILITY = 'repo-clone:v1';
// Intake 6b3b340c (operation 35e2b548:0): hosts with the orchestrate
// workspace fix advertise purpose:orchestrate:v1. Orchestrate runs in place
// (no intake worktree); old hosts refuse it as invalid_session_purpose.
export const ORCHESTRATE_PURPOSE_CAPABILITY = 'purpose:orchestrate:v1';
// Freelance marketplace applies need the desktop Chrome main profile and the
// Agent Browser Bridge. Both are desktop-only advertisements: hetzner-aplexer
// has neither, DESKTOP-FP4OP26 has both. Such intakes are pinned to capable
// hosts and wait blocked instead of falling back (intake c89c47a4).
export const DESKTOP_BROWSER_CAPABILITIES = ['browser:orin-chrome', 'tool:agent-browser'] as const;
export function requiresDesktopBrowser(required: string[] | undefined): boolean {
  return !!required && (required.includes('browser:orin-chrome') || required.includes('tool:agent-browser'));
}
export function isDesktopBrowserIntake(title: unknown, text?: unknown, requiredCaps?: unknown): boolean {
  if (typeof title === 'string' && title.startsWith('Freelance apply:')) return true;
  if (Array.isArray(requiredCaps) && requiredCaps.some((c) => c === 'browser:orin-chrome' || c === 'tool:agent-browser')) return true;
  if (typeof text === 'string' && (/Agent Browser Bridge/i.test(text) || /Chrome main profile/i.test(text))) return true;
  return false;
}
const QUALIFIED_REPOSITORY_WORKSPACE = /^repo-[0-9a-f]{59}$/i;
function isQualifiedRepositoryWorkspace(value: string | undefined): boolean {
  return !!value && QUALIFIED_REPOSITORY_WORKSPACE.test(value);
}
export function isOrchestratePurpose(purpose: unknown): boolean {
  return purpose === 'orchestrate';
}
function requiredCapabilitiesFor(input: PickInput): string[] {
  return [...new Set([
    input.interactive ? 'interactive' : 'headless',
    ...(input.with_goal ? ['goal'] : []),
    ...(isQualifiedRepositoryWorkspace(input.workspace) ? [REPOSITORY_IDENTITY_CAPABILITY] : []),
    ...(isOrchestratePurpose(input.purpose) ? [ORCHESTRATE_PURPOSE_CAPABILITY] : []),
    ...(input.required_capabilities || []),
  ])];
}

// Additive closed capability string: never reinterpret old interactive:<engine>
// as absence of headless. Multiple complete declarations intersect conservatively.
export function declaredEngineModes(machine: { capabilities?: string[] } | undefined, engine: string): string[] | null {
  if (!/^[A-Za-z0-9_.-]{1,48}$/.test(engine)) return null;
  const prefix = `modes:v1:${engine}:`;
  const declarations = (machine?.capabilities || []).filter(value => value.startsWith(prefix))
    .map(value => value.slice(prefix.length)).filter(bits => ['h', 'i', 'hi'].includes(bits));
  if (!declarations.length) return null;
  return ['headless', 'interactive'].filter((mode, index) => declarations.every(bits => bits.includes(index === 0 ? 'h' : 'i')));
}

export function hostSupportsEngineMode(machine: { capabilities?: string[]; engines?: string[] } | undefined, engine: string, mode: 'headless' | 'interactive'): boolean {
  if (!machine) return false;
  const modes = declaredEngineModes(machine, engine);
  if (modes !== null) return modes.includes(mode);
  const capabilities = machine.capabilities || [];
  return capabilities.includes(mode) || capabilities.includes(`${mode}:${engine}`);
}

export type RoutingPolicy = {version: unknown; candidates: Candidate[]; model_map?: ModelMap};
export type RoutingSnapshot = {policy: RoutingPolicy; accounts: Map<string, AccountView>; machines: Map<string, MachineView>; observed_at: number};

/** Expired, invalidated or unproved observations never become current headroom. */
function currentQuota(view: AccountView | undefined, now: number): number | null {
  const quota = view?.quota;
  if (view?.fresh !== true || !quota || typeof quota.remaining !== 'number'
      || !Number.isFinite(quota.remaining) || quota.remaining < 0 || quota.remaining > 100
      || !Number.isSafeInteger(quota.captured_at) || !Number.isSafeInteger(quota.valid_until)
      || quota.captured_at! < 0 || quota.captured_at! > now + 5000
      || now - quota.captured_at! >= QUOTA_MAX_AGE_MS || quota.valid_until! <= now
      || quota.valid_until! < quota.captured_at! || quota.valid_until! > quota.captured_at! + 3600000) return null;
  return quota.remaining;
}

/** Accounts and policies a `model_quota_exhausted` refusal names; [] for any other detail. */
export function quotaExhaustedRefusal(detail: unknown): PickDiagnostics['excluded'] {
  try {
    const parsed: unknown = typeof detail === 'string' ? JSON.parse(detail) : detail;
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return [];
    const { reason, excluded } = parsed as { reason?: unknown; excluded?: unknown };
    if (reason !== QUOTA_EXHAUSTED || !Array.isArray(excluded)) return [];
    return excluded.flatMap((row: unknown) => {
      const entry = row && typeof row === 'object' ? row as { policy_id?: unknown; account_id?: unknown } : {};
      return typeof entry.policy_id === 'string' && typeof entry.account_id === 'string'
        ? [{ policy_id: entry.policy_id, account_id: entry.account_id, reason: QUOTA_EXHAUSTED }] : [];
    });
  } catch { return []; }
}

export function weightedChoice<T>(values: Array<{ value: T; weight: number }>, random = Math.random): T {
  const total = values.reduce((sum, row) => sum + row.weight, 0);
  if (!values.length || !Number.isFinite(total) || total <= 0) throw new HttpError('model_policy_unavailable', 503);
  let draw = random() * total;
  for (const row of values) {
    draw -= row.weight;
    if (draw < 0) return row.value;
  }
  return values[values.length - 1].value;
}

/** An exact model name is an explicit pick of that one variant only when no other candidate shares the name (so `opus` never admits opus-high). */
function exactUniqueModel(policy: RoutingPolicy, candidate: Candidate, model?: string): boolean {
  return !!model && model === candidate.model && policy.candidates.filter(c => c.model === model).length === 1;
}

export function eligibleCandidates(policy: RoutingPolicy, input: PickInput): Candidate[] {
  if(input.model_constraints!==undefined&&(!Array.isArray(input.model_constraints)||input.model_constraints.length>32))
    throw new HttpError('invalid_model_constraints',400);
  const constraints=(input.model_constraints??[]).map(value=>{
    const constraint=normalizeModelConstraint(value);
    if(!constraint)throw new HttpError('invalid_model_constraints',400);
    return constraint;
  });
  const purpose = sessionPurpose(input.purpose);
  if(input.managed_credential_label!==undefined&&(input.managed_credential_label!=='hub-claude'
    ||input.engine!=='claude'||input.model!=='opus'||input.effort!=='medium'||input.interactive||input.with_goal))
    throw new HttpError('invalid_managed_credential_route',400);
  if (input.model && /astra/i.test(input.model) && !allowsAstra(purpose))
    throw new HttpError('astra_not_for_implementation', 400);
  if (input.with_goal && !input.interactive) throw new HttpError('goal_requires_interactive', 400);
  const override = !!(input.machine_id || input.engine || input.model || input.effort);
  if (input.override_reason && input.override_reason.length > 500)
    throw new HttpError('invalid_override_reason', 400);
  const required = requiredCapabilitiesFor(input);
  if (required.length > 32 || required.some(value => typeof value !== 'string' || !value || value.length > 80))
    throw new HttpError('invalid_required_capabilities', 400);

  if (!Array.isArray(policy.candidates) || !policy.candidates.length || policy.candidates.length > 32)
    throw new HttpError('model_policy_unconfigured', 503);
  // A family name (sol, astra, fable) means that family's current latest model
  // and nothing else: routes pinned to another generation never match it.
  const resolution = resolveModelFamily(policy.model_map, input.model);
  if (resolution && resolution.status !== 'active')
    throw new HttpError('model_family_not_active', 400,
      `${resolution.family} is ${resolution.status} in the model map (latest ${resolution.latest_model})`);
  const named = (candidate: Candidate) => resolution ? routeLaunchesFamily(resolution, candidate)
    : input.model === candidate.id || input.model === candidate.model;
  const requestedThinkOnly = input.model && policy.candidates.find(candidate =>
    named(candidate) && isThinkOnlyModel(candidate));
  if (requestedThinkOnly && purpose !== 'think')
    throw new HttpError('think_only_model_requires_think_purpose', 400);
  if (input.model && !allowsAstra(purpose) && policy.candidates.some(candidate =>
    named(candidate) && isExplicitOnlyModel(candidate)))
    throw new HttpError('astra_not_for_implementation', 400);
  const lunaRequested = explicitLunaIntent(policy.candidates, input.model);
  const excluded=new Set(input.exclude_policy_ids||[]);
  const deep = DEEP_TIERS.has((input.tier || '').toLowerCase());
  const ordinaryAutomatic = !input.model && !allowsAstra(purpose) && !deep;
  const candidates = policy.candidates.filter(candidate => candidate.enabled && !excluded.has(candidate.id)
    && (!input.start_canary || CANARY_CAPTURE_ENGINES.has(candidate.engine))
    && modelConstraintsAllow(candidate,constraints)
    && (!isLunaModel(candidate) || lunaRequested)
    && (!ordinaryAutomatic || isOrdinaryWorkModel(candidate))
    // High effort is opt-in: an explicit --effort, the exact policy id or a deep tier.
    && (!isElevatedEffort(candidate) || input.effort === candidate.effort || input.model === candidate.id || deep || exactUniqueModel(policy, candidate, input.model))
    // Every model defaults to medium (Haiku/Luna max); any other effort only when requested by effort, id or exact model.
    && (!isNonDefaultEffort(candidate) || input.effort === candidate.effort || input.model === candidate.id || exactUniqueModel(policy, candidate, input.model) || deep)
    && (!isThinkOnlyModel(candidate) || purpose === 'think' && !!input.model && named(candidate))
    && (!isExplicitOnlyModel(candidate) || allowsAstra(purpose))
    && (!isNeonPinnedOnlyModel(candidate) || !!input.model && (input.model === candidate.id || input.model === candidate.model))
    && (candidate.id !== 'claude-fable-5-2' || named(candidate))
    && (!isExplicitOnlyModel(candidate) || (override && !!input.model && named(candidate)))
    && isModelPolicyCandidateAllowed(candidate)
    && (input.managed_credential_label===undefined||candidate.account_id==='claude')
    && (!input.engine || input.engine === candidate.engine)
    && (!input.model || (resolution ? routeLaunchesFamily(resolution, candidate) : matchesModelIntent(candidate, input.model)))
    && (!input.effort || input.effort === candidate.effort));
  if (!candidates.length) {
    const stale = resolution ? null : staleModelHint(policy.model_map, input.model);
    throw new HttpError('model_policy_unavailable', 503, resolution
      ? `${resolution.requested} resolves to ${resolution.latest_model} (${resolution.engine}); no enabled policy route launches it for this request`
      : stale ? `${stale.requested} is not the current ${stale.family} model; the latest is ${stale.latest_model}` : undefined);
  }

  return input.model ? candidates : filterLatestModelGenerations(candidates);
}

export function buildRoutingPool(snapshot: RoutingSnapshot, input: PickInput) {
  const policy = snapshot.policy, candidates = eligibleCandidates(policy, input);
  const resolution = resolveModelFamily(policy.model_map, input.model);
  const accounts = snapshot.accounts, machines = snapshot.machines;
  const accountIds = [...new Set(candidates.map(candidate => candidate.account_id))];
  const ids = new Set([...machines.keys()].sort());
  const override = !!(input.machine_id || input.engine || input.model || input.effort);
  const required = requiredCapabilitiesFor(input);
  for (const id of ids) if (machines.get(id)?.connected !== true) ids.delete(id);
  if (input.machine_id && !ids.has(input.machine_id) || !ids.size)
    throw new HttpError('no_connected_host', 503, JSON.stringify({machines:[...machines].map(([id,machine])=>({machine_id:id,connected:machine.connected===true,last_seen:machine.last_seen??null,age_ms:typeof machine.last_seen==='number'?Math.max(0,snapshot.observed_at-machine.last_seen):null}))}));

  // An absolute workspace path exists only on hosts of its own path family: never offer /home/... to a
  // Windows host or C:\... to a Linux one. A host with a known foreign OS is never a candidate, pinned or not;
  // hosts that advertise no OS are not eligible for an absolute path. With no compatible host the start refuses (a recovery with a
  // portable workspace relocates instead) rather than sending a path the host rejects as invalid_workspace.
  const family = !input.workspace ? null : (/^[A-Za-z]:[\\/]/.test(input.workspace) || /^(?:\/\/|\\\\)[^/\\]/.test(input.workspace)) ? 'windows' : input.workspace.startsWith('/') ? 'posix' : null;
  if (family) {
    const fits = [...ids].filter(id => {
      const os = (machines.get(id)?.os || '').toLowerCase().replace(/^unknown$/, '');
      return !!os && (os === 'windows') === (family === 'windows');
    });
    if (!fits.length || (input.machine_id && !fits.includes(input.machine_id)))
      throw new HttpError('workspace_host_os_mismatch', 409,
        `workspace path is a ${family} path and no eligible host runs that OS: ${[...ids].map(id => `${id}=${machines.get(id)?.os || 'unknown'}`).join(', ')}`);
    for (const id of [...ids]) if (!fits.includes(id)) ids.delete(id);
  }

  // Headroom weight per candidate; luna is one option among many, so it never outweighs the mean of the others.
  const deep = DEEP_TIERS.has((input.tier || '').toLowerCase());
  const quotaNow = snapshot.observed_at;
  const observations = new Map(accountIds.map(id => [id, currentQuota(accounts.get(id), quotaNow)]));
  const warnings: NonNullable<PickDiagnostics['warnings']> = accountIds.filter(id => observations.get(id) === null).map(id => {
    const captured = accounts.get(id)?.quota?.captured_at;
    return { account_id: id, reason: 'quota_stale', captured_at: Number.isSafeInteger(captured) && captured! >= 0 ? captured! : null };
  });
  const headroom = (candidate: Candidate): number | null => observations.get(candidate.account_id) ?? null;
  // Hard exclusions before any advisory narrowing: missing/stale/invalid/<=reserve quota
  // for Codex and go-orin, and a confirmed exhausted account for every other engine,
  // never survive, and no override, explicit route or exhausted pool restores it.
  // Positive headroom on the other engines (including ZAI/zcodex runtimes) keeps the
  // advisory MIN_HEADROOM semantics: this adds no reserve above the account floor.
  const goOrinMin = accounts.get('go-orin')?.account?.min_remaining;
  const goOrinReserve = Math.max(
    GO_ORIN_ASSISTANT_RESERVE,
    typeof goOrinMin === 'number' && Number.isFinite(goOrinMin) ? goOrinMin : 0,
  );
  const exhaustedFloor = (candidate: Candidate): number => {
    const minimum = accounts.get(candidate.account_id)?.account?.min_remaining;
    const configured = typeof minimum === 'number' && Number.isFinite(minimum) ? minimum : 0;
    // Intake f4575aca: antigravity/gemini is exhausted below 2%, not 0%.
    const engineFloor = ENGINE_EXHAUSTED_FLOOR[candidate.engine.toLowerCase()]
      ?? ENGINE_EXHAUSTED_FLOOR[candidate.account_id.toLowerCase()] ?? 0;
    return Math.max(configured, engineFloor);
  };
  // A failed read can hide a durable refusal, unlike a readable account
  // with no fresh quota poll. Guard every route sharing that Gemini account.
  const geminiAccounts = new Set(policy.candidates
    .filter(row => row.engine === 'antigravity' || row.engine === 'gemini')
    .map(row => row.account_id));
  const reserveReason = (candidate: Candidate): string | null => {
    const account = accounts.get(candidate.account_id);
    if (account?.read_failed && geminiAccounts.has(candidate.account_id)) return 'account_read_failed';
    if (candidate.engine === 'codex') return (headroom(candidate) ?? -1) > CODEX_RESERVE ? null : 'codex_reserve';
    if (candidate.account_id === 'go-orin') return (headroom(candidate) ?? -1) > goOrinReserve ? null : 'assistant_reserve';
    const refusal = account?.quota_refusal;
    if (refusal && (refusal.reset_at === null || refusal.reset_at > quotaNow)) return QUOTA_EXHAUSTED;
    // Older machines only published an engine gate. While rolling out, a
    // refusal on an approved host also excludes its peers on the same account.
    if ((candidate.engine === 'antigravity' || candidate.engine === 'gemini')
      && account?.hosts?.some(id => machines.get(id)?.unhealthy_engines?.some(entry =>
        entry.engine === candidate.engine && entry.reason === QUOTA_EXHAUSTED
        && (entry.gated || (entry.until ?? 0) > quotaNow)))) return QUOTA_EXHAUSTED;
    const left = headroom(candidate);
    // reset_at is the earliest window reset, not the binding window's: only the
    // observation's own freshness ends a confirmed zero.
    return left !== null && left <= exhaustedFloor(candidate) ? QUOTA_EXHAUSTED : null;
  };
  const reserveDropped: PickDiagnostics['excluded'] = [];
  const live: Candidate[] = [];
  for (const candidate of candidates) {
    const blocked = reserveReason(candidate);
    if (blocked) reserveDropped.push({ policy_id: candidate.id, account_id: candidate.account_id, reason: blocked });
    else live.push(candidate);
  }
  if (!live.length) {
    // Name confirmed exhaustion so the refusal is observable and a Hub route repeat can switch.
    if (reserveDropped.every(row => row.reason === QUOTA_EXHAUSTED))
      throw new HttpError('model_quota_exhausted', 503, JSON.stringify({ reason: QUOTA_EXHAUSTED, excluded: reserveDropped }));
    throw new HttpError('model_policy_unavailable', 503);
  }
  const managedCentral=input.managed_credential_label==='hub-claude';
  const dropped: PickDiagnostics['excluded'] = [], advisories: NonNullable<PickDiagnostics['advisories']> = [];
  const centralReady = (candidate: Candidate): boolean => {
    const view = accounts.get(candidate.account_id);
    return view?.credential_usable === true && view.account?.enabled !== false && view.account?.enabled !== 0;
  };
  // A host observation is scoped to the exact checked Linux cwd, never to
  // every project using an installed engine. Labels and cold contexts are unknown.
  const contextHash = input.workspace?.startsWith('/') ? createHash('sha256').update(
    JSON.stringify(['hub2-local-auth-context-v1',input.workspace])).digest('base64url') : null;
  const localMissing = (candidate:Candidate,id:string):boolean => !managedCentral && !!contextHash
    && candidate.engine==='claude' && candidate.account_id==='claude'
    && (machines.get(id)?.capabilities || []).some(flag => {
      const match = /^auth:missing:l:([hi]):claude:([A-Za-z0-9_-]{43}):([1-9][0-9]{0,9})$/.exec(flag);
      if (!match || match[1] !== (input.interactive?'i':'h') || match[2] !== contextHash) return false;
      const age = snapshot.observed_at - Number(match[3])*1000;
      return Number.isFinite(age) && age >= -5000 && age <= 60000;
    });
  const local = (candidate: Candidate, id: string): boolean => !managedCentral && !localMissing(candidate,id) && machines.get(id)?.engines?.includes(candidate.engine) === true
    && machines.get(id)?.capabilities?.includes(`credentials:local:${input.interactive ? 'interactive' : 'headless'}:${candidate.engine}:${candidate.account_id}`) === true;
  const hostsFor = (candidate: Candidate): string[] => {
    const advertised = [...ids].filter(id => machines.get(id)?.engines?.includes(candidate.engine));
    const approved = advertised.filter(id => accounts.get(candidate.account_id)?.hosts?.includes(id));
    // Central credential delivery approval does not constrain host-owned logins.
    if (input.machine_id) return advertised.filter(id => id === input.machine_id);
    if (!approved.length) return advertised;
    return managedCentral ? approved : advertised.filter(id => approved.includes(id) || local(candidate,id));
  };
  dropped.push(...reserveDropped);
  const scored = live.flatMap(candidate => {
    const originalHosts = hostsFor(candidate);
    if (!originalHosts.length) {
      dropped.push({policy_id:candidate.id,account_id:candidate.account_id,reason:'engine_not_advertised'});
      return [];
    }
    const left = headroom(candidate);
    const effectiveLeft = left === null ? NEUTRAL_QUOTA
      : candidate.account_id === 'go-orin' ? Math.max(0.01, left - goOrinReserve)
      : Math.max(0.01, left);
    const base = Math.max(0.0001, candidate.weight) * effectiveLeft * (deep && isDeepWorkModel(candidate) ? DEEP_BIAS : 1);
    const observedHosts = originalHosts.filter(id=>!localMissing(candidate,id));
    const hosts = observedHosts.length ? observedHosts : originalHosts;
    const localHosts = observedHosts.filter(id => local(candidate,id));
    const knownLocalMissing = originalHosts.length>0 && observedHosts.length===0;
    const enabled = accounts.get(candidate.account_id)?.account?.enabled;
    const isSelfHostedNoAuth = candidate.engine === 'pgx';
    return [{ candidate, left, base, hosts: !centralReady(candidate) && localHosts.length ? localHosts : hosts,
      credentialObserved: managedCentral
        ? centralReady(candidate)&&hosts.some(id=>(accounts.get(candidate.account_id)?.hosts||[]).includes(id))
        : !knownLocalMissing && enabled !== false && enabled !== 0 && (isSelfHostedNoAuth || centralReady(candidate) || localHosts.length > 0), localHosts,knownLocalMissing }];
  });
  if (!scored.length) {
    const engines = [...new Set(live.map(candidate => candidate.engine))];
    const advertisedOn = [...ids].filter(id => machines.get(id)?.engines?.some(engine => engines.includes(engine)));
    throw new HttpError('engine_not_advertised', 503, JSON.stringify({
      machines: input.machine_id ? [input.machine_id] : [...ids], engines, advertised_on: advertisedOn,
      ...(engines.length === 1 ? {engine: engines[0]} : {}),
    }));
  }
  // Advisory observations narrow the pool when at least one route survives.
  const narrow = (rows: typeof scored, keep: (row: typeof scored[number]) => boolean, reason: (row: typeof scored[number]) => string) => {
    const kept = rows.filter(keep);
    for (const row of rows.filter(row => !keep(row))) (kept.length ? dropped : advisories).push({
      policy_id:row.candidate.id, account_id:row.candidate.account_id, reason:reason(row),
    });
    return kept.length ? kept : rows;
  };
  // A complete engine declaration is actual mode support, not an advisory
  // credential/health observation. A known denial cannot be restored by narrow().
  const mode = input.interactive ? 'interactive' : 'headless';
  let pool = scored.map(row => ({...row, hosts:row.hosts.filter(id => {
    const modes = declaredEngineModes(machines.get(id), row.candidate.engine);
    return modes === null || modes.includes(mode);
  })})).filter((row, index) => {
    const denied = scored[index].hosts.length > 0 && row.hosts.length === 0;
    if (denied) dropped.push({policy_id:row.candidate.id,account_id:row.candidate.account_id,reason:'capability_not_advertised'});
    return !denied;
  });
  if (!pool.length) throw new HttpError('model_policy_unavailable', 503);
  // Intake 5d958e2d: a host whose interactive launch of an engine produced no
  // native pane (launch_timeout_no_native / launch_failed) is gated for that
  // engine's interactive starts until an interactive start there reaches
  // running. Unlike a time-boxed quarantine this is not advisory: the picker
  // never silently falls back to it. Only an explicit --machine start (the
  // operator's canary) may still target it.
  const interactiveUnproven = (id: string, engine: string) => mode === 'interactive' && input.machine_id !== id
    && (machines.get(id)?.unhealthy_engines || []).some(entry =>
      entry?.engine === engine && entry.mode === 'interactive' && entry.gated === true);
  if (mode === 'interactive') {
    const proven = pool.map(row => ({...row, hosts: row.hosts.filter(id => !interactiveUnproven(id, row.candidate.engine))}));
    const gatedHosts = [...new Set(pool.flatMap(row => row.hosts.filter(id => interactiveUnproven(id, row.candidate.engine))))];
    for (const [index, row] of pool.entries()) if (row.hosts.length > 0 && proven[index].hosts.length === 0)
      dropped.push({policy_id:row.candidate.id,account_id:row.candidate.account_id,reason:'interactive_launch_unproven'});
    pool = proven.filter((row, index) => !(pool[index].hosts.length > 0 && row.hosts.length === 0));
    if (!pool.length) throw new HttpError('interactive_launch_unproven', 503, JSON.stringify({machines: gatedHosts,
      detail: 'interactive launches on these hosts produced no native pane; start with --machine to re-prove one'}));
  }
  // An engine that failed its auth/preflight check on a machine is unhealthy
  // there (intake 62ccfa1e): prefer another route. Recovery requires a healthy route.
  // Active while gated, or until a time-boxed backoff lapses.
  const isUnhealthyEntryActive = (entry: UnhealthyEngineEntry | undefined): boolean =>
    !!entry && (entry.gated === true || (Number.isFinite(Number(entry.until)) && Number(entry.until) > snapshot.observed_at));
  // Legacy and unscoped refusals still gate the reporting host.
  const quotaGatedOn = (id: string, engine: string) => (machines.get(id)?.unhealthy_engines || [])
    .some(entry => entry?.engine === engine && entry?.reason === QUOTA_EXHAUSTED && isUnhealthyEntryActive(entry)
      && (entry.mode === undefined || entry.mode === mode));
  const quotaKept = pool.map(row => ({...row, hosts: row.hosts.filter(id => !quotaGatedOn(id, row.candidate.engine))}));
  const quotaLost = (index: number) => pool[index].hosts.length > 0 && quotaKept[index].hosts.length === 0;
  if (quotaKept.some(row => row.hosts.length > 0)) {
    for (const [index, row] of pool.entries()) if (quotaLost(index))
      dropped.push({policy_id:row.candidate.id,account_id:row.candidate.account_id,reason:QUOTA_EXHAUSTED});
    pool = quotaKept.filter((_row, index) => !quotaLost(index));
  } else if (pool.some(row => row.hosts.length > 0)) {
    // Every surviving route is quota-gated on its engine: refuse with the
    // typed exhaustion code instead of placing work that fails again.
    const gated: PickDiagnostics['excluded'] = [...dropped];
    for (const row of pool) if (row.hosts.length > 0)
      gated.push({policy_id:row.candidate.id,account_id:row.candidate.account_id,reason:QUOTA_EXHAUSTED});
    throw new HttpError('model_quota_exhausted', 503, JSON.stringify({ reason: QUOTA_EXHAUSTED, excluded: gated }));
  }
  const unhealthyOn = (id: string, engine: string) => (machines.get(id)?.unhealthy_engines || [])
    .some(entry => entry?.engine === engine && (entry.mode === undefined || entry.mode === mode) && isUnhealthyEntryActive(entry)
      && !(managedCentral && entry?.reason === 'engine_auth_expired'));
  const authExpiredOn = (id: string, engine: string): boolean => !managedCentral && (
    (machines.get(id)?.unhealthy_engines || []).some(entry =>
      entry?.engine === engine && entry?.reason === 'engine_auth_expired' && isUnhealthyEntryActive(entry))
    || (engine === 'claude' && (machines.get(id)?.capabilities || []).includes('auth:expired:l:claude'))
  );
  // An unreachable self-hosted endpoint cannot serve even a last-resort
  // request. Remove it before deciding whether other failures are advisory.
  pool = pool.filter(({candidate, hosts}) => {
    if (candidate.engine !== 'pgx' || hosts.some(id => !unhealthyOn(id, candidate.engine))) return true;
    dropped.push({policy_id:candidate.id, account_id:candidate.account_id, reason:'engine_unhealthy'});
    return false;
  });
  if (!pool.length) throw new HttpError('engine_unhealthy', 503, JSON.stringify({excluded: dropped}));
  const healthy = pool.map(row => ({...row, hosts: row.hosts.filter(id => !unhealthyOn(id, row.candidate.engine) && !authExpiredOn(id, row.candidate.engine))}));
  const lost = (index: number) => pool[index].hosts.length > 0 && healthy[index].hosts.length === 0;
  if (healthy.some(row => row.hosts.length > 0)) {
    // Name an expired login (every lost host is auth-expired) so the alert carries the relogin path (t4308u).
    for (const [index, row] of pool.entries()) if (lost(index))
      dropped.push({policy_id:row.candidate.id,account_id:row.candidate.account_id,
        reason:row.hosts.every(id => authExpiredOn(id, row.candidate.engine)) ? 'engine_auth_expired' : 'engine_unhealthy'});
    pool = healthy.filter((_row, index) => !lost(index));
  } else {
    if (pool.every(row => row.hosts.length > 0 && row.hosts.every(id => authExpiredOn(id, row.candidate.engine)))) {
      throw new HttpError('engine_auth_expired', 503, JSON.stringify({
        engine: pool[0].candidate.engine,
        machines: [...new Set(pool.flatMap(row => row.hosts))],
      }));
    }
    if (input.require_healthy_engine) throw new HttpError('engine_unhealthy', 503, JSON.stringify({
      routes: pool.map(row => ({engine: row.candidate.engine, machines: row.hosts})),
    }));
    for (const [index, row] of pool.entries()) if (lost(index))
      advisories.push({policy_id:row.candidate.id,account_id:row.candidate.account_id,reason:'engine_unhealthy'});
  }
  // --with-goal is a launch requirement, not a preference (intake baab076a): a picked
  // engine must run where the host advertises goal:<engine>, or the host refuses it with
  // launcher_capability_unavailable. Filter before the advisory narrows so quota/credential
  // preferences choose only among goal-capable routes. Explicit engine/model stay explicit.
  if (input.with_goal === true && !input.engine && !input.model) {
    const goalHosts = (row: typeof scored[number]) => row.hosts.filter(id => {
      const machine = machines.get(id);
      return machine?.engines?.includes(row.candidate.engine) === true
        && machine.capabilities?.includes(`goal:${row.candidate.engine}`) === true;
    });
    const capable = pool.map(row => ({ ...row, hosts: goalHosts(row) })).filter(row => row.hosts.length > 0);
    if (!capable.length) throw new HttpError('goal_capability_unavailable', 503, JSON.stringify({
      candidates: pool.map(row => ({ policy_id: row.candidate.id, engine: row.candidate.engine, hosts: row.hosts })),
    }));
    const kept = new Set(capable.map(row => row.candidate.id));
    for (const row of pool) if (!kept.has(row.candidate.id))
      dropped.push({ policy_id: row.candidate.id, account_id: row.candidate.account_id, reason: 'goal_not_advertised' });
    pool = capable;
  }
  // Intake 6b3b340c (operation 35e2b548:0): purpose=orchestrate is a launch
  // requirement, not a preference. An orchestrate start must land where the
  // host advertises purpose:orchestrate:v1; old hosts refuse it as
  // invalid_session_purpose. Filter before advisory narrows so quota picks
  // only among capable routes, and fail closed with a precise code.
  if (isOrchestratePurpose(input.purpose)) {
    const capableHosts = (row: typeof scored[number]) => row.hosts.filter(id => {
      const machine = machines.get(id);
      return machine?.engines?.includes(row.candidate.engine) === true
        && (machine.capabilities || []).includes(ORCHESTRATE_PURPOSE_CAPABILITY);
    });
    const capable = pool.map(row => ({ ...row, hosts: capableHosts(row) })).filter(row => row.hosts.length > 0);
    if (!capable.length) throw new HttpError('orchestrate_capability_unavailable', 503, JSON.stringify({
      candidates: pool.map(row => ({ policy_id: row.candidate.id, engine: row.candidate.engine, hosts: row.hosts })),
    }));
    const kept = new Set(capable.map(row => row.candidate.id));
    for (const row of pool) if (!kept.has(row.candidate.id))
      dropped.push({ policy_id: row.candidate.id, account_id: row.candidate.account_id, reason: 'orchestrate_not_advertised' });
    pool = capable;
  }
  pool = narrow(pool, row => row.credentialObserved, row => managedCentral
    ? centralReady(row.candidate)?'central_host_not_approved':'central_credentials_unavailable'
    : row.knownLocalMissing?'local_credentials_missing'
    :'credential_' + (accounts.get(row.candidate.account_id)?.credential_status || 'unavailable'));
  pool = narrow(pool, row => row.left === null || row.left >= MIN_HEADROOM, () => 'quota_below_minimum');
  // Capability preference is global: a candidate without a capable host must not
  // survive its own advisory fallback when another candidate can satisfy launch.
  // Apply after the other eligibility observations, so capability hints cannot
  // bring back an account/host already removed by credential or quota preference.
  const compatibleHosts = (row: typeof scored[number]) => row.hosts.filter(id => {
    const machine = machines.get(id), engine = row.candidate.engine;
    const needed = [...required, ...(row.candidate.effort ? ['effort'] : [])];
    const capabilities = machine?.capabilities || [];
    const modes = declaredEngineModes(machine, engine);
    return machine?.engines?.includes(engine) && needed.every(capability =>
      capability.startsWith('os:') ? machine.os?.toLowerCase() === capability.slice(3).toLowerCase()
        : modes !== null && (capability === 'headless' || capability === 'interactive')
          ? modes.includes(capability)
          : capabilities.includes(capability) || capabilities.includes(`${capability}:${engine}`));
  });
  const compatible = new Map(pool.map(row => [row.candidate.id, compatibleHosts(row)]));
  // Desktop-browser work (freelance applies) never falls back: when the
  // request needs the desktop Chrome profile / Agent Browser Bridge, only
  // hosts advertising those capabilities may serve it. Otherwise the start
  // refuses with browser_bridge_unavailable and the intake waits blocked.
  if (requiresDesktopBrowser(required)) {
    const capable = pool.map(row => ({ ...row, hosts: compatible.get(row.candidate.id)! })).filter(row => row.hosts.length > 0);
    if (!capable.length) {
      for (const row of pool) {
        if (!compatible.get(row.candidate.id)!.length) {
          dropped.push({ policy_id: row.candidate.id, account_id: row.candidate.account_id, reason: 'browser_bridge_unavailable' });
        }
      }
      throw new HttpError('browser_bridge_unavailable', 503, JSON.stringify({
        required: [...DESKTOP_BROWSER_CAPABILITIES],
        machines: [...machines.keys()],
        detail: 'freelance apply needs the desktop Chrome main profile / Agent Browser Bridge (browser:orin-chrome, tool:agent-browser); no connected host advertises them',
      }));
    }
    for (const row of pool) {
      if (!compatible.get(row.candidate.id)!.length) {
        dropped.push({ policy_id: row.candidate.id, account_id: row.candidate.account_id, reason: 'browser_bridge_unavailable' });
      }
    }
    pool = capable;
  } else {
    pool = narrow(pool, row => compatible.get(row.candidate.id)!.length > 0, () => 'capability_not_advertised');
    if (pool.some(row => compatible.get(row.candidate.id)!.length > 0))
      pool = pool.map(row => ({...row, hosts: compatible.get(row.candidate.id)!}));
  }
  const hadCompatibleBeforeWorkspace = pool.some(row => (compatible.get(row.candidate.id) || []).length > 0);
  // Ordinary workspace advertisements are optional placement hints. A
  // missing label must not restore an engine excluded by another hard check.
  const label = input.workspace && input.workspace.toLowerCase() !== 'scratch'
    && /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(input.workspace)
    ? `workspace:${input.workspace.toLowerCase()}` : null;
  if (label) {
    const qualifiedRepository = isQualifiedRepositoryWorkspace(input.workspace);
    if (qualifiedRepository) {
      // Repo-only selectors are identities, not optional placement hints. Use
      // only hosts that satisfy the ordinary engine/capability checks and also
      // advertise the exact token; old hosts fail closed with no basename path.
      const restrict = (capability: string) => pool.flatMap(row => {
        const hosts = (compatible.get(row.candidate.id) || []).filter(id =>
          machines.get(id)?.capabilities?.includes(capability));
        return hosts.length ? [{...row, hosts}] : [];
      });
      const checkouts = restrict(label);
      // No existing checkout anywhere: a host that can clone the registry
      // origin under its enrolled root takes the start instead of refusing.
      pool = checkouts.length || !input.repository_clone_url ? checkouts : restrict(REPOSITORY_CLONE_CAPABILITY);
      if (!pool.length) {
        if (hadCompatibleBeforeWorkspace) {
          throw new HttpError('repository_checkout_missing', 400, 'no checkout under enrolled roots; pass --cwd after creating it');
        }
        throw new HttpError('repository_workspace_unavailable', 503);
      }
    } else {
      // Ordinary explicit labels remain advisory: a missing observation must
      // not make every launch capability look unknown or restore an excluded engine.
      const workspaceHosts = new Map(pool.map(row => [row.candidate.id,
        row.hosts.filter(id => machines.get(id)?.capabilities?.includes(label))]));
      pool = narrow(pool, row => workspaceHosts.get(row.candidate.id)!.length > 0, () => 'capability_not_advertised');
      if (pool.some(row => workspaceHosts.get(row.candidate.id)!.length > 0))
        pool = pool.map(row => ({...row, hosts: workspaceHosts.get(row.candidate.id)!}));
    }
  }
  // A deep/complex/serious tier prefers a strong model (Opus, Sol, Argon) and, without an explicit
  // effort, its high-effort route. Applied after every hard and advisory observation, so the
  // preference never restores an excluded route and never refuses when no strong route survives.
  if (deep) pool = narrow(pool, row => isStrongModel(row.candidate), () => 'deep_prefers_strong_model');
  if (deep && !input.effort) pool = narrow(pool, row => isElevatedEffort(row.candidate), () => 'deep_prefers_high_effort');
  // The self-hosted PGX route (intake 82840a54) takes 100% of eligible
  // ordinary traffic while available instead of losing share to MIN_SHARE.
  // Scoped to the pgx engine/account identity, never to a bare weight: other
  // high-weight routes keep their share semantics (a forbidden high-weight
  // model must never be restored by priority). Deep tiers, explicit
  // overrides, desktop-browser pins, and exclusions already narrowed the pool
  // above so unrelated paths are preserved.
  const priority = pool.filter(row => row.candidate.engine === 'pgx'
    && row.candidate.account_id === 'pgx' && row.candidate.weight >= 100);
  if (priority.length > 0 && priority.length < pool.length) {
    for (const row of pool) {
      if (!priority.includes(row))
        dropped.push({ policy_id: row.candidate.id, account_id: row.candidate.account_id, reason: 'priority_route_available' });
    }
    pool = priority;
  }
  for (const row of pool) if (row.localHosts.length) advisories.push({policy_id:row.candidate.id, account_id:row.candidate.account_id, reason:'local_login_unverified'});
  const others = pool.filter(row => !/luna/i.test(row.candidate.model)).map(row => row.base);
  const cap = others.length ? others.reduce((sum, weight) => sum + weight, 0) / others.length : Infinity;
  const weights = new Map(pool.map(row => [row.candidate.id, /luna/i.test(row.candidate.model) ? Math.min(row.base, cap) : row.base]));
  // p_i = MIN_SHARE + (1 - N * MIN_SHARE) * q_i. Apply once per
  // candidate, before host splitting. The affine mix preserves Luna's mean
  // bound and quota ordering, but deliberately replaces exact proportionality.
  // An oversized future pool cannot satisfy the floor: keep starts allowed,
  // retain the original weights, and report that the guarantee is unavailable.
  const residual = 1 - pool.length * MIN_SHARE;
  const shareFloorApplied = residual > 0;
  if (shareFloorApplied) {
    const total = [...weights.values()].reduce((sum, weight) => sum + weight, 0);
    for (const [id, weight] of weights) weights.set(id, MIN_SHARE * total + residual * weight);
  }

  const options: Array<{ value: PickedRoute; weight: number }> = [];
  for (const { candidate, left, hosts: selectedHosts } of pool) {
    for (const machineId of selectedHosts) {
      const weight = weights.get(candidate.id)! / selectedHosts.length;
      options.push({ value: {
        machine_id: machineId, engine: candidate.engine, model: candidate.model,
        ...(candidate.effort ? { effort: candidate.effort } : {}), account_id: candidate.account_id,
        policy_id: candidate.id, policy_version: policy.version,
        override_reason: override ? input.override_reason?.trim() || 'explicit_route' : null,
        weight, quota_remaining: left, required_capabilities: required,
      }, weight });
    }
  }
  if(!options.length)throw new HttpError('model_policy_unavailable',503);
  const total = options.reduce((sum, option) => sum + option.weight, 0);
  const byPolicy = new Map<string, PickDiagnostics['pool'][number]>();
  for (const { value, weight } of options) {
    const row = byPolicy.get(value.policy_id) || { policy_id: value.policy_id, engine: value.engine, model: value.model, effort: value.effort ?? null, weight: 0, share: 0 };
    row.weight += weight; row.share = row.weight / total; byPolicy.set(value.policy_id, row);
  }
  return { options, diagnostics: { pool: [...byPolicy.values()], excluded: dropped, warnings, advisories,
    share_floor: { minimum_share: MIN_SHARE, applied: shareFloorApplied, reason: shareFloorApplied ? null : 'pool_too_large' as const },
    pool_degraded:new Set([...byPolicy.values()].map(row=>row.model)).size < 3,
    ...(resolution ? { model_resolution: resolution } : {}) } };
}
