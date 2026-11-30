import type { DurableObjectNamespace } from '@cloudflare/workers-types';

export type ActorKind = 'operator' | 'machine' | 'agent' | 'service';

export interface Actor {
  id: string;
  kind: ActorKind;
  scopes: string[];
  resource_id?: string;
  generation?: string;
  family_id?: string;
  client_id?: string;
}


export const DEPLOYMENT_POLICY_SCOPES = ['model-policy:read', 'model-policy:write'] as const;
export const DEPLOYMENT_REQUEST_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
export const DEPLOYMENT_LABEL = /^[A-Za-z0-9][A-Za-z0-9 ._:-]{0,79}$/;

/** A service actor never acquires human, host, or caller-selected authority. */
export function isDeploymentActor(value: unknown): value is Actor {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false;
  const actor = value as Record<string, unknown>;
  return Object.keys(actor).every(key => ['id','kind','scopes','resource_id','generation','family_id','client_id'].includes(key))
    && actor.kind === 'service' && typeof actor.id === 'string'
    && actor.id.startsWith('deployment:') && DEPLOYMENT_REQUEST_ID.test(actor.id.slice(11))
    && actor.resource_id === 'model-policy'
    && typeof actor.generation === 'string' && DEPLOYMENT_REQUEST_ID.test(actor.generation)
    && typeof actor.family_id === 'string' && DEPLOYMENT_REQUEST_ID.test(actor.family_id)
    && typeof actor.client_id === 'string' && DEPLOYMENT_LABEL.test(actor.client_id)
    && Array.isArray(actor.scopes) && actor.scopes.length === 2
    && DEPLOYMENT_POLICY_SCOPES.every(scope => (actor.scopes as unknown[]).includes(scope));
}

/** Fixed diagnostic slugs only; unknown runtime inputs still become invalidated. */
export type EvidenceInvalidationReason = 'invalidated' | 'persist_failed' | 'capacity_or_counter_limit'
  | 'finish_identity_invalid' | 'snapshot_source_verification_failed' | 'snapshot_store_verification_failed' | 'closed'
  | 'picker_snapshot_failed' | 'picker_pool_failed' | 'picker_decision_incomplete'
  | 'picker_snapshot_no_host' | 'picker_pool_no_host' | 'picker_snapshot_data_unavailable'
  | 'picker_snapshot_policy_unavailable' | 'picker_pool_policy_unavailable'
  | 'picker_begin_failed' | 'picker_finish_failed'
  | 'snapshot_route_timeout' | 'snapshot_route_rejected'
  | 'dry_run_begin_failed' | 'dry_run_finish_timeout' | 'dry_run_finish_failed';

/** Closed unavailable-only persistence metadata. Never an OS code or error text. */
export type EvidencePersistStage = 'artifacts' | 'store_identity' | 'store_sentinel'
  | 'snapshot_create' | 'snapshot_write' | 'snapshot_sync' | 'snapshot_close' | 'ancestor_sync'
  | 'checkpoint_verify' | 'checkpoint_create' | 'checkpoint_write' | 'checkpoint_sync'
  | 'checkpoint_close' | 'checkpoint_publish' | 'unspecified';
export type EvidencePersistError = 'deadline' | 'permission' | 'missing' | 'collision'
  | 'capacity' | 'readonly' | 'io' | 'fd_limit' | 'error' | 'opaque';

/** Optional Node ingress authority; failures never authorize or refuse primary work. */
export interface CredentialMonitorEvidence {
  begin(): unknown;
  finish(identity: unknown, decision: 'alert' | 'observation' | null): Promise<void>;
  invalidate(reason?: EvidenceInvalidationReason): void;
  snapshot(nonce: string): Promise<JsonRecord>;
  /** The observer's own fail-closed wait budget (ms). Routes bound their wait
   * just above it so their backstop never fires before this own deadline. */
  readonly budgetMs?: number;
}

export type PickerDiagnosticProducer = 'picker_excluded' | 'picker_quota_stale';

export interface Hub2Env {
  // This worker-types release brands RPC-capable DO classes. These DOs use
  // fetch-only stubs, so keep bindings unbranded instead of asserting an
  // invalid DurableObjectNamespace<Class> relationship.
  CONTROL: DurableObjectNamespace;
  PROJECTS: DurableObjectNamespace;
  MACHINES: DurableObjectNamespace;
  ACCOUNTS: DurableObjectNamespace;
  MAILBOXES: DurableObjectNamespace;
  HUB2_RELEASE_MODE?: string;
  HUB2_ALERT_EVIDENCE_DIR?: string;
  CREDENTIAL_MONITOR_EVIDENCE?: CredentialMonitorEvidence;
  HUB2_PICKER_EXCLUDED_EVIDENCE_DIR?: string;
  HUB2_PICKER_QUOTA_STALE_EVIDENCE_DIR?: string;
  PICKER_DIAGNOSTIC_EVIDENCE?: Partial<Record<PickerDiagnosticProducer, CredentialMonitorEvidence>>;
  HUB2_DISK_FLOOR_GB?: string;
  HUB2_SCHEMA_MIGRATIONS?: string;
  HUB_ALERT_WEBHOOK?: string;
  HUB_ALERT_WEBHOOK_TOKEN?: string;
  HUB2_BOOTSTRAP_TOKEN?: string;
  HUB2_DEV_OPERATOR_TOKEN?: string;
  HUB2_DEFAULT_ACCOUNT_ID?: string;
  HUB2_DEFAULT_PROJECT?: string;
  HUB2_ENGINE_ACCOUNTS?: string;
  HUB2_CREDENTIAL_KEY?: string;
  HUB2_DEV_METRICS?: string;
  ASSETS?: Fetcher;
}

export interface JsonRecord { [key: string]: unknown }
