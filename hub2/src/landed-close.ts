/** Server-side landed-commit auto-close (AC1(b) commit-landing trigger).
 *
 * A finished intake whose verifier already passed every criterion can still
 * sit at the merge gate: its commit may land on the default branch (or turn
 * green) only after the last CLI observation. No worker CLI runs then, so
 * nothing records the fresh evidence and nobody closes the intake. The project
 * alarm closes that loop itself: for merge-gate-blocked intakes it discovers
 * the trailer-cited landed commit through the public GitHub API, journals a
 * passing direct-to-main observation as Hub, and lets the existing
 * post-finish auto-accept transition the intake. Fails closed everywhere: any
 * unreadable API response, red/pending check, or missing ancestry only records
 * a throttle marker, never journal evidence.
 *
 * Checks aggregation mirrors the Hub CLI collector (`_checks` /
 * `_current_runs` in host/agent_hub_host/hub2_merge_evidence.py) with one
 * documented deviation: supersede is decided per (producer app, workflow,
 * head branch, check name) by execution order alone, without the jobs-listing
 * "ran the same thing" refinement. The trigger event never identifies the
 * check: a later-completed execution on the same head SHA supersedes an older
 * one whatever event (push, workflow_dispatch, ...) produced either of them. A
 * completed execution is left out only when a completed execution of the same
 * check from a different workflow run demonstrably started after it finished;
 * pending executions, same-second or missing timestamps, same-run duplicates,
 * and checks whose suite maps to no Actions run on this SHA always count. Like
 * the CLI, a `skipped`/`neutral` conclusion counts as successful but only a
 * strict `success` (or a successful legacy status) can make the state green.
 */

const SHA_RE = /^[0-9a-f]{40}$|^[0-9a-f]{64}$/i;
const REPO_RE = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/;
const COMMIT_MESSAGE_LIMIT = 1000;

export const LANDED_SWEEP_MIN_INTERVAL_MS = 30 * 60 * 1000;
export const LANDED_SWEEP_MAX_INTAKES_PER_ALARM = 3;
export const LANDED_SWEEP_MAX_COMMIT_PAGES = 5;
export const LANDED_SWEEP_MAX_CHECK_RUN_PAGES = 3;
export const LANDED_SWEEP_MAX_RUN_PAGES = 2;

export interface LandedSweepMarker {
  at: number;
  result: 'accepted' | 'gate_open' | 'no_commit' | 'checks_not_green' | 'observation_error' | 'rate_limited' | 'skipped_throttle';
  sha?: string;
}

export function readSweepMarker(finalEvidenceJson: string | null | undefined): LandedSweepMarker | undefined {
  try {
    const parsed = JSON.parse(finalEvidenceJson ?? '{}') as Record<string, unknown>;
    const marker = parsed.landed_sweep as Record<string, unknown> | undefined;
    if (!marker || typeof marker.at !== 'number') return undefined;
    return marker as unknown as LandedSweepMarker;
  } catch { return undefined; }
}

export function sweepDue(marker: LandedSweepMarker | undefined, now: number): boolean {
  return !marker || (now - marker.at) >= LANDED_SWEEP_MIN_INTERVAL_MS;
}

export type FetchImpl = (input: string, init?: { headers?: Record<string, string> }) => Promise<{
  ok: boolean; status: number; headers?: { get(name: string): string | null };
  json(): Promise<unknown>;
}>;

export interface GitHubClient {
  repoDefaultBranch(repo: string): Promise<{ branch?: string; rateLimited?: boolean; error?: string }>;
  recentCommits(repo: string, branch: string, pages: number): Promise<{ commits?: { sha: string; message: string; date?: string }[]; rateLimited?: boolean; error?: string }>;
  searchCommits(repo: string, intakeId: string): Promise<{ commits?: { sha: string; message: string; date?: string }[]; rateLimited?: boolean; error?: string; unauthenticated?: boolean }>;
  commit(repo: string, sha: string): Promise<{ sha?: string; message?: string; date?: string; rateLimited?: boolean; error?: string }>;
  branchHead(repo: string, branch: string): Promise<{ sha?: string; protectionKnown?: boolean; isProtected?: boolean; rateLimited?: boolean; error?: string }>;
  compare(repo: string, base: string, head: string): Promise<{ status?: string; rateLimited?: boolean; error?: string }>;
  checkRuns(repo: string, sha: string): Promise<{ runs?: CheckRun[]; statuses?: CommitStatus[]; combinedState?: string; rateLimited?: boolean; error?: string }>;
  workflowRuns(repo: string, sha: string): Promise<{ runs?: WorkflowRun[]; rateLimited?: boolean; error?: string }>;
}

export interface CheckRun {
  id?: unknown; name?: unknown; status?: unknown; conclusion?: unknown;
  started_at?: unknown; completed_at?: unknown;
  app?: unknown; check_suite?: unknown;
}

export interface CommitStatus {
  state?: unknown; context?: unknown;
}

export interface WorkflowRun {
  id?: unknown; check_suite_id?: unknown; head_sha?: unknown; workflow_id?: unknown;
  event?: unknown; head_branch?: unknown; created_at?: unknown; createdAt?: unknown; display_title?: unknown;
}

const asInt = (value: unknown): number | undefined =>
  typeof value === 'number' && Number.isSafeInteger(value) ? value : undefined;

const asText = (value: unknown): string | undefined =>
  typeof value === 'string' ? value : undefined;

export function githubClient(fetchImpl: FetchImpl, token?: string): GitHubClient {
  const headers: Record<string, string> = {
    'Accept': 'application/vnd.github+json',
    'User-Agent': 'agent-hub-hub2-landed-close',
    'X-GitHub-Api-Version': '2022-11-28',
  };
  if (token) headers.Authorization = `Bearer ${token}`;
  const get = async (url: string) => {
    let response;
    try {
      response = await fetchImpl(url, { headers });
    } catch {
      return { networkError: true as const };
    }
    const rateLimited = response.status === 403 || response.status === 429;
    if (!response.ok) return { httpError: response.status, rateLimited };
    try {
      return { body: await response.json() };
    } catch {
      return { httpError: -1 as const, rateLimited: false };
    }
  };
  const fail = (error: string, rateLimited = false) => ({ rateLimited, error });
  return {
    async repoDefaultBranch(repo) {
      const r = await get(`https://api.github.com/repos/${repo}`);
      if (!('body' in r) || typeof r.body !== 'object' || r.body === null) return fail('repository metadata could not be read', (r as { rateLimited?: boolean }).rateLimited);
      const name = (r.body as Record<string, unknown>).default_branch;
      return typeof name === 'string' && /^[A-Za-z0-9._/-]{1,200}$/.test(name)
        ? { branch: name } : fail('default branch of the repository could not be determined');
    },
    async recentCommits(repo, branch, pages) {
      const commits: { sha: string; message: string; date?: string }[] = [];
      for (let page = 1; page <= pages; page++) {
        const r = await get(`https://api.github.com/repos/${repo}/commits?sha=${encodeURIComponent(branch)}&per_page=100&page=${page}`);
        if (!('body' in r) || !Array.isArray(r.body)) return fail('recent default-branch commits could not be read', (r as { rateLimited?: boolean }).rateLimited);
        if (!r.body.length) break;
        for (const item of r.body) {
          if (typeof item !== 'object' || item === null) continue;
          const rec = item as Record<string, unknown>;
          const sha = asText(rec.sha)?.toLowerCase();
          const commit = rec.commit as Record<string, unknown> | undefined;
          const message = commit ? asText(commit.message) : undefined;
          if (sha && SHA_RE.test(sha) && message) {
            const committer = commit?.committer as Record<string, unknown> | undefined;
            const author = commit?.author as Record<string, unknown> | undefined;
            commits.push({ sha, message, date: asText(committer?.date) ?? asText(author?.date) });
          }
        }
        if (r.body.length < 100) break;
      }
      return { commits };
    },
    async searchCommits(repo, intakeId) {
      if (!token) return { unauthenticated: true as const, commits: [] };
      const q = encodeURIComponent(`${intakeId} repo:${repo}`);
      const r = await get(`https://api.github.com/search/commits?q=${q}&sort=committer-date&order=desc&per_page=20`);
      if (!('body' in r) || typeof r.body !== 'object' || r.body === null || !Array.isArray((r.body as Record<string, unknown>).items))
        return { ...fail('commit search could not be read', (r as { rateLimited?: boolean }).rateLimited), commits: [] };
      const commits: { sha: string; message: string; date?: string }[] = [];
      for (const item of (r.body as Record<string, unknown>).items as unknown[]) {
        if (typeof item !== 'object' || item === null) continue;
        const rec = item as Record<string, unknown>;
        const sha = asText(rec.sha)?.toLowerCase();
        const commit = rec.commit as Record<string, unknown> | undefined;
        const message = commit ? asText(commit.message) : undefined;
        if (sha && SHA_RE.test(sha) && message) commits.push({ sha, message });
      }
      return { commits };
    },
    async commit(repo, sha) {
      const r = await get(`https://api.github.com/repos/${repo}/commits/${sha}`);
      if (!('body' in r) || typeof r.body !== 'object' || r.body === null) return fail(`commit ${sha} could not be read`, (r as { rateLimited?: boolean }).rateLimited);
      const rec = r.body as Record<string, unknown>;
      const got = asText(rec.sha)?.toLowerCase();
      if (got !== sha.toLowerCase()) return fail(`commit ${sha} could not be read`);
      const commit = rec.commit as Record<string, unknown> | undefined;
      const committer = commit?.committer as Record<string, unknown> | undefined;
      return { sha: got, message: commit ? asText(commit.message) : undefined, date: committer ? asText(committer.date) : undefined };
    },
    async branchHead(repo, branch) {
      const r = await get(`https://api.github.com/repos/${repo}/branches/${encodeURIComponent(branch)}`);
      if (!('body' in r) || typeof r.body !== 'object' || r.body === null) return fail('default branch head could not be read', (r as { rateLimited?: boolean }).rateLimited);
      const rec = r.body as Record<string, unknown>;
      const sha = (rec.commit as Record<string, unknown> | undefined)?.sha;
      if (typeof sha !== 'string' || !SHA_RE.test(sha)) return fail('default branch head could not be read');
      return { sha: sha.toLowerCase(), protectionKnown: typeof rec.protected === 'boolean', isProtected: rec.protected === true };
    },
    async compare(repo, base, head) {
      const r = await get(`https://api.github.com/repos/${repo}/compare/${base}...${head}`);
      if (!('body' in r) || typeof r.body !== 'object' || r.body === null) return fail('ancestry could not be read', (r as { rateLimited?: boolean }).rateLimited);
      const status = asText((r.body as Record<string, unknown>).status);
      return status ? { status } : fail('ancestry could not be read');
    },
    async checkRuns(repo, sha) {
      const runs: CheckRun[] = [];
      for (let page = 1; page <= LANDED_SWEEP_MAX_CHECK_RUN_PAGES; page++) {
        const r = await get(`https://api.github.com/repos/${repo}/commits/${sha}/check-runs?per_page=100&page=${page}`);
        if (!('body' in r) || typeof r.body !== 'object' || r.body === null || !Array.isArray((r.body as Record<string, unknown>).check_runs))
          return { ...fail('exact-head checks could not be read', (r as { rateLimited?: boolean }).rateLimited), runs: [], statuses: [] };
        for (const item of (r.body as Record<string, unknown>).check_runs as unknown[]) {
          if (typeof item === 'object' && item !== null) runs.push(item as CheckRun);
        }
        if (((r.body as Record<string, unknown>).check_runs as unknown[]).length < 100) break;
      }
      const s = await get(`https://api.github.com/repos/${repo}/commits/${sha}/status`);
      if (!('body' in s) || typeof s.body !== 'object' || s.body === null)
        return { ...fail('exact-head checks could not be read', (s as { rateLimited?: boolean }).rateLimited), runs: [], statuses: [] };
      const srec = s.body as Record<string, unknown>;
      const statuses = Array.isArray(srec.statuses) ? (srec.statuses as CommitStatus[]) : [];
      return { runs, statuses, combinedState: asText(srec.state) };
    },
    async workflowRuns(repo, sha) {
      const runs: WorkflowRun[] = [];
      for (let page = 1; page <= LANDED_SWEEP_MAX_RUN_PAGES; page++) {
        const r = await get(`https://api.github.com/repos/${repo}/actions/runs?head_sha=${sha}&per_page=100&page=${page}`);
        if (!('body' in r) || typeof r.body !== 'object' || r.body === null || !Array.isArray((r.body as Record<string, unknown>).workflow_runs))
          return { ...fail('workflow runs could not be read', (r as { rateLimited?: boolean }).rateLimited), runs: [] };
        for (const item of (r.body as Record<string, unknown>).workflow_runs as unknown[]) {
          if (typeof item === 'object' && item !== null) runs.push(item as WorkflowRun);
        }
        if (((r.body as Record<string, unknown>).workflow_runs as unknown[]).length < 100) break;
      }
      return { runs };
    },
  };
}

const TRAILER_LINE = /(hub-task\s*:|closes\s+hub\s*:|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/i;

/** Bounded commit message with intake trailers preserved: truncation drops the
 * middle, never a trailer line (mirrors the CLI collector). */
export function commitMessageForEvidence(message: string): string {
  const text = message.trim();
  if (text.length <= COMMIT_MESSAGE_LIMIT) return text;
  const trailers = text.split('\n').filter(line => TRAILER_LINE.test(line));
  const tail = trailers.length ? '\n' + trailers.join('\n') : '';
  const head = text.slice(0, Math.max(0, COMMIT_MESSAGE_LIMIT - tail.length - 2)) + '\n…';
  return (head + tail).slice(0, COMMIT_MESSAGE_LIMIT);
}

interface SuiteOwner {
  runId: number;
  workflow: number;
  event: unknown;
  branch: string;
  created: number;
}

/** `check suite id -> owning Actions run`, mirroring the CLI `_suite_owners`:
 * a suite shared by several runs (or a run without identity fields) maps to
 * nothing usable, so its check runs always count. The trigger event is carried
 * but never identifies the check: a later green execution on the same head SHA
 * supersedes an older red one whatever event produced either of them. */
export function suiteOwners(sha: string, workflowRuns: WorkflowRun[]): Map<number, SuiteOwner | null> {
  const owners = new Map<number, SuiteOwner | null>();
  const seen = new Set<number>();
  for (const run of workflowRuns) {
    const runId = asInt(run.id), suite = asInt(run.check_suite_id);
    if (runId === undefined || seen.has(runId) || suite === undefined) continue;
    if ((asText(run.head_sha)?.toLowerCase() ?? '') !== sha.toLowerCase()) continue;
    seen.add(runId);
    const workflow = asInt(run.workflow_id);
    const event = (run as Record<string, unknown>).event, branch = asText(run.head_branch);
    const created = asText(run.created_at) ? Date.parse(asText(run.created_at) as string) : NaN;
    const identified = workflow !== undefined && branch !== undefined && Number.isFinite(created)
      ? { runId, workflow, event, branch, created } : null;
    owners.set(suite, owners.has(suite) ? null : identified);
  }
  return owners;
}

export interface ChecksTally {
  checks_head_sha: string;
  checks_state: 'success' | 'pending' | 'failure';
  checks_total: number;
  checks_successful: number;
  checks_pending: number;
  checks_failed: number;
  checks_superseded: number;
}

/** Aggregate exact-SHA checks the way the CLI collector does (minus its
 * jobs-listing refinement: see the module note). A check is (producer app,
 * workflow, head branch, check name): the trigger event never identifies it. */
export function tallyChecks(sha: string, runs: CheckRun[], statuses: CommitStatus[],
  combinedState: string | undefined, workflowRuns: WorkflowRun[]): ChecksTally {
  const owners = suiteOwners(sha, workflowRuns);
  const groups = new Map<string, { owner: SuiteOwner | null; run: CheckRun }[]>();
  const singletons: { owner: SuiteOwner | null; run: CheckRun }[] = [];
  for (const run of runs) {
    const name = asText(run.name);
    const app = (typeof run.app === 'object' && run !== null && run.app !== null) ? asInt((run.app as Record<string, unknown>).id) : undefined;
    const suite = (typeof run.check_suite === 'object' && run.check_suite !== null) ? asInt((run.check_suite as Record<string, unknown>).id) : undefined;
    const owner = app !== undefined && suite !== undefined && name !== undefined ? (owners.get(suite) ?? null) : null;
    if (owner === null || name === undefined) { singletons.push({ owner: null, run }); continue; }
    const key = `${app}|${owner.workflow}|${owner.branch}|${name}`;
    const group = groups.get(key);
    if (group) group.push({ owner, run });
    else groups.set(key, [{ owner, run }]);
  }
  const startOf = (owner: SuiteOwner | null, run: CheckRun): number | undefined => {
    const started = asText(run.started_at);
    const parsed = started ? Date.parse(started) : NaN;
    if (Number.isFinite(parsed)) return parsed;
    return owner ? owner.created : undefined;
  };
  const endOf = (run: CheckRun): number | undefined => {
    if (run.status !== 'completed') return undefined;
    const completed = asText(run.completed_at);
    const parsed = completed ? Date.parse(completed) : NaN;
    return Number.isFinite(parsed) ? parsed : undefined;
  };
  let current: CheckRun[] = [], superseded = 0;
  const consider = (group: { owner: SuiteOwner | null; run: CheckRun }[]) => {
    if (group.length < 2 || new Set(group.map(g => g.owner?.runId)).size !== group.length) {
      // Distinct jobs of one run sharing a name (or a lone execution): every
      // execution counts, exactly like the CLI.
      for (const g of group) current.push(g.run);
      return;
    }
    for (const self of group) {
      const finished = endOf(self.run);
      const replaced = finished !== undefined && group.some(other =>
        other !== self && other.owner?.runId !== self.owner?.runId
        && endOf(other.run) !== undefined
        && (() => { const s = startOf(other.owner, other.run); return s !== undefined && s > finished; })());
      if (replaced) superseded++;
      else current.push(self.run);
    }
  };
  for (const group of groups.values()) consider(group);
  for (const g of singletons) current.push(g.run);

  let runSucceeded = 0, runSuccessful = 0, runPending = 0;
  for (const run of current) {
    if (run.status !== 'completed') { runPending++; continue; }
    if (run.conclusion === 'success') { runSucceeded++; runSuccessful++; }
    else if (run.conclusion === 'skipped' || run.conclusion === 'neutral') runSuccessful++;
  }
  const liveStatuses = statuses.filter(s => typeof s === 'object' && s !== null);
  let statusSucceeded = 0, statusPending = 0, statusFailed = 0;
  for (const s of liveStatuses) {
    if (s.state === 'success') statusSucceeded++;
    else if (s.state === 'pending') statusPending++;
    else statusFailed++;
  }
  const succeeded = runSucceeded + statusSucceeded;
  const successful = runSuccessful + statusSucceeded;
  const pending = runPending + statusPending;
  const failed = (current.length - runSuccessful - runPending) + statusFailed;
  const total = current.length + liveStatuses.length;
  const combinedOk = !liveStatuses.length || combinedState === 'success';
  const state = total > 0 && succeeded > 0 && successful === total && combinedOk
    ? 'success'
    : (pending > 0 || (liveStatuses.length > 0 && combinedState === 'pending') ? 'pending' : 'failure');
  return {
    checks_head_sha: sha.toLowerCase(), checks_state: state, checks_total: total,
    checks_successful: successful, checks_pending: pending,
    checks_failed: failed,
    checks_superseded: superseded,
  };
}

export interface LandedCommit {
  sha: string;
  message: string;
  date?: string;
}

/** Newest default-branch commit citing the intake (trailer or bare UUID). */
export function findTrailerCommit(commits: LandedCommit[], intakeId: string): LandedCommit | undefined {
  const needle = intakeId.toLowerCase();
  const re = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/gi;
  return commits.find(c => {
    const ids: string[] = [];
    for (const m of c.message.matchAll(re)) {
      const id = m[0].toLowerCase();
      if (!ids.includes(id)) ids.push(id);
    }
    return ids.includes(needle);
  });
}

export interface SweepObservation {
  evidence?: Record<string, unknown>;
  marker: Omit<LandedSweepMarker, 'at'>;
}

/** Collect a gate-passing direct-to-main observation for the intake, or report
 * why the sweep stays quiet. Journals nothing; the caller journals only
 * passing evidence. `knownShas` are already-journaled direct head SHAs,
 * newest first (re-observation still re-reads their checks: CI may have turned
 * green). Newest candidates come first; the sweep collects the first green one
 * (at most three candidates, bounding API cost). */
export async function observeLandedCommit(gh: GitHubClient, repository: string, intakeId: string,
  knownShas: string[], tokenPresent: boolean): Promise<SweepObservation> {
  if (!REPO_RE.test(repository)) {
    return { marker: { result: 'observation_error' } };
  }
  const repoInfo = await gh.repoDefaultBranch(repository);
  if (!repoInfo.branch) {
    return { marker: { result: repoInfo.rateLimited ? 'rate_limited' : 'observation_error' } };
  }
  const branch = repoInfo.branch;
  const head = await gh.branchHead(repository, branch);
  if (!head.sha) {
    return { marker: { result: head.rateLimited ? 'rate_limited' : 'observation_error' } };
  }
  const seen = new Set<string>();
  const candidates: (LandedCommit & { known: boolean })[] = [];
  for (const sha of knownShas) {
    const norm = sha.toLowerCase();
    if (!SHA_RE.test(norm) || seen.has(norm)) continue;
    seen.add(norm);
    candidates.push({ sha: norm, message: '', known: true });
  }
  const pushCandidate = (c: LandedCommit) => {
    if (seen.has(c.sha)) return;
    seen.add(c.sha);
    candidates.push({ ...c, known: false });
  };
  if (tokenPresent) {
    const found = await gh.searchCommits(repository, intakeId.toLowerCase());
    if (found.rateLimited) return { marker: { result: 'rate_limited' } };
    if (found.error) return { marker: { result: 'observation_error' } };
    for (const c of found.commits ?? []) pushCandidate(c);
  }
  if (!candidates.some(c => !c.known)) {
    const recent = await gh.recentCommits(repository, branch, LANDED_SWEEP_MAX_COMMIT_PAGES);
    if (recent.error) return { marker: { result: recent.rateLimited ? 'rate_limited' : 'observation_error' } };
    const trailer = findTrailerCommit(recent.commits ?? [], intakeId);
    if (trailer) pushCandidate(trailer);
  }
  const shortlist = candidates
    .filter(c => c.known || findTrailerCommit([c], intakeId) !== undefined)
    .slice(0, 3);
  if (!shortlist.length) return { marker: { result: 'no_commit' } };
  let firstSha: string | undefined;
  let sawChecks = false;
  for (const pick of shortlist) {
    firstSha ??= pick.sha;
    const commit = await gh.commit(repository, pick.sha);
    if (!commit.sha) {
      if (commit.rateLimited) return { marker: { result: 'rate_limited', sha: pick.sha } };
      continue;
    }
    const message = commit.message ?? pick.message;
    if (!message || (!pick.known && findTrailerCommit([{ sha: pick.sha, message }], intakeId) === undefined)) {
      continue;
    }
    const checks = await gh.checkRuns(repository, pick.sha);
    if (checks.error || !checks.runs) {
      if (checks.rateLimited) return { marker: { result: 'rate_limited', sha: pick.sha } };
      continue;
    }
    sawChecks = true;
    const workflows = await gh.workflowRuns(repository, pick.sha);
    if (workflows.error || !workflows.runs) {
      if (workflows.rateLimited) return { marker: { result: 'rate_limited', sha: pick.sha } };
      continue;
    }
    const tally = tallyChecks(pick.sha, checks.runs, checks.statuses ?? [], checks.combinedState, workflows.runs);
    const compare = await gh.compare(repository, pick.sha, head.sha);
    const inMain = compare.status === 'ahead' || compare.status === 'identical';
    if (tally.checks_state !== 'success' || !inMain) continue;
    const evidence: Record<string, unknown> = {
      kind: 'merge_gate', merge_path: 'direct_main', repository,
      checked_at: new Date().toISOString().replace(/\.\d{3}Z$/, 'Z'),
      base_ref: branch, default_branch: branch,
      merged_at: commit.date ?? pick.date ?? null,
      head_sha: pick.sha, checks_head_sha: tally.checks_head_sha, checks_state: tally.checks_state,
      checks_total: tally.checks_total, checks_successful: tally.checks_successful,
      checks_pending: tally.checks_pending, checks_failed: tally.checks_failed,
      checks_superseded: tally.checks_superseded,
      merge_commit_sha: pick.sha, main_head_sha: head.sha, default_head_sha: head.sha,
      merge_commit_in_main: inMain, main_protected: head.protectionKnown ? head.isProtected === true : true,
    };
    if (message.trim()) evidence.commit_message = commitMessageForEvidence(message);
    return { evidence, marker: { result: 'accepted', sha: pick.sha } };
  }
  return { marker: { result: sawChecks ? 'checks_not_green' : 'observation_error', sha: firstSha } };
}

/** The Hub GitHub token is optional: without it the sweep scans recent
 * default-branch commits instead of the commit search API. */
export function hubGitHubToken(): string | undefined {
  try {
    const proc = (globalThis as { process?: { env?: Record<string, string | undefined> } }).process;
    const token = proc?.env?.HUB2_GITHUB_TOKEN ?? proc?.env?.GITHUB_TOKEN;
    return typeof token === 'string' && token.trim() ? token.trim() : undefined;
  } catch { return undefined; }
}
