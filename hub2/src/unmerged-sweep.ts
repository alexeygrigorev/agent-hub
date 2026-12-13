/** Unmerged-work process gap (intake d1f280b9): an implementation intake must
 * not complete while its work is still open, red, conflicting or unpushed,
 * and a daily sweep must surface such leftovers instead of letting them rot.
 *
 * This module holds the pure predicates. Hub journals the worker-reported
 * records (`exit_git_state`, `pr_resolution`) in project-do, refuses
 * `session_finished` while the latest exit state is dirty, and lets an
 * explicit close/supersede reason satisfy the merge gate at acceptance.
 * The project alarm runs the daily sweep over stale dirty intakes.
 */

/** Worker-reported git/PR state, journaled via `hub intake append` with an
 * `exit_git_state` evidence record before `hub sessions finish`. */
export interface ExitGitState {
  kind: 'exit_git_state';
  session_id: string;
  /** Branch the work was done on (informational). */
  branch?: string;
  /** True when every local commit is pushed to the remote. */
  pushed: boolean;
  /** Commits on no remote ref (0 when pushed). */
  unpushed_commits?: number;
  /** Pull request opened for this work, if any. */
  pr_url?: string;
  /** PR lifecycle as the worker last saw it. */
  pr_state?: 'open' | 'merged' | 'closed';
  /** CI state on the PR head (or the pushed SHA when no PR). */
  checks_state?: 'success' | 'pending' | 'failure' | 'none';
  /** True when the PR head conflicts with its base. */
  conflicting?: boolean;
  /** Explicit reason the PR was closed without merging
   * (superseded-by, obsolete, ...). Required when pr_state is closed. */
  closed_reason?: string;
}

/** Explicit close/supersede of a PR without merging. Recorded by the intake's
 * own worker or an operator; lets acceptance proceed when the independent
 * verifier already passed every criterion (merge_gate_only lane). */
export interface PrResolution {
  kind: 'pr_resolution';
  pr_url: string;
  resolution: 'merged' | 'closed_superseded' | 'closed_obsolete';
  /** Why no merge was needed: the superseding commit/PR or the reason the
   * work became obsolete. */
  reason: string;
  session_id?: string;
}

export const EXIT_GIT_STATE_KIND = 'exit_git_state';
export const PR_RESOLUTION_KIND = 'pr_resolution';

/** Open agent PRs / dirty work older than this with no running owner session
 * are flagged by the daily sweep. */
export const STALE_PR_AGE_MS = 24 * 60 * 60 * 1000;
/** The unmerged-work sweep runs at most once per day per intake (throttle). */
export const UNMERGED_SWEEP_INTERVAL_MS = 24 * 60 * 60 * 1000;
/** Findings Hub surfaces per intake per sweep (bounded journal growth). */
export const UNMERGED_SWEEP_MAX_FINDINGS_PER_INTAKE = 5;

const SHA = /^(?:[0-9a-f]{40}|[0-9a-f]{64})$/i;
const GITHUB_PR = /^https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+\/pull\/[1-9][0-9]*(?:\?.*)?$/;
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const boundedText = (value: unknown, limit: number): value is string =>
  typeof value === 'string' && value.length <= limit;

/** Journal guard only: rejects unbounded or malformed worker records. */
export function exitGitStateShapeError(value: unknown): string | undefined {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return 'exit git state must be a JSON object';
  const e = value as Record<string, unknown>;
  if (e.kind !== EXIT_GIT_STATE_KIND) return 'evidence kind must be exit_git_state';
  if (JSON.stringify(e).length > 4000) return 'exit git state is too large';
  if (!boundedText(e.session_id, 120) || !UUID_RE.test(e.session_id)) return 'session_id must be a Hub session UUID';
  if (e.branch !== undefined && !boundedText(e.branch, 200)) return 'branch must be bounded text';
  if (typeof e.pushed !== 'boolean') return 'pushed must be boolean';
  if (e.unpushed_commits !== undefined && (!Number.isSafeInteger(e.unpushed_commits) || Number(e.unpushed_commits) < 0))
    return 'unpushed_commits must be a non-negative integer';
  if (e.pr_url !== undefined && (!boundedText(e.pr_url, 500) || !GITHUB_PR.test(e.pr_url)))
    return 'pr_url must identify a GitHub pull request';
  if (e.pr_state !== undefined && !['open', 'merged', 'closed'].includes(String(e.pr_state)))
    return 'pr_state must be open, merged or closed';
  if (e.checks_state !== undefined && !['success', 'pending', 'failure', 'none'].includes(String(e.checks_state)))
    return 'checks_state must be success, pending, failure or none';
  if (e.conflicting !== undefined && typeof e.conflicting !== 'boolean') return 'conflicting must be boolean';
  if (e.closed_reason !== undefined && !boundedText(e.closed_reason, 1000)) return 'closed_reason must be bounded text';
  return undefined;
}

/** Journal guard for explicit PR close/supersede records. */
export function prResolutionShapeError(value: unknown): string | undefined {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return 'pr resolution must be a JSON object';
  const e = value as Record<string, unknown>;
  if (e.kind !== PR_RESOLUTION_KIND) return 'evidence kind must be pr_resolution';
  if (JSON.stringify(e).length > 4000) return 'pr resolution is too large';
  if (!boundedText(e.pr_url, 500) || !GITHUB_PR.test(e.pr_url)) return 'pr_url must identify a GitHub pull request';
  if (!['merged', 'closed_superseded', 'closed_obsolete'].includes(String(e.resolution)))
    return 'resolution must be merged, closed_superseded or closed_obsolete';
  if (!boundedText(e.reason, 1000) || !String(e.reason).trim()) return 'reason must be non-empty bounded text';
  if (e.session_id !== undefined && (!boundedText(e.session_id, 120) || !UUID_RE.test(String(e.session_id))))
    return 'session_id must be a Hub session UUID';
  return undefined;
}

/** Why the reported end-of-work state still blocks completion. Empty when the
 * worker left nothing unmerged: everything pushed and the PR merged (or
 * closed with an explicit reason). A closed PR without a reason still blocks:
 * the superseding work must be named so the next sweep can verify it. */
export function unmergedProblems(state: ExitGitState): string[] {
  const problems: string[] = [];
  const unpushed = state.unpushed_commits ?? (state.pushed ? 0 : 1);
  if (!state.pushed || unpushed > 0)
    problems.push(`local commits are not pushed${unpushed > 1 ? ` (${unpushed} commits on no remote ref)` : ''}; push before finishing`);
  if (state.pr_state === 'open') {
    problems.push(`pull request ${state.pr_url ?? '(unnamed)'} is still open; merge it or record a pr_resolution with the superseding commit`);
    if (state.checks_state === 'failure' || state.checks_state === 'pending')
      problems.push(`pull request checks are ${state.checks_state}; fix them before finishing`);
    if (state.conflicting === true)
      problems.push('pull request conflicts with its base; rebase before finishing');
  }
  if (state.pr_state === 'closed' && (!state.closed_reason || !state.closed_reason.trim()))
    problems.push('pull request was closed without a reason; record a pr_resolution naming the superseding work');
  if (state.pr_state === undefined && state.pr_url !== undefined)
    problems.push(`pull request ${state.pr_url} has no reported state; report open, merged or closed before finishing`);
  if (!state.pr_url && state.checks_state !== undefined && state.checks_state !== 'success' && state.checks_state !== 'none')
    problems.push(`pushed work checks are ${state.checks_state}; wait for green before finishing`);
  return problems;
}

/** True when the completion record names its merge evidence: a merged PR URL
 * (or a pushed SHA) in the summary or an acceptance proof, or an explicit
 * closed/superseded reason. Used as a flag on merge-state, not a hard gate:
 * the merge gate itself still decides acceptance. */
export function completionGitReference(summary: unknown, acceptance: unknown): { ok: boolean; reference?: string } {
  const texts: string[] = [];
  if (typeof summary === 'string' && summary.trim()) texts.push(summary);
  if (Array.isArray(acceptance)) {
    for (const item of acceptance) {
      if (item && typeof item === 'object' && !Array.isArray(item)) {
        const entry = item as Record<string, unknown>;
        for (const field of ['proof', 'gap'] as const)
          if (typeof entry[field] === 'string') texts.push(entry[field] as string);
      }
    }
  }
  const corpus = texts.join('\n');
  const pr = corpus.match(/https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+\/pull\/[1-9][0-9]*/);
  if (pr) return { ok: true, reference: pr[0].split('?')[0] };
  if (SHA.test(corpus.trim()) || /[0-9a-f]{40,64}/i.test(corpus)) {
    const sha = corpus.match(/[0-9a-f]{40,64}/i);
    return { ok: true, reference: sha ? sha[0].toLowerCase() : 'sha' };
  }
  if (/\b(closed|superseded|obsolete|landed elsewhere|duplicate of)\b/i.test(corpus) && corpus.trim().length >= 20)
    return { ok: true, reference: corpus.trim().slice(0, 120) };
  return { ok: false };
}

export interface UnmergedSweepMarker {
  at: number;
  result: 'flagged' | 'clean' | 'throttled';
  findings?: number;
}

export function readUnmergedSweepMarker(finalEvidenceJson: string | null | undefined): UnmergedSweepMarker | undefined {
  try {
    const parsed = JSON.parse(finalEvidenceJson ?? '{}') as Record<string, unknown>;
    const marker = parsed.unmerged_sweep as Record<string, unknown> | undefined;
    if (!marker || typeof marker.at !== 'number') return undefined;
    return marker as unknown as UnmergedSweepMarker;
  } catch { return undefined; }
}

export function unmergedSweepDue(marker: UnmergedSweepMarker | undefined, now: number): boolean {
  return !marker || (now - marker.at) >= UNMERGED_SWEEP_INTERVAL_MS;
}

/** One stale leftover for the dashboard/alert line. */
export function findingSummary(finding: { kind: string; detail: string; age_ms?: number }): string {
  const age = typeof finding.age_ms === 'number' && finding.age_ms > 0
    ? ` (${Math.floor(finding.age_ms / 3600000)}h old)` : '';
  return `${finding.kind}: ${finding.detail}${age}`;
}
