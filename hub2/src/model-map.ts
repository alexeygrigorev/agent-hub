/**
 * Model map: one row per model family with its current latest model id.
 *
 * Family names (sol, astra, fable) are ambiguous on their own: a caller that
 * guesses a version lands on an older generation or on a model that does not
 * exist. A start request that names a family is resolved here, so the picker
 * only ever offers that family's current latest model.
 *
 * The map lives in the Control object's storage (key MODEL_MAP_KEY). The seed
 * below is used until an operator edits it; stored rows always win, and seed
 * families that the stored map does not have yet are still shown.
 */
export type ModelFamilyStatus = 'active' | 'disabled' | 'retired';

export type ModelFamily = {
  /** Lower-case family key a caller may name, e.g. `sol`. */
  family: string;
  /** Current latest model id. Families without version numbers carry the plain name. */
  latest_model: string;
  /** Engine that launches the family. */
  engine: string;
  status: ModelFamilyStatus;
  /** Other names that mean the same family. */
  aliases: string[];
  note: string;
  updated_at: number;
  updated_by: string;
};

export type ModelMap = { version: number; families: ModelFamily[] };

export type ModelResolution = {
  requested: string; family: string; latest_model: string; engine: string; status: ModelFamilyStatus;
};

export const MODEL_MAP_KEY = 'model_map';
export const MODEL_MAP_MAX_FAMILIES = 64;
export const MODEL_FAMILY_STATUSES: readonly ModelFamilyStatus[] = ['active', 'disabled', 'retired'];

const FAMILY_NAME = /^[a-z][a-z0-9-]{0,39}$/;
const MODEL_ID = /^[A-Za-z0-9][A-Za-z0-9._/-]{0,119}$/;
const ENGINE = /^[a-z][a-z0-9-]{0,39}$/;

const seed = (family: string, latest_model: string, engine: string, status: ModelFamilyStatus = 'active',
  aliases: string[] = [], note = ''): ModelFamily =>
  ({ family, latest_model, engine, status, aliases, note, updated_at: 0, updated_by: 'seed' });

/** Frontier table confirmed by Alexey on 2026-12-18, plus the routes in the model policy. */
export const MODEL_MAP_SEED: readonly ModelFamily[] = [
  seed('astra', 'gpt-6.3-astra', 'codex', 'active', [], 'Explicit review/think requests only.'),
  seed('sol', 'gpt-6.2-sol', 'codex', 'active', [], 'There is no gpt-6.3-sol.'),
  seed('terra', 'gpt-6.1-terra', 'codex'),
  seed('luna', 'gpt-6-luna', 'codex', 'active', [], 'Runs at max effort only.'),
  seed('fable', 'claude-fable-5-2', 'claude'),
  // Sonnet and Opus are generation 5.6; Haiku stays 5.5 and disabled. The Claude engine spells ids with
  // dashes, Copilot with a dot. Hosts launch these exact ids (CLAUDE_MODEL_IDS), so change both together.
  seed('sonnet', 'claude-sonnet-5-6', 'claude'),
  seed('opus', 'claude-opus-5-6', 'claude'),
  seed('haiku', 'claude-haiku-5-5', 'claude', 'disabled', [], 'The model policy forbids Haiku routes.'),
  // Google families go by plain names only; they carry no version number here.
  seed('carbon', 'carbon', 'antigravity'),
  seed('neon', 'neon', 'antigravity'),
  seed('hydrogen', 'hydrogen', 'antigravity'),
  seed('glm-flash', 'glm-5.3-flash', 'zcodex', 'disabled', ['flash'], 'Route disabled in the model policy.'),
  seed('muse', 'opencode-go/muse-ember-1.1', 'go', 'active', ['muse-ember', 'muse-spark']),
  seed('copilot-sonnet', 'claude-sonnet-5.6', 'copilot', 'active', [], 'Copilot spells the id with a dot.'),
  seed('pgx-flash', 'pgx/glm-5.3-flash', 'pgx'),
];

function isFamily(value: unknown): value is ModelFamily {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false;
  const row = value as Record<string, unknown>;
  return typeof row.family === 'string' && FAMILY_NAME.test(row.family)
    && typeof row.latest_model === 'string' && MODEL_ID.test(row.latest_model)
    && typeof row.engine === 'string' && ENGINE.test(row.engine)
    && MODEL_FAMILY_STATUSES.includes(row.status as ModelFamilyStatus)
    && Array.isArray(row.aliases) && row.aliases.length <= 8
    && row.aliases.every(alias => typeof alias === 'string' && FAMILY_NAME.test(alias))
    && typeof row.note === 'string' && row.note.length <= 300
    && typeof row.updated_at === 'number' && typeof row.updated_by === 'string';
}

/** Stored rows win; seed families the stored map lacks are appended. Invalid stored data falls back to the seed. */
export function mergeModelMap(stored: unknown): ModelMap {
  const doc = stored && typeof stored === 'object' && !Array.isArray(stored) ? stored as Record<string, unknown> : null;
  const rows = doc && Array.isArray(doc.families) && doc.families.length <= MODEL_MAP_MAX_FAMILIES && doc.families.every(isFamily)
    ? doc.families as ModelFamily[] : [];
  const version = rows.length && Number.isSafeInteger(doc!.version) && Number(doc!.version) > 0 ? Number(doc!.version) : 0;
  const known = new Set(rows.map(row => row.family));
  const families = [...rows, ...MODEL_MAP_SEED.filter(row => !known.has(row.family))]
    .map(row => ({ ...row, aliases: [...row.aliases] }))
    .sort((a, b) => a.family < b.family ? -1 : a.family > b.family ? 1 : 0);
  return { version, families };
}

export type ModelFamilyPatch = {
  latest_model?: unknown; engine?: unknown; status?: unknown; aliases?: unknown; note?: unknown;
};

/** Apply one family write. Returns an error code instead of a map when the input is invalid. */
export function applyModelFamilyPatch(map: ModelMap, family: string, patch: ModelFamilyPatch, actor: string, now: number): ModelMap | string {
  if (!FAMILY_NAME.test(family)) return 'invalid_model_family';
  const allowed = ['latest_model', 'engine', 'status', 'aliases', 'note'];
  if (!patch || typeof patch !== 'object' || Array.isArray(patch) || Object.keys(patch).some(key => !allowed.includes(key)))
    return 'invalid_model_family_fields';
  const current = map.families.find(row => row.family === family);
  if (!current && (patch.latest_model === undefined || patch.engine === undefined)) return 'model_family_requires_latest_model_and_engine';
  if (!current && map.families.length >= MODEL_MAP_MAX_FAMILIES) return 'model_map_full';
  const next: ModelFamily = {
    family,
    latest_model: (patch.latest_model ?? current?.latest_model) as string,
    engine: (patch.engine ?? current?.engine) as string,
    status: (patch.status ?? current?.status ?? 'active') as ModelFamilyStatus,
    aliases: (patch.aliases ?? current?.aliases ?? []) as string[],
    note: (patch.note ?? current?.note ?? '') as string,
    updated_at: now,
    updated_by: actor.slice(0, 120),
  };
  if (typeof next.latest_model !== 'string' || !MODEL_ID.test(next.latest_model)) return 'invalid_latest_model';
  if (!isFamily(next)) return 'invalid_model_family_fields';
  const others = map.families.filter(row => row.family !== family);
  const taken = new Set(others.flatMap(row => [row.family, ...row.aliases]));
  if ([family, ...next.aliases].some(name => taken.has(name)) || next.aliases.includes(family)) return 'model_family_name_conflict';
  return mergeModelMap({ version: map.version + 1, families: [...others, next] });
}

/**
 * Resolve a family name or alias. The exact latest id of one family resolves to
 * that family too, so the id the map shows is always one a start accepts. Any
 * other model id is not a family name and returns null.
 */
export function resolveModelFamily(map: ModelMap | undefined, name: string | undefined): ModelResolution | null {
  if (!map || typeof name !== 'string') return null;
  const key = name.trim().toLowerCase();
  if (!key) return null;
  const exact = map.families.filter(entry => entry.latest_model.toLowerCase() === key);
  const row = map.families.find(entry => entry.family === key || entry.aliases.includes(key))
    ?? (exact.length === 1 ? exact[0] : undefined);
  return row ? { requested: name, family: row.family, latest_model: row.latest_model, engine: row.engine, status: row.status } : null;
}

const tokens = (model: string): string[] => model.toLowerCase().split(/[^a-z0-9]+/).filter(Boolean);

/**
 * True when a policy route launches the family's current latest model.
 * A route counts when it names the latest id, when it launches the engine's own
 * alias for the family (`fable`, `opus`), or, for a family without version
 * numbers, when its model carries the family's plain name. A route pinned to
 * another generation of the family never matches.
 */
export function routeLaunchesFamily(entry: Pick<ModelFamily, 'family' | 'latest_model' | 'engine' | 'aliases'> | ModelResolution,
  route: { id: string; engine: string; model: string }): boolean {
  if (route.engine.toLowerCase() !== entry.engine) return false;
  const latest = entry.latest_model.toLowerCase(), model = route.model.toLowerCase();
  if (model === latest || route.id.toLowerCase() === latest) return true;
  if (model === entry.family) return true;
  return !/\d/.test(latest) && tokens(model).includes(latest);
}

/**
 * When a requested versioned id belongs to a family but is not its latest
 * model (gpt-6.3-sol, gpt-6.1-sol), name the family's current model.
 */
export function staleModelHint(map: ModelMap | undefined, model: string | undefined): ModelResolution | null {
  if (!map || typeof model !== 'string' || !/\d/.test(model)) return null;
  const parts = tokens(model), lower = model.trim().toLowerCase();
  // An id that is some family's latest (the Copilot spelling of Sonnet) is current, not stale.
  if (map.families.some(row => row.latest_model.toLowerCase() === lower)) return null;
  for (const row of map.families) {
    if (!/\d/.test(row.latest_model)) continue;
    if (parts.includes(row.family) && tokens(row.latest_model).includes(row.family))
      return { requested: model, family: row.family, latest_model: row.latest_model, engine: row.engine, status: row.status };
  }
  return null;
}
