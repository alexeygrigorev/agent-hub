/** Operator steps (Hub P6): deploy / apply work a task-scoped worker must not do itself.
 *
 * An intake may carry one operator step ({kind:'deploy'|'apply', command, target}).
 * Worker acceptance criteria must never end in "deploy" or "apply live": when the
 * worker's criteria are claimed, Hub queues the operator step to the developer
 * owner, holds independent verification until the step is marked done, and spends
 * no continuation while waiting.
 */

export type OperatorStepKind = 'deploy' | 'apply';
export type OperatorStepState = 'queued' | 'done';
export type OperatorStep = {
  kind: OperatorStepKind;
  command: string;
  target: string;
  state: OperatorStepState;
  queued_at?: number;
  done_at?: number;
};

export type OperatorPhase = 'none' | 'claimed' | 'waiting-operator' | 'verifying' | 'done';

const MAX_COMMAND = 1000;
const MAX_TARGET = 500;

export function validateOperatorStepInput(value: unknown): { step?: OperatorStep; error?: string } {
  if (value === undefined || value === null) return {};
  if (typeof value !== 'object' || Array.isArray(value)) return { error: 'operator_step must be an object' };
  const input = value as Record<string, unknown>;
  if (input.kind !== 'deploy' && input.kind !== 'apply')
    return { error: `operator_step.kind must be 'deploy' or 'apply'` };
  if (typeof input.command !== 'string' || !input.command.trim() || input.command.length > MAX_COMMAND)
    return { error: 'operator_step.command must be non-empty text (max 1000 chars)' };
  if (typeof input.target !== 'string' || !input.target.trim() || input.target.length > MAX_TARGET)
    return { error: 'operator_step.target must be non-empty text (max 500 chars)' };
  const state = input.state === undefined || input.state === 'queued' ? 'queued'
    : input.state === 'done' ? 'done' : undefined;
  if (!state) return { error: `operator_step.state must be 'queued' or 'done'` };
  return {
    step: {
      kind: input.kind, command: input.command.trim(), target: input.target.trim(), state,
      ...(typeof input.queued_at === 'number' ? { queued_at: input.queued_at } : {}),
      ...(typeof input.done_at === 'number' ? { done_at: input.done_at } : {}),
    },
  };
}

/** Read the operator step from an intake's source JSON (null when absent). */
export function operatorStepOf(source: unknown): OperatorStep | null {
  if (!source || typeof source !== 'object' || Array.isArray(source)) return null;
  const raw = (source as Record<string, unknown>).operator_step;
  if (raw === undefined || raw === null) return null;
  const parsed = validateOperatorStepInput(raw);
  return parsed.step ?? null;
}

/**
 * Operator phase for an intake with (or without) an operator step.
 * claimed -> waiting-operator -> verifying -> done. Intakes without a step
 * report 'none' unless they are already accepted ('done').
 */
export function operatorPhase(input: {
  status: string;
  hasStep: boolean;
  stepDone: boolean;
  verificationState?: string | null;
}): OperatorPhase {
  if (input.status === 'accepted') return 'done';
  if (!input.hasStep) return 'none';
  if (!input.stepDone) {
    if (input.status === 'completed-awaiting-review') return 'waiting-operator';
    // Claimed but Hub has not written the completion record yet, or the claim
    // is still being recorded: the worker part is done, the operator part waits.
    return 'waiting-operator';
  }
  if (input.verificationState === 'pending') return 'verifying';
  if (input.verificationState === 'passed') return 'done';
  // Step done and verification ran (or intake closed another way).
  return input.status === 'completed-awaiting-review' ? 'verifying' : 'verifying';
}
