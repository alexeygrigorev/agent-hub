import { HttpError } from './http';

export type SessionPurpose = 'fix' | 'implement' | 'review' | 'think' | 'orchestrate';

export function sessionPurpose(value: unknown): SessionPurpose {
  if (value === undefined) return 'implement';
  if (value === 'fix' || value === 'implement' || value === 'review' || value === 'think' || value === 'orchestrate') return value;
  throw new HttpError('invalid_purpose', 400);
}

export function allowsAstra(purpose: SessionPurpose): boolean {
  return purpose === 'review' || purpose === 'think';
}

/** Default session deadline by purpose, in seconds (Fable hub review P1,
 * intake 10d768d9). `think` is the short diagnostic/probe purpose. */
export const DEFAULT_TIMEOUT_SECONDS: Readonly<Record<SessionPurpose, number>> = {
  implement: 10800, fix: 10800, orchestrate: 10800, review: 3600, think: 600,
};

/** Default deadline for a start of this purpose; an explicit
 * timeout_seconds still wins and is still validated against the start limit. */
export function defaultTimeoutSeconds(purpose: SessionPurpose): number {
  return DEFAULT_TIMEOUT_SECONDS[purpose];
}

export function isOrchestratorLaunch(launch: {
  interactive?: unknown;
  with_goal?: unknown;
  purpose?: unknown;
  engine?: unknown;
}): boolean {
  if (String(launch.engine ?? '').toLowerCase() === 'shell') return false;
  return launch.interactive === true || launch.with_goal === true || launch.purpose === 'orchestrate';
}
