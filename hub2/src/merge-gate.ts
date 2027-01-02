/** Fail-closed merge evidence for code intakes. GitHub and git inspection is
 * performed by the Hub CLI; Hub validates and journals the evidence, then
 * enforces the same predicate when an intake is accepted. */

export type MergeEvidence = {
  kind: 'merge_gate';
  repository: string;
  pr_url?: string;
  base_ref?: string;
  /** Resolved default branch of the repository (main, master, or a custom name). */
  default_branch?: string;
  merged_at?: string | null;
  head_sha?: string;
  checks_head_sha?: string;
  checks_state?: string;
  checks_total?: number;
  checks_successful?: number;
  checks_pending?: number;
  checks_failed?: number;
  /** Older executions of one workflow check on this exact SHA that the collector
   * left out of the counts because a later execution of the same check superseded
   * them. Informational: the gate reads the four counts above, which already hold
   * only the current executions. */
  checks_superseded?: number;
  merge_commit_sha?: string;
  main_head_sha?: string;
  /** Same head as main_head_sha, named for the resolved default branch. */
  default_head_sha?: string;
  merge_commit_in_main?: boolean;
  /** `direct_main`: no PR; the SHA itself was pushed straight to the default branch. */
  merge_path?: 'direct_main';
  /** Informational only: GitHub's `protected` flag for the default branch. A
   * protected branch can still admit direct pushes (admins, bypass actors), and
   * an exact SHA already in origin/<default> proves the push was permitted. */
  main_protected?: boolean;
  observation_error?: string;
  checked_at: string;
};

export type MergeGateResult = { required: boolean; ok: boolean; evidence?: MergeEvidence; problems: string[] };

const SHA = /^(?:[0-9a-f]{40}|[0-9a-f]{64})$/i;
const GITHUB_PR = /^https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+\/pull\/[1-9][0-9]*(?:\?.*)?$/;
const BRANCH_RE = /^[A-Za-z0-9._/-]{1,200}$/;

/** Resolved default branch carried by the evidence, or '' when the collector
 * did not (or could not) resolve one. Callers fall back to the legacy
 * main/master rule so old evidence without the field keeps validating. */
export function evidenceDefaultBranch(e: Record<string, unknown>): string {
  return typeof e.default_branch === 'string' && BRANCH_RE.test(e.default_branch) ? e.default_branch : '';
}

/** API ingestion accepts failed observations too, so they can be shown and
 * escalated. This only protects the journal from unbounded or malformed data. */
export function mergeEvidenceShapeError(value: unknown): string | undefined {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return 'merge evidence must be a JSON object';
  const e = value as Record<string, unknown>;
  if (e.kind !== 'merge_gate') return 'evidence kind must be merge_gate';
  if (JSON.stringify(e).length > 12_000) return 'merge evidence is too large';
  if (typeof e.repository !== 'string' || e.repository.length > 200) return 'repository must be bounded text';
  if (e.pr_url !== undefined && (typeof e.pr_url !== 'string' || e.pr_url.length > 500)) return 'pr_url must be bounded text';
  for (const field of ['base_ref','default_branch','merged_at','head_sha','checks_head_sha','checks_state','merge_commit_sha','main_head_sha','default_head_sha','observation_error','commit_message'] as const)
    if (e[field] !== undefined && e[field] !== null && (typeof e[field] !== 'string' || e[field].length > 1000)) return `${field} must be bounded text`;
  for (const field of ['checks_total','checks_successful','checks_pending','checks_failed','checks_superseded'] as const)
    if (e[field] !== undefined && (!Number.isSafeInteger(e[field]) || Number(e[field]) < 0)) return `${field} must be a non-negative integer`;
  if (e.merge_commit_in_main !== undefined && typeof e.merge_commit_in_main !== 'boolean') return 'merge_commit_in_main must be boolean';
  if (e.merge_path !== undefined && e.merge_path !== 'direct_main') return 'merge_path must be direct_main';
  if (e.main_protected !== undefined && typeof e.main_protected !== 'boolean') return 'main_protected must be boolean';
  if (typeof e.checked_at !== 'string' || e.checked_at.length > 80 || !Number.isFinite(Date.parse(e.checked_at))) return 'checked_at is required';
  return undefined;
}

export function codeTask(source: unknown): boolean {
  if (!source || typeof source !== 'object' || Array.isArray(source)) return true;
  return (source as Record<string, unknown>).code_task !== false;
}

/** True when the brief says the work is report-only: no code, no PR. Used only
 * when the requester did not state code_task; an explicit value always wins.
 * Any sign of code delivery (PR, merge, deploy, implement, fix) keeps the gate.
 * Canary and diagnostic probes are report-only by nature: they must never get
 * stuck at the merge gate as code tasks. A probe names the deployment it
 * watches ("deployment canary", "deploy canary", "deployment diagnostic"),
 * so that deploy word belongs to the probe and is stripped before the
 * delivery check; a delivery strategy ("canary deployment") still counts as
 * code work. Ordinary commit references in an explicitly no-code brief ("main
 * commit", "merge-check", "landed-commit", "trailer-cited") name existing
 * observations for discovery and never order delivery, so they are stripped
 * before the delivery check; a delivery order ("commit the fix", "open a PR")
 * still counts. */
export function readOnlyBrief(title: string, text: string, criteria: string[]): boolean {
  const all = [title, text, ...criteria].join('\n').toLowerCase();
  const delivery = all
    // Keep prohibitions such as "do not edit files, commit, push or start
    // sessions" from turning a read-only probe into a delivery task. Match
    // only bare git actions in the list, so "commit the fix" still counts.
    .replace(/\b(?:do not|don'?t|never)\s+(?:edit(?:\/delete)?|modify|change|touch)\s+(?:the\s+)?(?:repo(?:sitory)?|files?)(?:\s*(?:,|\band\b|\bor\b)\s*(?:commit|push|merge|deploy)(?=\s*(?:,|\.|;|$|\band\b|\bor\b)))+/gm, ' ')
    .replace(/\b(?:the\s+)?merge gate(?:\s*\([^()\n]*\))?\s+does not apply\b/g, ' ')
    .replace(/\bdeploy(?:ment)?\s+(?=canar(?:y|ies)\b|diagnostics?\b)/g, ' ')
    .replace(/\b(?:no|without) (?:any )?(?:code|prs?|pull requests?|merges?|deploy(?:ments?)?|implementation|commits?)\b(?: changes?)?/g, ' ')
    .replace(/\b(?:do(?:es)? not|don'?t|didn'?t|never|not|avoid|without)\s+(?:be\s+|been\s+|being\s+)?(?:open(?:ing)?\s+(?:a\s+|any\s+)?)?(?:implement(?:ed|ing)?|refactor(?:ed|ing)?|fix(?:ed|ing)?|merge(?:d|s)?|merging|deploy(?:ed|ing)?|commit(?:ted|ting|s)?|prs?|pull requests?)\b/g, ' ')
    // Hub observation language: naming an existing commit for discovery
    // (bare merge-check, landed-commit sweep, trailer-cited main commit)
    // is not an order to deliver code.
    .replace(/\bmerge-check\b/g, ' ')
    .replace(/\blanded-commits?\b/g, ' ')
    .replace(/\bmain commits?\b/g, ' ')
    .replace(/\btrailer[-\s]?cited\b/g, ' ');
  if (/\b(pull requests?|prs?|merge[ds]?|deploy(?:ed|ment)?|implement|refactor|bug ?fix|commits?)\b/.test(delivery)) return false;
  if (/\b(read[- ]only|research[- ]only|report[- ]only|draft[- ]only|non[- ]code|ops[- ]only|operational[- ]only|status report|no (?:code|repo(?:sitory)? changes?)|without (?:changing|touching) (?:any )?code|without code changes?|no pr|do(?:es)? not implement|don'?t implement|not implementing|canary|diagnostics?|throwaway|triage|health[- ]check|smoke[- ]test|audit)\b/.test(all)) return true;
  // Operational host/service/daemon actions with no code-delivery, fix, or source-file cues
  // (e.g. "Repair Agent Browser Daemon and Orin bridge on DESKTOP-FP4OP26") default to non-code.
  // Conditional briefs ("verify publisher recovery or fix retry path") keep code_task=true
  // because they contain "fix" and may produce code changes.
  if (/\bfix(?:es|ed|ing)?\b/.test(delivery)) return false;
  if (/\b[a-z0-9_./-]+\.(?:ts|tsx|js|jsx|mjs|cjs|py|go|rs|sh|ps1|yaml|yml|json|toml|sql|css|html)\b/.test(delivery)) return false;
  return /\b(?:repair|restart|recover|restore|reconnect|reclaim|rotate|re-?pair|verify|check)\b[^.\n]{0,80}\b(?:daemon|bridge|systemd|service|unit|host|machine|tunnel|tailscale|docker|container|disk|quota|credentials?|token|publisher)\b/.test(delivery);
}


const DIRECT_MAIN = /\b(?:direct(?:ly)?[- ](?:to[- ])?(?:push(?:es|ed|ing)?[- ](?:to[- ])?)?(?:the )?(?:main|master)|(?:push(?:es|ed|ing)?|commit(?:s|ted|ting)?)[^.\n]{0,40}\b(?:straight|directly)[- ](?:to[- ])?(?:main|master)|straight[- ]to[- ](?:main|master)|push(?:es|ed|ing)? (?:directly )?(?:to|onto) (?:the )?(?:main|master)|direct (?:push|commit)s? (?:to|onto) (?:the )?(?:main|master))/i;

/** Explicit pull-request order: the requester's own brief (title, text,
 * acceptance criteria; never worker-written records) says the work must go
 * through a PR. Anything else defaults to direct-to-main (fast-forward push,
 * no PR). A prohibition of direct pushes also counts as a PR order. */
const PR_ORDERED = /\b(?:merge|land|submit|open|create|put\s*up|send)[^.\n]{0,50}\b(?:through|via|as|with|in)\b[^.\n]{0,20}\b(?:a |the )?(?:pull requests?|\bprs?\b)|\bmerge\s+by\s+(?:a\s+|the\s+)?(?:pull requests?|prs?)\b|\b(?:pull requests?|\bprs?\b)[^.\n,;]{0,20}\b(?:flow|process|route|required|reviews?)\b|\bgh\s+pr\s+(?:merge|create|open)\b|\bmerge\s+through\s+a\s+pr\b/i;
const DIRECT_FORBIDDEN = /\b(?:do not|don't|doesn't|never)\b[^.\n,;]{0,20}\bpush\b[^.\n]{0,30}\b(?:directly\s+)?to\b[^.\n]{0,20}\bmain\b|\bno\s+(?:direct\s+)?push(?:es)?\s+(?:directly\s+)?to\s+main\b|\bdirect pushes to main are forbidden\b/i;
/** "Open a PR for the fix": the requester orders the work through a pull
 * request without naming a flow. A negated order ("do not open a PR, push
 * straight to main") is not a PR order. */
const PR_CREATE_ORDERED = /\b(?:open|create|submit|put\s*up|send|raise|file|propose)\b[^.\n]{0,50}\b(?:a|the|this|that|your|another|new)\b[^.\n]{0,10}\b(?:pull requests?|prs?)\b/i;
const PR_CREATE_NEGATED = /\b(?:do not|don't|doesn't|never|no\b|not|avoid|without|instead of|rather than|skip(?:ping|ped)?)\b[^.\n]*$/i;

/** True when the requester's own brief explicitly orders the work through a
 * pull request (or forbids direct pushes to main). Silent briefs do NOT order
 * a PR: direct-to-main is the default. */
export function prOnlyOrdered(title: string, text: string, criteria: string[]): boolean {
  const all = [title, text, ...criteria].join('\n').replace(/`/g, '');
  if (DIRECT_FORBIDDEN.test(all)) return true;
  for (const pattern of [PR_ORDERED, PR_CREATE_ORDERED]) {
    const re = new RegExp(pattern.source, 'gi');
    for (let m = re.exec(all); m; m = re.exec(all)) {
      const before = all.slice(Math.max(0, m.index - 40), m.index).split(/[.\n;,]/).pop() ?? '';
      if (!PR_CREATE_NEGATED.test(before)) return true;
    }
  }
  return false;
}

/** Default direct-to-main permission: allowed unless the intake explicitly
 * requests a PR. An explicit direct-push order always wins (checked first by
 * callers via `directMainAllowed(...) || !prOnlyOrdered(...)`). */
export function directMainDefaultAllowed(title: string, text: string, criteria: string[]): boolean {
  return !prOnlyOrdered(title, text, criteria);
}

/** Every Hub intake ID mentioned in free text: bare UUIDs plus the commit
 * trailers workers are required to use (`Hub-Task: <intake-id>`,
 * `Closes hub:<intake-id>`), case-insensitive, deduplicated lowercase. */
const UUID_RE = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/gi;
export function intakeIdsFromText(text: string): string[] {
  const found: string[] = [];
  for (const m of String(text ?? '').matchAll(UUID_RE)) {
    const id = m[0].toLowerCase();
    if (!found.includes(id)) found.push(id);
  }
  return found;
}

/** True when a commit message cites this intake: a bare intake UUID or a
 * `Hub-Task:` / `Closes hub:` trailer naming it (commit-based reconciliation). */
export function commitCitesIntake(commitMessage: unknown, intakeId: string): boolean {
  if (typeof commitMessage !== 'string' || !commitMessage) return false;
  return intakeIdsFromText(commitMessage).includes(String(intakeId).toLowerCase());
}

/** True when the requester's own brief (title, text, acceptance criteria; never
 * worker-written records) explicitly orders direct pushes to main. Silent
 * briefs do not order anything: see `directMainDefaultAllowed`. */
export function directMainAllowed(title: string, text: string, criteria: string[]): boolean {
  const all = [title, text, ...criteria].join('\n').replace(/`/g, '');
  const re = new RegExp(DIRECT_MAIN.source, 'gi');
  for (let m = re.exec(all); m; m = re.exec(all)) {
    // A prohibition ("Do not push directly to main", "direct pushes to main are forbidden") is not an order.
    const before = all.slice(Math.max(0, m.index - 40), m.index).split(/[.\n;]/).pop() ?? '';
    const after = all.slice(m.index + m[0].length, m.index + m[0].length + 40).split(/[.\n;]/)[0];
    if (NEGATED_BEFORE.test(before) || NEGATED_AFTER.test(after)) continue;
    return true;
  }
  return false;
}
const NEGATED_BEFORE = /\b(?:not|never|no|don'?t|doesn'?t|without|avoid|forbid|prohibit|disallow|instead of|rather than|except)\b[^.\n]*$/i;
const NEGATED_AFTER = /^\W*(?:\w+ ){0,3}(?:is |are |was |must be |will be )?(?:not (?:allowed|permitted)|forbidden|prohibited|disallowed|banned|denied)\b/i;

export const isDirectMain = (e: Record<string, unknown>): boolean => e.merge_path === 'direct_main';

/** Repositories with a strict no-branch / direct-to-main policy by default
 * (t4496u: alexeygrigorev/bots-management). Any repository can also enable or
 * override this in Hub repo metadata (`metadata.no_branches`,
 * `metadata.direct_to_main`, or `metadata.branch_policy`). */
export const DEFAULT_NO_BRANCH_REPOS: ReadonlySet<string> = new Set([
  'alexeygrigorev/bots-management',
]);

export function isNoBranchRepo(project?: string | null, metadata?: Record<string, unknown> | null): boolean {
  if (metadata && typeof metadata === 'object' && !Array.isArray(metadata)) {
    if (metadata.no_branches === false || metadata.direct_to_main === false || metadata.branch_policy === 'branches') {
      return false;
    }
    if (
      metadata.no_branches === true
      || metadata.direct_to_main === true
      || metadata.branch_policy === 'no_branches'
      || metadata.branch_policy === 'direct_to_main'
    ) {
      return true;
    }
  }
  const slug = typeof project === 'string' ? project.trim().toLowerCase() : '';
  return slug.length > 0 && (DEFAULT_NO_BRANCH_REPOS.has(slug) || slug === 'bots-management');
}

/** `none`: the exact SHA has no check run or status at all (the repository
 * runs no CI). Nothing is red or pending, so nothing blocks. */
const noCi = (e: Record<string, unknown>): boolean => e.checks_state === 'none' && e.checks_total === 0
  && e.checks_successful === 0 && e.checks_pending === 0 && e.checks_failed === 0;

/** Direct-to-main observation: the exact SHA is an ancestor of the default branch
 * with green checks on that same SHA. Direct pushes are allowed by default
 * (standing no-PR policy, Dec 2026): an exact SHA in origin/<default> with
 * green checks on that SHA is sufficient, no magic brief phrase required.
 * There is no PR, so none is invented. GitHub's branch `protected` flag is not a
 * condition (t4013u): protection rules may still let our identity push, and a
 * SHA that already reached origin/<default> without a PR proves the push was
 * permitted. A repository without CI (`none`) passes only when the branch is
 * reported unprotected, so no required check can be missing. Unknown
 * observations, red/pending checks and a SHA outside the default branch still
 * fail closed. */
function directMainProblems(e: Record<string, unknown>, allowed: boolean): string[] {
  const problems: string[] = [];
  const def = evidenceDefaultBranch(e);
  if (!allowed) problems.push('direct-to-main evidence is not allowed: the intake explicitly orders work through a pull request; merge through a PR');
  if (def ? e.base_ref !== def : (e.base_ref !== 'main' && e.base_ref !== 'master'))
    problems.push(def ? `the direct commit base is not ${def}` : 'the direct commit base is not main or master');
  for (const name of ['head_sha', 'checks_head_sha', 'merge_commit_sha', 'main_head_sha'] as const)
    if (typeof e[name] !== 'string' || !SHA.test(e[name] as string)) problems.push(`${name} must be a full commit SHA`);
  const sha = String(e.head_sha).toLowerCase();
  if (String(e.checks_head_sha).toLowerCase() !== sha) problems.push('checks are not for the exact pushed SHA');
  if (String(e.merge_commit_sha).toLowerCase() !== sha) problems.push('the verified commit is not the pushed SHA');
  if (!(noCi(e) && e.main_protected === false) && (e.checks_state !== 'success' || !Number.isSafeInteger(e.checks_total)
    || Number(e.checks_total) < 1 || e.checks_successful !== e.checks_total || e.checks_pending !== 0 || e.checks_failed !== 0))
    problems.push('all checks must be green for the exact pushed SHA');
  if (e.merge_commit_in_main !== true) problems.push(`the pushed SHA is not present in origin/${def || 'main'}`);
  return problems;
}

export function mergeEvidenceError(value: unknown): string | undefined {
  const shape = mergeEvidenceShapeError(value);
  if (shape) return shape;
  const e = value as Record<string, unknown>;
  if (typeof e.repository !== 'string' || !/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(e.repository)) return 'repository must be owner/name';
  if (isDirectMain(e)) return directMainProblems(e, true)[0];
  if (typeof e.pr_url !== 'string' || !GITHUB_PR.test(e.pr_url)) return 'pr_url must identify a GitHub pull request';
  const def = evidenceDefaultBranch(e);
  if (e.default_branch !== undefined && !def) return 'default_branch must be a branch name';
  if (def ? e.base_ref !== def : (e.base_ref !== 'main' && e.base_ref !== 'master'))
    return def ? `pull request base_ref must be ${def}` : 'pull request base_ref must be main or master';
  if (typeof e.merged_at !== 'string' || !e.merged_at.trim() || !Number.isFinite(Date.parse(e.merged_at))) return 'pull request must be merged';
  for (const name of ['head_sha', 'checks_head_sha', 'merge_commit_sha', 'main_head_sha'] as const)
    if (typeof e[name] !== 'string' || !SHA.test(e[name] as string)) return `${name} must be a full commit SHA`;
  if (e.default_head_sha !== undefined && (typeof e.default_head_sha !== 'string' || !SHA.test(e.default_head_sha)))
    return 'default_head_sha must be a full commit SHA';
  if (String(e.checks_head_sha).toLowerCase() !== String(e.head_sha).toLowerCase()) return 'checks must belong to the exact pull request head';
  for (const name of ['checks_total', 'checks_successful', 'checks_pending', 'checks_failed'] as const)
    if (!Number.isSafeInteger(e[name]) || Number(e[name]) < 0) return `${name} must be a non-negative integer`;
  const noChecks = noCi(e);
  if (!noChecks && e.checks_state !== 'success') return 'checks_state must be success';
  if (!noChecks && (Number(e.checks_total) < 1 || e.checks_successful !== e.checks_total || e.checks_pending !== 0 || e.checks_failed !== 0))
    return 'all checks must be green for the exact head SHA';
  if (e.merge_commit_in_main !== true) return `merge commit must be present in origin/${def || 'main'}`;
  if (typeof e.checked_at !== 'string' || !e.checked_at.trim() || !Number.isFinite(Date.parse(e.checked_at))) return 'checked_at is required';
  return undefined;
}

export function mergeGate(required: boolean, value: unknown, expectedRepository?: string, directAllowed = true): MergeGateResult {
  if (!required) return {required:false,ok:true,problems:[]};
  const shape = mergeEvidenceShapeError(value);
  if (shape) return {required:true,ok:false,problems:[shape]};
  const e = value as Record<string, unknown>, problems: string[] = [];
  if (typeof e.observation_error === 'string' && e.observation_error.trim()) problems.push(e.observation_error.trim());
  if (typeof e.repository !== 'string' || !/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(e.repository)) problems.push('repository identity is unknown');
  else if (expectedRepository && e.repository.toLowerCase() !== expectedRepository.toLowerCase())
    problems.push(`merge evidence is for ${e.repository}, expected ${expectedRepository}`);
  if (isDirectMain(e)) {
    problems.push(...directMainProblems(e, directAllowed));
    return problems.length ? {required:true,ok:false,evidence:value as MergeEvidence,problems} : {required:true,ok:true,evidence:value as MergeEvidence,problems:[]};
  }
  if (typeof e.pr_url !== 'string' || !GITHUB_PR.test(e.pr_url)) problems.push('a GitHub pull request is not identified');
  else if (typeof e.repository === 'string' && !e.pr_url.toLowerCase().startsWith(`https://github.com/${e.repository.toLowerCase()}/pull/`))
    problems.push(`the pull request ${e.pr_url} is not in ${e.repository}`);
  const def = evidenceDefaultBranch(e);
  if (e.default_branch !== undefined && !def) problems.push('the repository default branch is unknown');
  if (def ? e.base_ref !== def : (e.base_ref !== 'main' && e.base_ref !== 'master'))
    problems.push(def ? `the pull request base is not ${def}` : 'the pull request base is not main or master');
  if (typeof e.merged_at !== 'string' || !e.merged_at.trim() || !Number.isFinite(Date.parse(e.merged_at))) problems.push('the pull request is not merged');
  if (typeof e.head_sha !== 'string' || !SHA.test(e.head_sha)) problems.push('the pull request head SHA is missing or invalid');
  if (typeof e.checks_head_sha !== 'string' || String(e.checks_head_sha).toLowerCase() !== String(e.head_sha).toLowerCase()) problems.push('checks are not for the exact pull request head');
  const noChecks = noCi(e);
  if (!noChecks) {
    if (e.checks_state !== 'success') problems.push('checks are not green for the exact head SHA');
    if (!Number.isSafeInteger(e.checks_total) || Number(e.checks_total) < 1
      || e.checks_successful !== e.checks_total || e.checks_pending !== 0 || e.checks_failed !== 0)
      problems.push('all checks must be green for the exact head SHA');
  }
  if (typeof e.merge_commit_sha !== 'string' || !SHA.test(e.merge_commit_sha)) problems.push('the merge commit SHA is missing or invalid');
  if (typeof e.main_head_sha !== 'string' || !SHA.test(e.main_head_sha)) problems.push(`origin/${def || 'main'} head SHA is missing or invalid`);
  if (e.merge_commit_in_main !== true) problems.push(`the merge commit is not present in origin/${def || 'main'}`);
  if (!problems.length) return {required:true,ok:true,evidence:value as MergeEvidence,problems:[]};
  return {required:true,ok:false,evidence:value as MergeEvidence,problems};
}

/** The gate over every merge observation recorded on an intake, newest first.
 * Work may land in several repositories (a content repo plus a site repo, say),
 * none of which need be the intake's project: the newest observation of each
 * repository must pass, and every repository's problems are reported. An
 * observation that identified no pull request is superseded only by a newer
 * observation that did, so a first `merge-check` against the wrong default
 * repository never blocks the intake forever, while a newer "no PR" still
 * blocks an older pass. A "no PR" observation never supersedes direct
 * exact-SHA evidence (direct-to-main is allowed by default, no PR needed).
 * A PR outside the intake's project must also be cited
 * in the intake (its text, a note or a DONE record), tying it to this work. */
export function mergeGateAll(required: boolean, newestFirst: unknown[], expectedRepository?: string,
  cited: (prUrl: string) => boolean = () => true, directAllowed = true): MergeGateResult {
  if (!required) return {required:false,ok:true,problems:[]};
  const records = newestFirst.filter(v => !mergeEvidenceShapeError(v)) as Record<string, unknown>[];
  if (!records.length) return mergeGate(true, newestFirst[0], expectedRepository);
  const latest = new Map<string, Record<string, unknown>>();
  const directRepos = new Set(directAllowed ? records.filter(isDirectMain).map(e => String(e.repository).toLowerCase()) : []);
  let newerIdentified = false;
  for (const e of records) {
    const identified = isDirectMain(e) || (typeof e.pr_url === 'string' && GITHUB_PR.test(e.pr_url));
    if (!identified && (newerIdentified || directRepos.has(String(e.repository).toLowerCase()))) continue;
    newerIdentified ||= identified;
    const repo = String(e.repository).toLowerCase();
    if (!latest.has(repo)) latest.set(repo, e);
  }
  // The verifier can try a cited SHA against the intake project before
  // --repo identifies the actual repository. Retire only that failed lookup,
  // never a known commit, an unrelated SHA, or a more recent failure.
  const project = expectedRepository?.toLowerCase();
  const lookup = project && latest.get(project);
  if (lookup && directAllowed && isDirectMain(lookup) && typeof lookup.head_sha === 'string'
      && SHA.test(lookup.head_sha) && lookup.merge_commit_sha === '' && lookup.checks_head_sha === ''
      && lookup.checks_state === 'unknown' && lookup.checks_total === 0 && lookup.merge_commit_in_main === false
      && lookup.observation_error === `commit ${lookup.head_sha} of ${lookup.repository} could not be read`) {
    const sha = lookup.head_sha.toLowerCase();
    const knownHere = records.some(e => String(e.repository).toLowerCase() === project
      && String(e.merge_commit_sha).toLowerCase() === sha);
    if (!knownHere) for (const [repo, evidence] of latest) {
      if (repo === project) break; // newest first
      if (isDirectMain(evidence) && String(evidence.head_sha).toLowerCase() === sha
          && mergeGate(true, evidence).ok && cited(String(evidence.head_sha))) {
        latest.delete(project);
        break;
      }
    }
  }
  const results = [...latest.values()].map(e => {
    const r = mergeGate(true, e, undefined, directAllowed);
    const foreign = expectedRepository && String(e.repository).toLowerCase() !== expectedRepository.toLowerCase();
    if (foreign && isDirectMain(e) && !cited(String(e.head_sha)))
      return {...r, ok:false, problems:[...r.problems, `the commit ${e.head_sha} is outside ${expectedRepository} and not cited in the intake; cite it in a note or the DONE record`]};
    if (foreign && typeof e.pr_url === 'string' && GITHUB_PR.test(e.pr_url) && !cited(e.pr_url.split('?')[0]))
      return {...r, ok:false, problems:[...r.problems, `the pull request ${e.pr_url.split('?')[0]} is outside ${expectedRepository} and not cited in the intake; cite it in a note or the DONE record`]};
    return r;
  });
  const several = results.length > 1, problems: string[] = [];
  for (const r of results) for (const p of r.problems) problems.push(several ? `${r.evidence?.repository}: ${p}` : p);
  const evidence = results.find(r => !r.ok)?.evidence ?? results[0].evidence;
  return {required:true,ok:!problems.length,...(evidence?{evidence}:{}),problems};
}

export function mergeGaps(result: MergeGateResult): string[] {
  return result.problems.map(problem => `Merge gate: ${problem}. Run hub intake merge-check after pushing and green CI.`);
}
