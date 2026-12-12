export const MAX_ACTIVE_SESSIONS = 50;
export const LIVE_SNAPSHOT_TTL_MS = 90_000;
export const HOST_INVENTORY_LOST_MS = 5 * 60_000;
export const SESSION_IDLE_MS = 6 * 60 * 60_000;
export const SESSION_REAP_INTERVAL_MS = 3 * 60_000;
export const CLAIMED_WITHOUT_NATIVE_GRACE_MS = 2 * 60_000;
// A start the host reports as queued behind its launch cap (slots or RAM
// headroom) is backpressure, not a dead host: each report leases the start for
// HOST_LAUNCH_QUEUE_LEASE_MS (the host re-reports every 30s), bounded overall
// by HOST_LAUNCH_QUEUE_MAX_MS from creation. Without reports the ordinary
// 2 minute grace applies. The same bound covers a fresh host snapshot that
// still shows the launch in flight (phase launching/starting, no native yet):
// a slow native spawn under load holds the no-native reap instead of
// orphaning; see MachineDO.launchProgressHold.
export const HOST_LAUNCH_QUEUED_REASON = 'host_launch_queued';
export const HOST_LAUNCH_QUEUE_LEASE_MS = 90_000;
export const HOST_LAUNCH_QUEUE_MAX_MS = 30 * 60_000;

/** Launch deadline for a start without a native id, extended by a live host-queue lease. */
export function launchDeadline(session:{created_at:number;operation_id:string},
  attention?:{reason:string;operation_id:string|null;observed_at:number}|null):number{
  const grace=session.created_at+CLAIMED_WITHOUT_NATIVE_GRACE_MS;
  if(!attention||attention.reason!==HOST_LAUNCH_QUEUED_REASON||attention.operation_id!==session.operation_id)return grace;
  return Math.max(grace,Math.min(attention.observed_at+HOST_LAUNCH_QUEUE_LEASE_MS,session.created_at+HOST_LAUNCH_QUEUE_MAX_MS));
}

/** The same deadline as SQL over `sessions s` and the `attention` table. */
export const LAUNCH_DEADLINE_SQL=`MAX(s.created_at+${CLAIMED_WITHOUT_NATIVE_GRACE_MS},COALESCE((SELECT MIN(a.observed_at+${HOST_LAUNCH_QUEUE_LEASE_MS},s.created_at+${HOST_LAUNCH_QUEUE_MAX_MS}) FROM attention a WHERE a.session_id=s.id AND a.reason='${HOST_LAUNCH_QUEUED_REASON}' AND a.operation_id=s.operation_id),0))`;

export type LiveSession = {
  session_id: string;
  native_id: string | null;
  phase: string;
  managed_state?: string | null;
  last_activity_at: number | null;
  observed_at: number;
  containment_empty?: boolean;
};

function recent(timestamp: number | null, now: number): boolean {
  return Number.isSafeInteger(timestamp) && Number(timestamp) <= now + 5_000
    && now - Number(timestamp) <= SESSION_IDLE_MS;
}

export function isLiveActiveSession(session: LiveSession, now = Date.now()): boolean {
  return !!session.native_id
    && !['exited', 'missing', 'dead', 'stopped'].includes(session.phase)
    && session.containment_empty !== true
    && Number.isSafeInteger(session.observed_at) && session.observed_at <= now + 5_000
    && now - session.observed_at <= LIVE_SNAPSHOT_TTL_MS
    && recent(session.last_activity_at, now);
}

export function inactiveReason(session: LiveSession, now = Date.now()): 'dead' | 'idle' | null {
  if (!session.native_id || ['exited', 'missing', 'dead', 'stopped'].includes(session.phase)) return 'dead';
  if (Number.isSafeInteger(session.last_activity_at) && now - Number(session.last_activity_at) > SESSION_IDLE_MS) return 'idle';
  return null;
}
