/** Hub2 PR steward (intake 998228e4): sessions record the pull requests they
 * open, a Hub cron steward shepherds each recorded PR to merged, and no
 * completion claim is accepted while a recorded PR is still unmerged.
 *
 * This module holds the pure policy (record shape, dedupe, refusal text,
 * merge/update/fix decisions) plus an injectable runner. Production GitHub
 * access and session starts are injected by ProjectDO, so the whole steward
 * is testable with a fake client. */

import type { GitHubClient } from './landed-close';
import { tallyChecks } from './landed-close';

export const PR_OPENED_KIND = 'pr_opened';
/** Hub-written bound marker: at most one fix session is ever started per PR. */
export const PR_FIX_STARTED_KIND = 'pr_fix_session_started';
/** Per-PR steward re-check throttle (best effort; the fix-once bound is event-based). */
export const PR_STEWARD_MARK_INTERVAL_MS = 30 * 60_000;
/** GitHub write actions per alarm turn: merges, branch updates and fix starts. */
export const PR_STEWARD_MAX_PRS_PER_ALARM = 5;

const REPO_RE = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/;
const GITHUB_PR = /^https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+\/pull\/[1-9][0-9]*(?:[/?#].*)?$/;

export interface RecordedPr {
  repo: string;
  number: number;
  pr_url: string;
  session_id?: string;
  /** Newest intake event seq that recorded this PR. */
  seq: number;
}

/** Canonical PR URL for one recorded PR. */
export function prUrl(repo: string, number: number): string {
  return `https://github.com/${repo}/pull/${number}`;
}

/** Fail-closed shape check for a session-recorded `pr_opened` event. */
export function prOpenedShapeError(value: unknown): string | undefined {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return 'pr_opened must be a JSON object';
  const e = value as Record<string, unknown>;
  if (e.kind !== PR_OPENED_KIND) return 'evidence kind must be pr_opened';
  if (JSON.stringify(e).length > 4000) return 'pr_opened is too large';
  if (typeof e.repo !== 'string' || e.repo.length > 200 || !REPO_RE.test(e.repo)) return 'repo must be owner/name';
  if (!Number.isSafeInteger(e.number) || Number(e.number) < 1 || Number(e.number) > 2_000_000_000)
    return 'number must be a positive pull request number';
  if (e.session_id !== undefined && (typeof e.session_id !== 'string' || !e.session_id.trim() || e.session_id.length > 128))
    return 'session_id must be bounded text';
  if (e.pr_url !== undefined) {
    if (typeof e.pr_url !== 'string' || e.pr_url.length > 500 || !GITHUB_PR.test(e.pr_url)) return 'pr_url must identify a GitHub pull request';
    const want = prUrl(String(e.repo).toLowerCase(), Number(e.number)).toLowerCase();
    if (!e.pr_url.toLowerCase().startsWith(want)) return 'pr_url must identify number in repo';
  }
  return undefined;
}

/** Newest record wins per repo#number; sorted for deterministic prompts. */
export function recordedPrs(evidences: unknown[]): RecordedPr[] {
  const latest = new Map<string, RecordedPr>();
  for (const [index, value] of evidences.entries()) {
    if (!value || typeof value !== 'object' || Array.isArray(value)) continue;
    const e = value as Record<string, unknown>;
    if (e.kind !== PR_OPENED_KIND || prOpenedShapeError(e) !== undefined) continue;
    const repo = String(e.repo), number = Number(e.number);
    latest.set(repo.toLowerCase() + '#' + number, {
      repo, number,
      pr_url: typeof e.pr_url === 'string' ? e.pr_url.split(/[?#]/)[0] : prUrl(repo, number),
      ...(typeof e.session_id === 'string' && e.session_id.trim() ? { session_id: e.session_id.trim() } : {}),
      seq: index,
    });
  }
  return [...latest.values()].sort((a, b) => a.repo.localeCompare(b.repo) || a.number - b.number);
}

/** Lowercase `repo#number` keys of merged merge_gate observations. */
export function mergedPrKeys(mergeRecords: unknown[]): Set<string> {
  const keys = new Set<string>();
  for (const value of mergeRecords) {
    if (!value || typeof value !== 'object' || Array.isArray(value)) continue;
    const e = value as Record<string, unknown>;
    if (e.kind !== 'merge_gate' || typeof e.merged_at !== 'string' || !e.merged_at.trim()) continue;
    if (typeof e.pr_url === 'string') {
      const m = /^https:\/\/github\.com\/([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+)\/pull\/([1-9][0-9]*)/i.exec(e.pr_url);
      if (m) keys.add(m[1].toLowerCase() + '#' + Number(m[2]));
    }
  }
  return keys;
}

/** Recorded PRs with no merged merge_gate observation. */
export function unmergedPrs(recorded: RecordedPr[], mergeRecords: unknown[]): RecordedPr[] {
  const merged = mergedPrKeys(mergeRecords);
  return recorded.filter(pr => !merged.has(pr.repo.toLowerCase() + '#' + pr.number));
}

/** Clear refusal for a completion claim while recorded PRs are still open. */
export function prClaimRefusal(unmerged: RecordedPr[]): string {
  const list = unmerged.map(pr => `${pr.pr_url} (${pr.repo}#${pr.number})`).join(', ');
  return `recorded PRs are not merged: ${list}. Merge every recorded PR `
    + `(the Hub PR steward merges green ones itself), record the merge with `
    + `\`hub intake merge-check <intake> --pr <url>\`, then claim completion again.`;
}

/** One line for continuation prompts so sessions update the recorded PR
 * instead of opening a duplicate. Empty when nothing is recorded. */
export function recordedPrListText(prs: RecordedPr[]): string {
  return prs.map(pr => `${pr.pr_url} (${pr.repo}#${pr.number})`).join(', ');
}

/** Whether a fix session was already started for this PR (bounded to one). */
export function prFixStarted(evidences: unknown[], repo: string, number: number): boolean {
  const key = repo.toLowerCase() + '#' + number;
  return evidences.some(value => {
    if (!value || typeof value !== 'object' || Array.isArray(value)) return false;
    const e = value as Record<string, unknown>;
    return e.kind === PR_FIX_STARTED_KIND
      && typeof e.repo === 'string' && typeof e.number === 'number'
      && e.repo.toLowerCase() + '#' + e.number === key;
  });
}

export interface PrHeadState {
  state: 'open' | 'closed' | 'unknown';
  merged: boolean;
  merged_at?: string | null;
  head_sha?: string;
  base_ref?: string;
  /** null while GitHub computes mergeability. */
  mergeable?: boolean | null;
  /** clean, dirty, unstable, behind, blocked, draft, has_hooks, unknown. */
  mergeable_state?: string;
  checks_state?: 'success' | 'pending' | 'failure' | 'none' | 'unknown';
  behind_by?: number;
  merge_commit_sha?: string;
  error?: string;
  rateLimited?: boolean;
}

/** Minimal GitHub surface the steward needs; faked in tests. */
export interface PrStewardGitHub {
  getPull(repo: string, number: number): Promise<PrHeadState>;
  mergePull(repo: string, number: number): Promise<{ merged: boolean; merge_commit_sha?: string; error?: string; rateLimited?: boolean }>;
  updateBranch(repo: string, number: number): Promise<{ updated: boolean; error?: string; rateLimited?: boolean }>;
}

export type PrFetch = (url: string, init?: { method?: string; headers?: Record<string, string>; body?: string })
  => Promise<{ ok: boolean; status: number; json(): Promise<unknown> }>;

const SHA_RE = /^[0-9a-f]{40}$/i;

function prHeaders(token: string): Record<string, string> {
  return {
    'Accept': 'application/vnd.github+json',
    'User-Agent': 'agent-hub-hub2-pr-steward',
    'X-GitHub-Api-Version': '2022-11-28',
    'Authorization': `Bearer ${token}`,
  };
}

const errorMessage = (body: unknown, fallback: string): string => {
  if (body && typeof body === 'object' && !Array.isArray(body)) {
    const message = (body as Record<string, unknown>).message;
    if (typeof message === 'string' && message.trim()) return message.trim().slice(0, 300);
  }
  return fallback;
};

/** Production steward client: raw pull/merge/branch calls plus the shared
 * check-run tally for head checks. Never throws on HTTP errors (they become
 * `error` fields); only a dead network throws, and the runner catches it. */
export function livePrStewardGitHub(fetchJson: PrFetch, token: string, gh: GitHubClient): PrStewardGitHub {
  const headers = prHeaders(token);
  return {
    async getPull(repo, number) {
      const unknownState: PrHeadState = { state: 'unknown', merged: false };
      let body: unknown;
      try {
        const res = await fetchJson(`https://api.github.com/repos/${repo}/pulls/${number}`, { headers });
        if (res.status === 403 || res.status === 429)
          return { ...unknownState, rateLimited: true, error: 'github rate limit' };
        if (!res.ok) return { ...unknownState, error: `pull request could not be read (http ${res.status})` };
        try { body = await res.json(); } catch { return { ...unknownState, error: 'pull request could not be parsed' }; }
      } catch { throw new Error('pull_read_failed'); }
      if (!body || typeof body !== 'object' || Array.isArray(body)) return { ...unknownState, error: 'pull request could not be parsed' };
      const b = body as Record<string, unknown>;
      const state = b.state === 'open' ? 'open' : b.state === 'closed' ? 'closed' : 'unknown';
      const head = (b.head ?? {}) as Record<string, unknown>;
      const base = (b.base ?? {}) as Record<string, unknown>;
      const headSha = typeof head.sha === 'string' && SHA_RE.test(head.sha) ? head.sha.toLowerCase() : undefined;
      const mergeSha = typeof b.merge_commit_sha === 'string' && SHA_RE.test(b.merge_commit_sha) ? b.merge_commit_sha.toLowerCase() : undefined;
      const pull: PrHeadState = {
        state, merged: b.merged === true,
        ...(typeof b.merged_at === 'string' && b.merged_at ? { merged_at: b.merged_at } : {}),
        ...(headSha ? { head_sha: headSha } : {}),
        ...(typeof base.ref === 'string' && base.ref ? { base_ref: base.ref } : {}),
        mergeable: typeof b.mergeable === 'boolean' ? b.mergeable : null,
        ...(typeof b.mergeable_state === 'string' && b.mergeable_state ? { mergeable_state: b.mergeable_state } : {}),
        ...(mergeSha ? { merge_commit_sha: mergeSha } : {}),
      };
      if (pull.state === 'open' && headSha) {
        try {
          const runs = await gh.checkRuns(repo, headSha);
          if (runs.rateLimited) return { ...pull, checks_state: 'unknown' as const, rateLimited: true, error: 'github rate limit' };
          if (runs.error) return { ...pull, checks_state: 'unknown' as const };
          const wf = await gh.workflowRuns(repo, headSha);
          if (wf.rateLimited) return { ...pull, checks_state: 'unknown' as const, rateLimited: true, error: 'github rate limit' };
          const tally = tallyChecks(headSha, runs.runs ?? [], runs.statuses ?? [], runs.combinedState, wf.runs ?? []);
          pull.checks_state = tally.checks_total === 0 ? 'none' : tally.checks_state;
        } catch { pull.checks_state = 'unknown'; }
      } else if (pull.state !== 'open') {
        pull.checks_state = 'none';
      }
      return pull;
    },
    async mergePull(repo, number) {
      try {
        const res = await fetchJson(`https://api.github.com/repos/${repo}/pulls/${number}/merge`,
          { method: 'PUT', headers: { ...headers, 'Content-Type': 'application/json' }, body: '{}' });
        if (res.status === 403 || res.status === 429) {
          let body: unknown; try { body = await res.json(); } catch { body = undefined; }
          return { merged: false, rateLimited: true, error: errorMessage(body, 'github rate limit') };
        }
        let body: unknown; try { body = await res.json(); } catch { body = undefined; }
        const rec = (body ?? {}) as Record<string, unknown>;
        if (res.ok && rec.merged === true) {
          const sha = typeof rec.sha === 'string' && SHA_RE.test(rec.sha) ? rec.sha.toLowerCase() : undefined;
          return { merged: true, ...(sha ? { merge_commit_sha: sha } : {}) };
        }
        return { merged: false, error: errorMessage(body, `merge refused (http ${res.status})`) };
      } catch { throw new Error('merge_failed'); }
    },
    async updateBranch(repo, number) {
      try {
        const res = await fetchJson(`https://api.github.com/repos/${repo}/pulls/${number}/update-branch`,
          { method: 'PUT', headers: { ...headers, 'Content-Type': 'application/json' }, body: '{}' });
        if (res.status === 403 || res.status === 429) {
          let body: unknown; try { body = await res.json(); } catch { body = undefined; }
          return { updated: false, rateLimited: true, error: errorMessage(body, 'github rate limit') };
        }
        if (res.ok) return { updated: true };
        let body: unknown; try { body = await res.json(); } catch { body = undefined; }
        return { updated: false, error: errorMessage(body, `branch update refused (http ${res.status})`) };
      } catch { throw new Error('update_failed'); }
    },
  };
}

export type StewardAction = 'merge' | 'update_branch' | 'start_fix' | 'wait' | 'skip';
export interface StewardDecision { action: StewardAction; reason: string; }

/** Pure steward policy for one recorded PR. */
export function decidePrAction(args: { sessionAlive: boolean; fixStarted: boolean; pull: PrHeadState }): StewardDecision {
  const { sessionAlive, fixStarted, pull } = args;
  if (pull.merged || pull.state === 'closed')
    return { action: 'skip', reason: 'the pull request is already merged or closed; its merge evidence reconciles via merge-check' };
  if (sessionAlive)
    return { action: 'skip', reason: 'a session is still live on the intake; the owner session shepherds its own PR' };
  if (pull.state === 'unknown' || pull.error)
    return { action: 'wait', reason: `the pull request state could not be read${pull.error ? `: ${pull.error}` : ''}` };
  if (pull.checks_state === 'pending' || pull.checks_state === 'unknown'
    || pull.mergeable === null || pull.mergeable === undefined || pull.mergeable_state === 'unknown')
    return { action: 'wait', reason: 'checks or mergeability are still being computed' };
  const conflicting = pull.mergeable === false || pull.mergeable_state === 'dirty';
  if (pull.checks_state === 'failure' || conflicting) {
    // Blocked by branch protection (missing review) with green checks is a
    // human decision: a fix session cannot approve a review.
    if (pull.checks_state !== 'failure' && pull.mergeable_state === 'blocked')
      return { action: 'wait', reason: 'branch protection blocks the merge (missing review or required check); waiting for a human' };
    const why = pull.checks_state === 'failure' ? 'checks are red' : 'the pull request conflicts with its base branch';
    if (fixStarted) return { action: 'skip', reason: `a fix session already started for this PR (${why}); fix sessions are bounded to one per PR` };
    return { action: 'start_fix', reason: why };
  }
  if (pull.mergeable_state === 'behind' || (pull.behind_by ?? 0) > 0)
    return { action: 'update_branch', reason: 'the pull request is behind its base branch' };
  if (pull.mergeable_state === 'blocked')
    return { action: 'wait', reason: 'branch protection blocks the merge (missing review or required check); waiting for a human' };
  if ((pull.mergeable === true || pull.mergeable_state === 'clean')
    && (pull.checks_state === 'success' || pull.checks_state === 'none'))
    return { action: 'merge', reason: pull.checks_state === 'success' ? 'checks are green and the pull request is mergeable' : 'the pull request is mergeable and its head has no checks' };
  return { action: 'wait', reason: `the pull request is not actionable yet (mergeable_state ${pull.mergeable_state ?? '?'}, checks ${pull.checks_state ?? '?'})` };
}

export interface FixStart { started: boolean; session_id?: string; detail?: string; }
export interface StewardOutcome { pr: RecordedPr; decision: StewardDecision; ok: boolean; detail?: string; session_id?: string; }

/** One steward pass over recorded PRs with an injected GitHub client and an
 * injected fix-session starter. Never throws: every PR yields an outcome. */
export async function stewardPass(args: {
  prs: RecordedPr[];
  sessionAlive: boolean;
  fixStarted: (pr: RecordedPr) => boolean;
  github: PrStewardGitHub;
  startFix: (pr: RecordedPr, pull: PrHeadState, reason: string) => Promise<FixStart>;
}): Promise<StewardOutcome[]> {
  const outcomes: StewardOutcome[] = [];
  for (const pr of args.prs) {
    try {
      let pull: PrHeadState;
      try {
        pull = await args.github.getPull(pr.repo, pr.number);
      } catch {
        outcomes.push({ pr, decision: { action: 'wait', reason: 'the pull request state could not be read' }, ok: false, detail: 'pull_read_failed' });
        continue;
      }
      if (pull.rateLimited) {
        outcomes.push({ pr, decision: { action: 'wait', reason: 'GitHub rate-limited the steward; retry on a later pass' }, ok: false, detail: 'rate_limited' });
        continue;
      }
      const started = args.fixStarted(pr);
      const decision = decidePrAction({ sessionAlive: args.sessionAlive, fixStarted: started, pull });
      if (decision.action === 'merge') {
        let merged = false, detail: string | undefined;
        try {
          const result = await args.github.mergePull(pr.repo, pr.number);
          merged = result.merged;
          detail = result.error ?? (merged ? undefined : 'merge_not_confirmed');
        } catch { detail = 'merge_failed'; }
        if (merged) outcomes.push({ pr, decision, ok: true });
        else outcomes.push({ pr, decision: { action: 'wait', reason: `the merge was refused${detail ? `: ${detail}` : ''}` }, ok: false, detail });
      } else if (decision.action === 'update_branch') {
        let updated = false, detail: string | undefined;
        try {
          const result = await args.github.updateBranch(pr.repo, pr.number);
          updated = result.updated;
          detail = result.error ?? (updated ? undefined : 'update_not_confirmed');
        } catch { detail = 'update_failed'; }
        outcomes.push({ pr, decision, ok: updated, ...(updated ? {} : { detail }) });
      } else if (decision.action === 'start_fix') {
        if (started) {
          outcomes.push({ pr, decision: { action: 'skip', reason: decision.reason }, ok: true });
        } else {
          let fix: FixStart = { started: false, detail: 'fix_not_attempted' };
          try {
            fix = await args.startFix(pr, pull, decision.reason);
          } catch { fix = { started: false, detail: 'fix_start_failed' }; }
          outcomes.push({ pr, decision, ok: fix.started,
            ...(fix.started ? (fix.session_id ? { session_id: fix.session_id } : {}) : { detail: fix.detail }) });
        }
      } else {
        outcomes.push({ pr, decision, ok: true });
      }
    } catch {
      outcomes.push({ pr, decision: { action: 'wait', reason: 'the steward pass failed on this PR' }, ok: false, detail: 'steward_error' });
    }
  }
  return outcomes;
}

/** Prompt for the bounded fix session: fix the recorded PR in place. */
export function prFixPrompt(intakeId: string, pr: RecordedPr, pull: PrHeadState, reason: string): string {
  return `Hub PR steward follow-up for intake ${intakeId}: the recorded pull request ${pr.pr_url} (${pr.repo}#${pr.number}) needs a fix (${reason}; mergeable_state ${pull.mergeable_state ?? '?'}, checks ${pull.checks_state ?? '?'}).\n`
    + `Before acting, read the current state: hub intake context ${intakeId} and hub intake show ${intakeId}.\n`
    + `Fix the red checks or the base-branch conflict by pushing to the pull request's own branch; do NOT open a new pull request. `
    + `When every check is green, record the merge with \`hub intake merge-check ${intakeId} --pr ${pr.pr_url}\` and append a note with the outcome.`;
}
