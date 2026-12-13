/** Daily outcome funnel (intake 4b7d487b): read-only Hub2 projection of the
 *  task lifecycle for `hub stats --window 24h|7d`. Counts only — no intake
 *  text, titles or ids — so task-scoped workers may read the aggregate. */

export const FUNNEL_WINDOWS = {
  '24h': 86_400_000,
  '7d': 7 * 86_400_000,
  '30d': 30 * 86_400_000,
  all: Number.POSITIVE_INFINITY,
} as const;

export type FunnelWindow = keyof typeof FUNNEL_WINDOWS;

/** Legacy per-intake sort keys still accepted by old CLIs; they rank the same
 *  funnel attempt counts. */
const LEGACY_SORT_ALIASES: Record<string, FunnelSort> = { attempt_count: 'sessions_started' };

export type FunnelSort =
  | 'sessions_started'
  | 'ended_total'
  | 'intakes_merged'
  | 'intakes_recovery_exhausted'
  | 'project';

export const FUNNEL_SORTS: readonly FunnelSort[] = [
  'sessions_started',
  'ended_total',
  'intakes_merged',
  'intakes_recovery_exhausted',
  'project',
];

export function parseFunnelWindow(raw: string | null): FunnelWindow | null {
  if (raw === null || raw === '') return '24h';
  return (Object.keys(FUNNEL_WINDOWS) as FunnelWindow[]).includes(raw as FunnelWindow)
    ? (raw as FunnelWindow)
    : null;
}

export function parseFunnelSort(raw: string | null): FunnelSort | null {
  if (raw === null || raw === '') return 'sessions_started';
  if ((FUNNEL_SORTS as readonly string[]).includes(raw)) return raw as FunnelSort;
  return LEGACY_SORT_ALIASES[raw] ?? null;
}

export function parseFunnelOrder(raw: string | null): 'asc' | 'desc' | null {
  if (raw === null || raw === '') return 'desc';
  return raw === 'asc' || raw === 'desc' ? raw : null;
}

/** Bucket a terminal completion reason into the funnel's named outcomes.
 *  Slugs pass through unchanged for unknown reasons (never intake text). */
export function bucketEndReason(reason: unknown): string {
  if (reason === 'completion_claimed') return 'completion_claimed';
  if (reason === 'exit_without_completion_claim') return 'exit_without_completion_claim';
  if (reason === 'native_deadline_exceeded' || reason === 'deadline_exceeded') return 'deadline_exceeded';
  if (typeof reason === 'string'
    && (reason === 'launch_failed' || reason === 'session_launch_failed' || reason.startsWith('launch_'))) {
    return 'launch_failed';
  }
  if (typeof reason === 'string' && reason.startsWith('blocked_')) return reason;
  return typeof reason === 'string' && reason ? reason : 'unknown';
}

export type FunnelSagaRow = { intake_id: string; session_id: string; created_at: number };
export type FunnelCompletionRow = { reason: string; at: number };
export type FunnelCountRow = { task_id: string; at: number };
export type FunnelStartRow = { task_id: string; at: number };

export type StartToMerge = {
  measured: number;
  avg_ms: number | null;
  p50_ms: number | null;
  max_ms: number | null;
};

export type ProjectFunnel = {
  project: string;
  sessions_started: number;
  sessions_ended: number;
  ended_by_reason: Record<string, number>;
  intakes_recovery_exhausted: number;
  intakes_merged: number;
  start_to_merge_ms: StartToMerge;
};

export type FunnelTotals = Omit<ProjectFunnel, 'project'>;

/** Per-merged-intake start-to-merge durations (ms), shared by the single- and
 *  multi-project aggregations so totals pool exact samples. */
export function startToMergeSamples(
  merges: FunnelCountRow[],
  starts: FunnelStartRow[],
  now: number,
): number[] {
  const mergedAt = new Map<string, number>();
  for (const row of merges) {
    const at = validTime(row.at, now);
    if (at === null || !row.task_id) continue;
    const prior = mergedAt.get(row.task_id);
    if (prior === undefined || at < prior) mergedAt.set(row.task_id, at);
  }
  const firstStart = new Map<string, number>();
  for (const row of starts) {
    const at = validTime(row.at, now);
    if (at === null || !row.task_id || !mergedAt.has(row.task_id)) continue;
    const prior = firstStart.get(row.task_id);
    if (prior === undefined || at < prior) firstStart.set(row.task_id, at);
  }
  const durations: number[] = [];
  for (const [taskId, at] of mergedAt) {
    const start = firstStart.get(taskId);
    if (start !== undefined && at >= start) durations.push(at - start);
  }
  return durations;
}

const percentile50 = (sorted: number[]): number | null => {
  if (!sorted.length) return null;
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
};

const summarizeDurations = (durations: number[]): StartToMerge => {
  if (!durations.length) return { measured: 0, avg_ms: null, p50_ms: null, max_ms: null };
  const sorted = [...durations].sort((a, b) => a - b);
  const sum = sorted.reduce((n, v) => n + v, 0);
  return {
    measured: sorted.length,
    avg_ms: Math.round(sum / sorted.length),
    p50_ms: Math.round(percentile50(sorted) ?? 0),
    max_ms: sorted[sorted.length - 1],
  };
};

const validTime = (value: unknown, now: number): number | null =>
  typeof value === 'number' && Number.isSafeInteger(value) && value > 0 && value <= now ? value : null;

/** Aggregate one project's windowed rows. Merged-intake starts may predate
 *  the window, so starts are matched per merged intake, not windowed. */
export function buildProjectFunnel(input: {
  project: string;
  sagas: FunnelSagaRow[];
  completions: FunnelCompletionRow[];
  recoveryExhausted: FunnelCountRow[];
  merges: FunnelCountRow[];
  starts: FunnelStartRow[];
  now: number;
}): ProjectFunnel {
  const { project, now } = input;
  const sessionsStarted = input.sagas.filter(
    saga => validTime(saga.created_at, now) !== null,
  ).length;
  const endedByReason: Record<string, number> = {};
  for (const completion of input.completions) {
    if (validTime(completion.at, now) === null) continue;
    const bucket = bucketEndReason(completion.reason);
    endedByReason[bucket] = (endedByReason[bucket] ?? 0) + 1;
  }
  const sessionsEnded = Object.values(endedByReason).reduce((n, v) => n + v, 0);
  const recoveryTasks = new Set<string>();
  for (const row of input.recoveryExhausted) {
    if (validTime(row.at, now) === null || !row.task_id) continue;
    recoveryTasks.add(row.task_id);
  }
  const durations = startToMergeSamples(input.merges, input.starts, now);
  const mergedCount = new Set(
    input.merges.filter(row => validTime(row.at, now) !== null && row.task_id).map(row => row.task_id),
  ).size;
  return {
    project,
    sessions_started: sessionsStarted,
    sessions_ended: sessionsEnded,
    ended_by_reason: endedByReason,
    intakes_recovery_exhausted: recoveryTasks.size,
    intakes_merged: mergedCount,
    start_to_merge_ms: summarizeDurations(durations),
  };
}

/** Merge per-project funnels into window totals. Timing pools the samples so
 *  totals stay exact (per-project avg/p50/max alone cannot merge). */
export function mergeProjectFunnels(
  rows: ProjectFunnel[],
  samples: number[][],
): FunnelTotals {
  const endedByReason: Record<string, number> = {};
  let sessionsStarted = 0, sessionsEnded = 0, recovery = 0, merged = 0;
  const durations: number[] = [];
  rows.forEach((row, index) => {
    sessionsStarted += row.sessions_started;
    sessionsEnded += row.sessions_ended;
    recovery += row.intakes_recovery_exhausted;
    merged += row.intakes_merged;
    for (const [bucket, count] of Object.entries(row.ended_by_reason)) {
      endedByReason[bucket] = (endedByReason[bucket] ?? 0) + count;
    }
    for (const sample of samples[index] ?? []) {
      if (typeof sample === 'number' && Number.isFinite(sample) && sample >= 0) durations.push(sample);
    }
  });
  return {
    sessions_started: sessionsStarted,
    sessions_ended: sessionsEnded,
    ended_by_reason: endedByReason,
    intakes_recovery_exhausted: recovery,
    intakes_merged: merged,
    start_to_merge_ms: summarizeDurations(durations),
  };
}

export function sortProjectFunnels(
  rows: ProjectFunnel[],
  sort: FunnelSort,
  order: 'asc' | 'desc',
): ProjectFunnel[] {
  const direction = order === 'asc' ? 1 : -1;
  return [...rows].sort((a, b) => {
    if (sort === 'project') return a.project.localeCompare(b.project) * direction;
    const field: 'sessions_started' | 'sessions_ended' | 'intakes_merged' | 'intakes_recovery_exhausted' =
      sort === 'ended_total' ? 'sessions_ended' : sort;
    const diff = (a[field] - b[field]) * direction;
    return diff !== 0 ? diff : a.project.localeCompare(b.project);
  });
}
