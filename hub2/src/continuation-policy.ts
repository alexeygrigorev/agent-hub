import { HttpError } from './http';
import { isModelPolicyCandidateAllowed, matchesModelIntent } from './model-policy';
import type { RoutingPolicy } from './routing-pool';
import type { Hub2Env } from './types';

/** Check the saved route against current policy; host and account admission belong to the picker. */
export async function continuationRouteEnabled(
  env: Hub2Env, policyId: string | undefined, engine: string, model: string, effort: string | undefined,
): Promise<boolean> {
  const response = await env.CONTROL.get(env.CONTROL.idFromName('global')).fetch(
    'https://control.internal/_routing-policy', {
      headers: { 'x-hub2-actor': JSON.stringify({ id: 'hub2-completion-policy', kind: 'operator', scopes: ['routing:read'] }) },
    },
  );
  if (!response.ok) throw new HttpError('model_picker_data_unavailable', 503);
  const policy = await response.json() as RoutingPolicy;
  return policy.candidates.some(candidate => candidate.enabled && isModelPolicyCandidateAllowed(candidate)
    && (policyId === undefined || candidate.id === policyId) && candidate.engine === engine
    && matchesModelIntent(candidate, model) && (effort === undefined || candidate.effort === effort));
}
